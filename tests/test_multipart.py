"""Tests for the streaming multipart/form-data parser."""

import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import multipart
from app.sfnt import FontError


def build_body(boundary: str, parts: list[tuple[str, bytes, str | None]]
               ) -> tuple[str, bytes]:
    """parts: (field name, payload, filename or None)."""
    lines = []
    for name, payload, filename in parts:
        lines.append(b"--" + boundary.encode())
        if filename is None:
            lines.append(
                f'Content-Disposition: form-data; name="{name}"'.encode())
        else:
            lines.append(
                f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"'.encode())
            lines.append(b"Content-Type: application/octet-stream")
        lines.append(b"")
        lines.append(payload)
    lines.append(b"--" + boundary.encode() + b"--")
    ctype = f"multipart/form-data; boundary={boundary}"
    return ctype, b"\r\n".join(lines)


class _ChunkedStream(io.BytesIO):
    """Yield tiny chunks so boundary-splitting paths are exercised."""

    def __init__(self, data: bytes, chunk: int = 7):
        super().__init__(data)
        self.chunk = chunk

    def read(self, size=-1):
        size = min(size if size and size > 0 else self.chunk, self.chunk)
        return super().read(size)


class MultipartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _parse(self, body: bytes, ctype: str, chunked: bool = True):
        stream = _ChunkedStream(body) if chunked else io.BytesIO(body)
        return multipart.parse_multipart(stream, ctype, self.tmp)

    def test_text_and_file_roundtrip(self):
        ctype, body = build_body("BOUND", [
            ("index", b"2", None),
            ("file", b"\x00\x01\x02fontbytes", "a.ttf"),
        ])
        form = self._parse(body, ctype)
        self.assertEqual(form["index"], "2")
        up = form["file"]
        self.assertIsInstance(up, multipart.UploadedFile)
        with open(up.path, "rb") as f:
            self.assertEqual(f.read(), b"\x00\x01\x02fontbytes")
        self.assertEqual(up.size, len(b"\x00\x01\x02fontbytes"))

    def test_boundary_split_across_chunks(self):
        payload = b"X" * 5000
        ctype, body = build_body("zz", [("file", payload, "big.bin")])
        for chunk in (1, 3, 5, 64, 4096):
            form = self._parse(body, ctype)
            up = form["file"]
            with open(up.path, "rb") as f:
                self.assertEqual(f.read(), payload, f"chunk={chunk}")

    def test_marker_like_bytes_inside_body(self):
        # Body contains bytes resembling the boundary; must not confuse parser.
        payload = b"pre--BOUND\r\n" + b"Q" * 100 + b"\r\n--BOUND-tail"
        ctype, body = build_body("BOUND", [("file", payload, "x.bin")])
        form = self._parse(body, ctype)
        with open(form["file"].path, "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_missing_boundary_rejected(self):
        with self.assertRaises(FontError):
            self._parse(b"whatever", "multipart/form-data")

    def test_truncated_body_rejected(self):
        ctype, body = build_body("b", [("file", b"data", "x")])
        with self.assertRaises(FontError):
            self._parse(body[: len(body) // 2], ctype)

    def test_bad_disposition_rejected(self):
        body = (b"--b\r\nContent-Type: text/plain\r\n\r\nx\r\n--b--")
        with self.assertRaises(FontError):
            self._parse(body, "multipart/form-data; boundary=b")

    def test_large_upload_uses_small_memory(self):
        size = 20 * 1024 * 1024
        ctype = "multipart/form-data; boundary=L"
        head = (b"--L\r\nContent-Disposition: form-data; name=\"file\"; "
                b"filename=\"big\"\r\nContent-Type: application/octet-stream"
                b"\r\n\r\n")
        tail = b"\r\n--L--"

        class BigStream:
            def __init__(self):
                self.left = size
                self.stage = 0
                self.head = head
                self.tail = tail

            def read(self, n=-1):
                if self.head:
                    chunk = self.head[:n]
                    self.head = self.head[n:]
                    return chunk
                if self.left > 0:
                    n = min(n, self.left, 1 << 16)
                    self.left -= n
                    return b"\xa5" * n
                if self.tail:
                    chunk = self.tail[:n]
                    self.tail = self.tail[n:]
                    return chunk
                return b""

        form = multipart.parse_multipart(BigStream(), ctype, self.tmp)
        up = form["file"]
        self.assertEqual(up.size, size)
        self.assertEqual(os.path.getsize(up.path), size)


if __name__ == "__main__":
    unittest.main()
