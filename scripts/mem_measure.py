"""Measure peak RSS growth during upload / replace / download of a big TTC.

The whole HTTP flow is exercised in-process against the real WSGI app:

1. measure idle baseline RSS (VmHWM after serving a tiny health request),
2. stream a 128 MiB multipart upload through the app's parser,
3. run a replacement with a TTF,
4. stream the resulting collection back as the download response.

Peak RSS delta versus idle is printed and asserted against a budget.
"""

from __future__ import annotations

import io
import os
import resource
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import sfnt, webapp

BOUNDARY = "memtestboundary123"
CHUNK = 1 << 16


def peak_rss_bytes() -> int:
    # ru_maxrss is kilobytes on Linux.
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024


class _MultipartStream(io.RawIOBase):
    """Feed a multipart body from a file part without holding it in RAM."""

    def __init__(self, file_path: str, file_field: str, filename: str,
                 extra_fields: dict[str, str] | None = None):
        self._segments: list[bytes] = []
        for name, value in (extra_fields or {}).items():
            self._segments.append(
                (f"--{BOUNDARY}\r\n"
                 f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                 f"{value}\r\n").encode())
        self._segments.append(
            (f"--{BOUNDARY}\r\n"
             f'Content-Disposition: form-data; name="{file_field}"; '
             f'filename="{filename}"\r\n'
             f"Content-Type: application/octet-stream\r\n\r\n").encode())
        self._file = open(file_path, "rb")
        self._closing = f"\r\n--{BOUNDARY}--\r\n".encode()
        self._seg_index = 0
        self._seg_pos = 0
        self._mode = "seg"
        self._length = os.path.getsize(file_path) + sum(
            len(s) for s in self._segments) + len(self._closing)

    @property
    def content_length(self) -> int:
        return self._length

    def readable(self) -> bool:
        return True

    def read(self, size=-1):
        if size is None or size < 0:
            size = CHUNK
        if self._mode == "seg":
            if self._seg_index >= len(self._segments):
                self._mode = "file"
            else:
                seg = self._segments[self._seg_index]
                piece = seg[self._seg_pos:self._seg_pos + size]
                self._seg_pos += len(piece)
                if self._seg_pos >= len(seg):
                    self._seg_index += 1
                    self._seg_pos = 0
                return piece
        if self._mode == "file":
            piece = self._file.read(size)
            if piece:
                return piece
            self._file.close()
            self._mode = "close"
            self._seg_pos = 0
        if self._mode == "close":
            piece = self._closing[self._seg_pos:self._seg_pos + size]
            self._seg_pos += len(piece)
            if self._seg_pos >= len(self._closing):
                self._mode = "done"
            return piece
        return b""


def _request(app, path: str, stream: _MultipartStream, method: str = "POST"):
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "CONTENT_TYPE": f"multipart/form-data; boundary={BOUNDARY}",
        "CONTENT_LENGTH": str(stream.content_length),
        "wsgi.input": stream,
    }
    captured: dict = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    body = b"".join(app(environ, start_response))
    return captured, body


def main() -> int:
    large = sys.argv[1]
    ttf = sys.argv[2]
    budget = int(sys.argv[3]) if len(sys.argv) > 3 else 32 * 1024 * 1024
    data_dir = tempfile.mkdtemp(prefix="memtest-")
    app = webapp.create_app(data_dir)

    # Idle baseline after the app and its caches are initialised.
    base_env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/api/health",
                "CONTENT_TYPE": "", "CONTENT_LENGTH": ""}
    list(app(base_env, lambda s, h: None))
    baseline = peak_rss_bytes()
    print(f"idle peak RSS baseline : {baseline / 1024 / 1024:8.2f} MiB")

    # 1) upload the 128 MiB collection
    up = _MultipartStream(large, "file", "large.ttc")
    info, body = _request(app, "/api/collections", up)
    assert info["status"].startswith("200"), (info, body[:200])
    import json
    meta = json.loads(body)
    sid = meta["session_id"]
    after_upload = peak_rss_bytes()
    print(f"after 128MiB upload     : {after_upload / 1024 / 1024:8.2f} MiB "
          f"(delta {(after_upload - baseline) / 1024 / 1024:6.2f} MiB)")

    # 2) replace position 0
    rep = _MultipartStream(ttf, "file", "revised.ttf",
                           extra_fields={"index": "0"})
    info, body = _request(
        app, f"/api/collections/{sid}/replace", rep)
    assert info["status"].startswith("200"), (info, body[:200])
    after_replace = peak_rss_bytes()
    print(f"after replacement      : {after_replace / 1024 / 1024:8.2f} MiB "
          f"(delta {(after_replace - baseline) / 1024 / 1024:6.2f} MiB)")

    # 3) download the generated collection
    dl_env = {"REQUEST_METHOD": "GET",
              "PATH_INFO": f"/api/collections/{sid}/download",
              "CONTENT_TYPE": "", "CONTENT_LENGTH": ""}
    downloaded = 0
    for chunk in app(dl_env, lambda s, h: None):
        downloaded += len(chunk)
    after_download = peak_rss_bytes()
    print(f"after download         : {after_download / 1024 / 1024:8.2f} MiB "
          f"(delta {(after_download - baseline) / 1024 / 1024:6.2f} MiB)")
    print(f"downloaded bytes       : {downloaded:,} "
          f"(source {os.path.getsize(large):,})")

    growth = after_download - baseline
    print(f"PEAK RSS GROWTH        : {growth / 1024 / 1024:8.2f} MiB "
          f"(budget {budget / 1024 / 1024:.0f} MiB)")
    if growth > budget:
        print("FAIL: RSS growth exceeded budget")
        return 1
    print("PASS: RSS growth within budget")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
