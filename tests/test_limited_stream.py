"""Tests for the Content-Length bounded input stream."""

import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.limited_stream import LengthLimitedStream


class _BlockingTail(io.BytesIO):
    """Mimics a socket stream that blocks (raises) if read past available EOF.

    A real socket BufferedReader never returns b"" while the connection is
    open and no length cap is enforced by the caller.
    """

    def read(self, size=-1):
        if self.tell() >= len(self.getvalue()):
            raise AssertionError("read past available body would block")
        return super().read(size)


class LengthLimitedStreamTests(unittest.TestCase):
    def test_returns_eof_at_declared_length_without_overreading(self):
        raw = b"0123456789"
        stream = LengthLimitedStream(_BlockingTail(raw), len(raw))
        chunks = []
        while True:
            piece = stream.read(3)
            if not piece:
                break
            chunks.append(piece)
        self.assertEqual(b"".join(chunks), raw)
        self.assertEqual(stream.remaining, 0)
        # Further reads stay at EOF and never touch the blocking underlying fd.
        self.assertEqual(stream.read(3), b"")

    def test_default_and_oversized_reads_clamped(self):
        stream = LengthLimitedStream(io.BytesIO(b"abcdef"), 4)
        self.assertEqual(stream.read(), b"abcd")
        self.assertEqual(stream.read(), b"")

    def test_partial_size_then_remainder(self):
        stream = LengthLimitedStream(io.BytesIO(b"abcdef"), 5)
        self.assertEqual(stream.read(2), b"ab")
        self.assertEqual(stream.read(100), b"cde")
        self.assertEqual(stream.read(), b"")

    def test_underlying_early_eof_is_safe(self):
        stream = LengthLimitedStream(io.BytesIO(b"ab"), 10)
        self.assertEqual(stream.read(10), b"ab")
        self.assertEqual(stream.read(10), b"")
        self.assertEqual(stream.remaining, 0)


if __name__ == "__main__":
    unittest.main()
