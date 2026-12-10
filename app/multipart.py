"""RFC 7578 multipart/form-data streaming parser.

File parts are streamed straight into named temporary files.  A single rolling
buffer (at most two scan chunks plus a boundary) is retained, so uploads of
hundreds of MiB cost only a few MiB of RAM regardless of size.

The parser works in two phases:

* :meth:`_Reader.next_frame` locates the next boundary-delimited frame and
  returns its header block plus a body stream limited by the boundary.
* the body is copied through :class:`_LimitedBody` which stops exactly at the
  ``CRLF + boundary`` marker without ever materialising the whole part.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass

from .sfnt import FontError

MAX_TEXT_BYTES = 1 << 16          # text form fields are tiny
MAX_HEADER_BYTES = 8 * 1024
MAX_PARTS = 32
SCAN_CHUNK = 1 << 16             # 64 KiB read granularity


@dataclass
class UploadedFile:
    path: str
    filename: str
    size: int

    def close(self) -> None:
        try:
            os.unlink(self.path)
        except OSError:
            pass


class _Reader:
    """Rolling buffer with explicit EOF tracking over a WSGI stream."""

    def __init__(self, stream):
        self._stream = stream
        self.buf = bytearray()
        self.eof = False

    def fill(self) -> None:
        if self.eof:
            return
        chunk = self._stream.read(SCAN_CHUNK)
        if not chunk:
            self.eof = True
        else:
            self.buf.extend(chunk)

    def fill_until(self, needle: bytes, location: str) -> int:
        """Read until ``needle`` is buffered; return its index.

        The buffer is never trimmed here (trimming a 1-2 byte needle would
        destroy alignment); callers that stream large bodies drain it
        themselves via :func:`_copy_body`.
        """
        while True:
            idx = self.buf.find(needle)
            if idx >= 0:
                return idx
            if self.eof:
                raise FontError(location,
                                "multipart 数据在预期标记前结束（头部有误）")
            self.fill()


def _parse_content_disposition(header: str, location: str) -> tuple[str, str]:
    name = ""
    filename = ""
    for part in header.split(";"):
        part = part.strip()
        if part.startswith('name="') and part.endswith('"'):
            name = part[6:-1]
        elif part.startswith('filename="') and part.endswith('"'):
            filename = part[10:-1]
    if not name:
        raise FontError(location,
                        "Content-Disposition 缺少 name 参数（头部有误）")
    return name, filename


def parse_multipart(stream, content_type: str, tmp_dir: str
                    ) -> dict[str, "str | UploadedFile"]:
    """Parse one multipart/form-data request body from a WSGI input stream."""
    if "boundary=" not in content_type:
        raise FontError("multipart 请求头",
                        "Content-Type 缺少 boundary 参数（头部有误）")
    boundary = content_type.split("boundary=", 1)[1].strip().strip('"')
    if not boundary or len(boundary) > 70:
        raise FontError("multipart 请求头", "boundary 非法（头部有误）")

    dash_boundary = b"--" + boundary.encode("latin-1")
    marker = b"\r\n" + dash_boundary
    reader = _Reader(stream)

    # Locate the first boundary (any preamble before it is discarded).
    # fill_until may trim a partial-match tail, so locate on a fresh fill and
    # then re-read cleanly up to the boundary.
    while True:
        idx = reader.buf.find(dash_boundary)
        if idx >= 0:
            break
        if reader.eof:
            raise FontError("multipart 数据",
                            "未找到 multipart 起始边界（头部有误）")
        reader.fill()
    del reader.buf[:idx]

    result: dict[str, str | UploadedFile] = {}
    seen_parts = 0

    while True:
        # Buffer begins at a dash-boundary line.  A closing delimiter
        # ("--boundary--") may end the stream without a trailing CRLF.
        if bytes(reader.buf[:len(dash_boundary)]) != dash_boundary:
            raise FontError("multipart 数据", "数据未对齐到边界行（头部有误）")
        while len(reader.buf) < len(dash_boundary) + 2 and not reader.eof:
            reader.fill()
        after = bytes(reader.buf[len(dash_boundary):len(dash_boundary) + 2])
        if after == b"--":
            break  # closing delimiter; epilogue is ignored
        nl = reader.fill_until(b"\r\n", "multipart 数据")
        suffix = bytes(reader.buf[len(dash_boundary):nl])
        del reader.buf[:nl + 2]
        if suffix:
            raise FontError("multipart 数据",
                            f"边界行带有非法后缀 {suffix!r}（头部有误）")
        seen_parts += 1
        if seen_parts > MAX_PARTS:
            raise FontError("multipart 数据",
                            f"部件数量超过上限 {MAX_PARTS}")

        # ---- part headers, terminated by an empty line ----
        header_lines: list[str] = []
        total = 0
        while True:
            nl = reader.fill_until(b"\r\n", "multipart 部件头部")
            line = bytes(reader.buf[:nl])
            total += len(line) + 2
            if total > MAX_HEADER_BYTES:
                raise FontError("multipart 部件头部",
                                "头部超过长度上限（头部有误）")
            del reader.buf[:nl + 2]
            if line == b"":
                break
            header_lines.append(line.decode("latin-1"))
        headers: dict[str, str] = {}
        for raw_line in header_lines:
            if ":" not in raw_line:
                raise FontError("multipart 部件头部",
                                f"无法解析头部行 {raw_line!r}（头部有误）")
            key, value = raw_line.split(":", 1)
            headers[key.strip().lower()] = value.strip()
        disp = headers.get("content-disposition")
        if disp is None:
            raise FontError("multipart 部件头部",
                            "缺少 Content-Disposition（头部有误）")
        name, filename = _parse_content_disposition(
            disp, "multipart 部件头部")

        # ---- part body, streamed up to the next boundary marker ----
        if filename:
            fd, tmp_path = tempfile.mkstemp(prefix="upload-", dir=tmp_dir)
            try:
                with os.fdopen(fd, "wb") as out:
                    size = _copy_body(reader, marker, out,
                                      f"部件 '{name}'")
            except BaseException:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
            result[name] = UploadedFile(
                tmp_path, os.path.basename(filename), size)
        else:
            mem = bytearray()

            class _MemSink:
                def write(self, data: bytes) -> int:
                    if len(mem) + len(data) > MAX_TEXT_BYTES:
                        raise FontError(
                            f"部件 '{name}'", "文本字段超出长度上限")
                    mem.extend(data)
                    return len(data)

            _copy_body(reader, marker, _MemSink(), f"部件 '{name}'")
            result[name] = bytes(mem).decode("utf-8", "replace")
    return result


def _copy_body(reader: "_Reader", marker: bytes, sink, location: str) -> int:
    """Copy body bytes until ``CRLF + boundary``; consume that marker.

    On return the buffer starts exactly at the dash-boundary line
    (``--boundary`` followed by CRLF or ``--``), which the main loop validates.
    Lookalike marker bytes inside the body are skipped via suffix checks.
    """
    written = 0
    search_from = 0
    while True:
        idx = reader.buf.find(marker, search_from)
        if idx >= 0:
            tail_pos = idx + len(marker)
            # Ensure the two suffix bytes are buffered so a false marker whose
            # suffix is incomplete can be disambiguated after another read.
            if len(reader.buf) < tail_pos + 2 and not reader.eof:
                reader.fill()
                continue
            suffix = bytes(reader.buf[tail_pos:tail_pos + 2])
            if suffix not in (b"\r\n", b"--"):
                # Lookalike bytes inside the body; keep scanning past it.
                search_from = idx + len(marker)
                continue
            # Real boundary.  Flush everything before it, then drop the body
            # and the boundary's leading CRLF so the buffer starts exactly at
            # the dash-boundary line the main loop expects.
            if idx:
                sink.write(bytes(reader.buf[:idx]))
                written += idx
            del reader.buf[:idx + 2]
            return written
        if reader.eof:
            raise FontError(location,
                            "multipart 数据在结束边界前被截断（头部有误）")
        # No marker in the current buffer.  Always retain a marker-sized tail
        # (a boundary may straddle the next read).  When a lookalike was ruled
        # out at search_from, never drain past it so its bytes stay available
        # for re-scanning; otherwise drain the full safe prefix.
        tail_safe = max(0, len(reader.buf) - (len(marker) - 1))
        drainable = min(tail_safe, search_from) if search_from else tail_safe
        if drainable:
            sink.write(bytes(reader.buf[:drainable]))
            written += drainable
            del reader.buf[:drainable]
            search_from = max(0, search_from - drainable)
        reader.fill()
