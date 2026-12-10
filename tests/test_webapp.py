"""End-to-end tests for the WSGI web application, all in-process."""

import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import webapp

FIX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "fixtures")
BOUNDARY = "webtestboundary"


def multipart_body(fields: dict[str, bytes | str],
                   files: dict[str, tuple[str, bytes]]
                   ) -> tuple[str, bytes]:
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{BOUNDARY}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(value.encode() if isinstance(value, str) else value)
        chunks.append(b"\r\n")
    for name, (filename, payload) in files.items():
        chunks.append(f"--{BOUNDARY}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\n'.encode())
        chunks.append(b"Content-Type: application/octet-stream\r\n\r\n")
        chunks.append(payload)
        chunks.append(b"\r\n")
    chunks.append(f"--{BOUNDARY}--\r\n".encode())
    body = b"".join(chunks)
    return f"multipart/form-data; boundary={BOUNDARY}", body


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp(prefix="webapp-")
        self.app = webapp.create_app(self.data_dir)
        with open(os.path.join(FIX, "sample-collection.ttc"), "rb") as f:
            self.good_ttc = f.read()
        with open(os.path.join(FIX, "revised-font.ttf"), "rb") as f:
            self.good_ttf = f.read()

    def _call(self, path: str, method: str = "GET",
              ctype: str = "", body: bytes = b""):
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "CONTENT_TYPE": ctype,
            "CONTENT_LENGTH": str(len(body)),
            "wsgi.input": io.BytesIO(body),
        }
        captured = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = dict(headers)

        result = self.app(environ, start_response)
        payload = b"".join(result)
        return captured, payload

    def _post_multipart(self, path, fields=None, files=None):
        ctype, body = multipart_body(fields or {}, files or {})
        return self._call(path, "POST", ctype, body)

    def test_health(self):
        info, body = self._call("/api/health")
        self.assertTrue(info["status"].startswith("200"))
        self.assertTrue(json.loads(body)["ok"])

    def test_upload_lists_three_fonts(self):
        info, body = self._post_multipart(
            "/api/collections",
            files={"file": ("c.ttc", self.good_ttc)})
        self.assertTrue(info["status"].startswith("200"), body)
        meta = json.loads(body)
        self.assertEqual(meta["num_fonts"], 3)
        self.assertEqual([f["family"] for f in meta["fonts"]],
                         ["制版宋体 Demo", "制版黑体 Demo", "制版楷体 Demo"])
        self.assertTrue(meta["session_id"])

    def test_corrupt_upload_rejected_with_location(self):
        with open(os.path.join(FIX, "corrupted-bad-magic.ttc"), "rb") as f:
            bad = f.read()
        info, body = self._post_multipart(
            "/api/collections", files={"file": ("bad.ttc", bad)})
        self.assertTrue(info["status"].startswith("400"), body)
        err = json.loads(body)
        self.assertEqual(err["error"], "FONT_VALIDATION")
        self.assertIn("ttcf", err["message"])
        self.assertTrue(err["location"])

    def _upload_good(self):
        info, body = self._post_multipart(
            "/api/collections",
            files={"file": ("c.ttc", self.good_ttc)})
        return json.loads(body)

    def test_rejected_upload_does_not_create_session(self):
        before = set(os.listdir(os.path.join(self.data_dir, "sessions")))
        with open(os.path.join(FIX, "corrupted-bad-checksum.ttc"), "rb") as f:
            bad = f.read()
        info, _ = self._post_multipart(
            "/api/collections", files={"file": ("bad.ttc", bad)})
        self.assertTrue(info["status"].startswith("400"))
        after = set(os.listdir(os.path.join(self.data_dir, "sessions")))
        self.assertEqual(before, after)

    def test_replace_then_chain_again_then_download(self):
        meta = self._upload_good()
        sid = meta["session_id"]
        # First replacement at position 0.
        info, body = self._post_multipart(
            f"/api/collections/{sid}/replace",
            fields={"index": "0"},
            files={"file": ("r.ttf", self.good_ttf)})
        self.assertTrue(info["status"].startswith("200"), body)
        gen2 = json.loads(body)
        self.assertEqual(gen2["generation"], 2)
        self.assertEqual(gen2["fonts"][0]["family"], "制版宋体 修订版")
        self.assertEqual(gen2["fonts"][1]["family"], "制版黑体 Demo")
        # Chain a second replacement at position 2 on the generated result.
        info, body = self._post_multipart(
            f"/api/collections/{sid}/replace",
            fields={"index": "2"},
            files={"file": ("r.ttf", self.good_ttf)})
        self.assertTrue(info["status"].startswith("200"), body)
        gen3 = json.loads(body)
        self.assertEqual(gen3["generation"], 3)
        self.assertEqual(gen3["fonts"][2]["family"], "制版宋体 修订版")
        self.assertEqual(gen3["fonts"][1]["family"], "制版黑体 Demo")
        # Download returns the current generation as a valid TTC.
        info, payload = self._call(
            f"/api/collections/{sid}/download")
        self.assertTrue(info["status"].startswith("200"))
        self.assertEqual(info["headers"]["Content-Type"], "font/collection")
        self.assertEqual(len(payload), gen3["file_size"])
        self.assertTrue(payload.startswith(b"ttcf"))

    def test_bad_replacement_keeps_loaded_collection_intact(self):
        meta = self._upload_good()
        sid = meta["session_id"]
        # A corrupt TTF must be rejected; the session stays at generation 1.
        with open(os.path.join(FIX, "corrupted-ttf-checksum.ttf"), "rb") as f:
            bad_ttf = f.read()
        info, body = self._post_multipart(
            f"/api/collections/{sid}/replace",
            fields={"index": "0"},
            files={"file": ("bad.ttf", bad_ttf)})
        self.assertTrue(info["status"].startswith("400"), body)
        info, body = self._call(f"/api/collections/{sid}")
        current = json.loads(body)
        self.assertEqual(current["generation"], 1)
        self.assertEqual(current["fonts"][0]["family"], "制版宋体 Demo")

    def test_failed_second_replace_keeps_last_generated_collection(self):
        meta = self._upload_good()
        sid = meta["session_id"]
        # First replacement succeeds -> generation 2.
        info, body = self._post_multipart(
            f"/api/collections/{sid}/replace",
            fields={"index": "0"},
            files={"file": ("r.ttf", self.good_ttf)})
        self.assertTrue(info["status"].startswith("200"), body)
        gen2 = json.loads(body)
        self.assertEqual(gen2["generation"], 2)
        # A second, invalid replacement (out-of-range index) is rejected.
        info, body = self._post_multipart(
            f"/api/collections/{sid}/replace",
            fields={"index": "99"},
            files={"file": ("r.ttf", self.good_ttf)})
        self.assertTrue(info["status"].startswith("400"), body)
        # The last successfully generated collection (gen 2) is still served.
        info, payload = self._call(f"/api/collections/{sid}/download")
        self.assertTrue(info["status"].startswith("200"))
        self.assertEqual(len(payload), gen2["file_size"])
        info, body = self._call(f"/api/collections/{sid}")
        self.assertEqual(json.loads(body)["generation"], 2)

    def test_index_out_of_range_rejected(self):
        meta = self._upload_good()
        sid = meta["session_id"]
        info, body = self._post_multipart(
            f"/api/collections/{sid}/replace",
            fields={"index": "99"},
            files={"file": ("r.ttf", self.good_ttf)})
        self.assertTrue(info["status"].startswith("400"), body)

    def test_unknown_session_404(self):
        info, _ = self._call("/api/collections/deadbeef/download")
        self.assertTrue(info["status"].startswith("404"))

    def test_missing_file_field_rejected(self):
        info, body = self._post_multipart(
            "/api/collections", fields={"other": "x"})
        self.assertTrue(info["status"].startswith("400"), body)

    def test_non_multipart_content_type_rejected(self):
        info, _ = self._call("/api/collections", "POST",
                             "application/json", b"{}")
        self.assertTrue(info["status"].startswith("400"))

    def test_static_index_served(self):
        info, body = self._call("/")
        self.assertTrue(info["status"].startswith("200"))
        self.assertIn("text/html", info["headers"]["Content-Type"])
        self.assertIn(b"TTC", body)


if __name__ == "__main__":
    unittest.main()
