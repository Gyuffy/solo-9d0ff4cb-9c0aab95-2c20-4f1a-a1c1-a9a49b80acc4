"""Content-Length bounded wrapper around a WSGI input stream.

A socket-backed ``wsgi.input`` (e.g. wsgiref's BufferedReader) blocks in
``read()`` even after the whole request body has already arrived, because the
socket itself stays open.  The multipart parser must see a clean EOF once the
declared body length is consumed, otherwise it would block forever waiting for
bytes that can never come.  This wrapper enforces that boundary purely in
userspace, with no buffering of the whole body.
"""

from __future__ import annotations


class LengthLimitedStream:
    def __init__(self, stream, length: int):
        self._stream = stream
        self._remaining = length

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        if size is None or size < 0 or size > self._remaining:
            size = self._remaining
        chunk = self._stream.read(size)
        if not chunk:
            # Underlying stream ended before Content-Length bytes arrived.
            self._remaining = 0
            return b""
        self._remaining -= len(chunk)
        return chunk

    @property
    def remaining(self) -> int:
        return self._remaining
