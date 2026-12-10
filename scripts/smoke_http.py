"""Real-socket smoke test: serve the WSGI app in a thread and talk HTTP."""

import http.client
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wsgiref.simple_server import make_server

from app import webapp

FIX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "fixtures")


def multipart(fields, files, boundary="REALHTTPBOUND"):
    out = []
    for name, value in fields.items():
        out.append(f"--{boundary}\r\n".encode())
        out.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                   .encode())
        out.append(value.encode() if isinstance(value, str) else value)
        out.append(b"\r\n")
    for name, (filename, payload) in files.items():
        out.append(f"--{boundary}\r\n".encode())
        out.append(
            f'Content-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\n'.encode())
        out.append(b"Content-Type: application/octet-stream\r\n\r\n")
        out.append(payload)
        out.append(b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    body = b"".join(out)
    return f"multipart/form-data; boundary={boundary}", body


def main():
    data_dir = tempfile.mkdtemp(prefix="smoke-")
    inner = webapp.create_app(data_dir)

    def app(environ, start_response):
        try:
            return inner(environ, start_response)
        except BaseException:
            import traceback
            traceback.print_exc()
            raise

    from wsgiref.simple_server import WSGIRequestHandler
    httpd = make_server("127.0.0.1", 0, app,
                        server_class=webapp._ThreadingServer,
                        handler_class=webapp._QuietHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.2)

    def conn():
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        return c

    # health
    c = conn(); c.request("GET", "/api/health"); r = c.getresponse()
    assert r.status == 200 and json.loads(r.read())["ok"]
    print("health: OK")

    # upload good TTC over a real socket
    ttc = open(os.path.join(FIX, "sample-collection.ttc"), "rb").read()
    ctype, body = multipart({}, {"file": ("c.ttc", ttc)})
    c = conn(); c.request("POST", "/api/collections", body,
                          {"Content-Type": ctype,
                           "Content-Length": str(len(body))})
    r = c.getresponse(); data = json.loads(r.read())
    assert r.status == 200, data
    sid = data["session_id"]
    print("upload: OK, fonts =", [f["family"] for f in data["fonts"]])

    # corrupt upload rejected
    bad = open(os.path.join(FIX, "corrupted-bad-magic.ttc"), "rb").read()
    ctype, body = multipart({}, {"file": ("bad.ttc", bad)})
    c = conn(); c.request("POST", "/api/collections", body,
                          {"Content-Type": ctype,
                           "Content-Length": str(len(body))})
    r = c.getresponse(); err = json.loads(r.read())
    assert r.status == 400 and err["location"], err
    print("corrupt upload rejected: OK ->", err["location"])

    # replacement
    ttf = open(os.path.join(FIX, "revised-font.ttf"), "rb").read()
    ctype, body = multipart({"index": "0"}, {"file": ("r.ttf", ttf)})
    c = conn(); c.request("POST", f"/api/collections/{sid}/replace", body,
                          {"Content-Type": ctype,
                           "Content-Length": str(len(body))})
    r = c.getresponse(); gen2 = json.loads(r.read())
    assert r.status == 200 and gen2["generation"] == 2, gen2
    print("replace: OK ->", gen2["fonts"][0]["family"])

    # download and verify it is a real TTC readable by the parser
    c = conn(); c.request("GET", f"/api/collections/{sid}/download")
    r = c.getresponse()
    payload = r.read()
    assert r.status == 200 and payload.startswith(b"ttcf")
    out_path = os.path.join(data_dir, "downloaded.ttc")
    with open(out_path, "wb") as f:
        f.write(payload)
    from app import sfnt
    parsed = sfnt.parse_ttc(out_path)
    assert parsed.num_fonts == 3
    assert parsed.fonts[0].family == "制版宋体 修订版"
    print("download: OK, valid TTC with", parsed.num_fonts, "fonts")

    httpd.shutdown()
    print("ALL REAL-SOCKET SMOKE TESTS PASSED")


if __name__ == "__main__":
    main()
