"""Font-swap web application: pure-stdlib streaming WSGI service."""

from __future__ import annotations

import json
import os
import threading
import urllib.parse
from wsgiref.simple_server import WSGIServer, WSGIRequestHandler, make_server
from socketserver import ThreadingMixIn

from . import builder, multipart, sfnt
from .limited_stream import LengthLimitedStream
from .storage import Store

MAX_UPLOAD_BYTES = 512 * 1024 * 1024     # 512 MiB hard cap
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, "static")

_rss_lock = threading.Lock()
_rss_baseline = {"value": 0}


def _rss_bytes() -> int:
    """Peak resident set size of this process (Linux /proc)."""
    try:
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


class FontSwapApp:
    def __init__(self, store: Store):
        self.store = store

    # ------------------------------------------------------------------ WSGI
    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "/")
        method = environ.get("REQUEST_METHOD", "GET")
        try:
            if path == "/" and method == "GET":
                return self._serve_static("index.html", "text/html; charset=utf-8",
                                          start_response)
            if path.startswith("/static/") and method == "GET":
                return self._serve_static(
                    path[len("/static/"):], None, start_response)
            if path == "/api/health" and method == "GET":
                return self._json({"ok": True}, start_response)
            if path == "/api/collections" and method == "POST":
                return self._upload_collection(environ, start_response)
            if path.startswith("/api/collections/") and method == "POST" \
                    and path.endswith("/replace"):
                session_id = path.split("/")[3]
                return self._replace(session_id, environ, start_response)
            if path.startswith("/api/collections/") and method == "GET" \
                    and path.endswith("/download"):
                session_id = path.split("/")[3]
                return self._download(session_id, start_response)
            if path.startswith("/api/collections/") and method == "GET":
                session_id = path.split("/")[3]
                return self._meta(session_id, start_response)
            if path == "/api/debug/rss" and method == "GET":
                return self._json(
                    {"rss_hwm_bytes": _rss_bytes(),
                     "baseline_bytes": _rss_baseline["value"]},
                    start_response)
            return self._error(start_response, 404, "NOT_FOUND",
                               f"路径 {path} 不存在")
        except sfnt.FontError as exc:
            return self._error(start_response, 400, "FONT_VALIDATION",
                               exc.message, exc.location)
        except KeyError:
            return self._error(start_response, 404, "SESSION_NOT_FOUND",
                               "合集会话不存在或已被清理")
        except Exception as exc:  # noqa: BLE001 - last-resort guard
            return self._error(start_response, 500, "INTERNAL",
                               f"服务器内部错误: {type(exc).__name__}: {exc}")

    # -------------------------------------------------------------- handlers
    def _upload_collection(self, environ, start_response):
        self._check_size(environ)
        form = self._parse_form(environ)
        upload = form.get("file")
        if not isinstance(upload, multipart.UploadedFile):
            return self._error(start_response, 400, "BAD_REQUEST",
                               "缺少字段 file（TTC 合集文件）")
        try:
            parsed = sfnt.parse_ttc(upload.path, verify_checksums=True)
            sid, sdir = self.store.create_session()
            target = os.path.join(sdir, "gen-1.ttc")
            os.replace(upload.path, target)
            with open(os.path.join(sdir, "current"), "w",
                      encoding="utf-8") as f:
                f.write("1")
            meta = self.store._meta(parsed, 1, "原始合集", target)
            with open(os.path.join(sdir, "meta.json"), "w",
                      encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
        finally:
            # os.replace consumes the temp file on success; remove leftovers.
            if isinstance(upload, multipart.UploadedFile) and \
                    os.path.exists(upload.path):
                upload.close()
        return self._json({"session_id": sid, **meta}, start_response)

    def _replace(self, session_id: str, environ, start_response):
        self._check_size(environ)
        sdir = self.store.session_dir(session_id)
        form = self._parse_form(environ)
        upload = form.get("file")
        if not isinstance(upload, multipart.UploadedFile):
            return self._error(start_response, 400, "BAD_REQUEST",
                               "缺少字段 file（修订 TTF 文件）")
        index_raw = form.get("index", "")
        try:
            font_index = int(str(index_raw))
        except (TypeError, ValueError):
            upload.close()
            return self._error(start_response, 400, "BAD_REQUEST",
                               f"字段 index 不是整数: {index_raw!r}")
        try:
            ttc_path, gen = self.store.current_ttc(session_id)
            parsed = sfnt.parse_ttc(ttc_path, verify_checksums=True)
            if not 0 <= font_index < parsed.num_fonts:
                raise sfnt.FontError(
                    "替换请求",
                    f"字体位置 {font_index} 超出范围 "
                    f"[0, {parsed.num_fonts - 1}]")
            replacement = sfnt.parse_ttf(upload.path, verify_checksums=True)
            out_tmp = os.path.join(sdir, f"gen-{gen + 1}.ttc.part")
            builder.replace_font(ttc_path, parsed, font_index,
                                 upload.path, replacement, out_tmp)
            # Re-parse the product to validate it before publishing.
            new_parsed = sfnt.parse_ttc(out_tmp, verify_checksums=True)
            old_font = parsed.fonts[font_index]
            label = (f"第 {gen + 1} 代：位置 {font_index} "
                     f"({old_font.family or '未命名'}) → "
                     f"{replacement.family or upload.filename}")
            meta = self.store.write_generation(
                session_id, gen + 1, out_tmp, new_parsed, label)
            # Older generations stay on disk so the chain is inspectable; the
            # *current* collection simply advances.
            return self._json({"session_id": session_id, **meta},
                              start_response)
        finally:
            if os.path.exists(upload.path):
                upload.close()

    def _meta(self, session_id: str, start_response):
        meta = self.store.get_meta(session_id)
        return self._json({"session_id": session_id, **meta},
                          start_response)

    def _download(self, session_id: str, start_response):
        path, gen = self.store.current_ttc(session_id)
        size = os.path.getsize(path)
        filename = f"collection-gen{gen}.ttc"
        headers = [
            ("Content-Type", "font/collection"),
            ("Content-Length", str(size)),
            ("Content-Disposition",
             f'attachment; filename="{filename}"'),
        ]
        start_response("200 OK", headers)

        def stream():
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    yield chunk
        return stream()

    # ------------------------------------------------------------- utilities
    def _parse_form(self, environ) -> dict:
        ctype = environ.get("CONTENT_TYPE", "")
        if not ctype.startswith("multipart/form-data"):
            raise sfnt.FontError(
                "请求头",
                f"Content-Type 必须是 multipart/form-data，实际为 {ctype!r}")
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise sfnt.FontError("请求头",
                                 "Content-Length 不是合法整数")
        # Bound reads to the declared body length so a socket-backed input
        # yields EOF instead of blocking once the body is fully received.
        bounded = LengthLimitedStream(environ["wsgi.input"], length)
        return multipart.parse_multipart(bounded, ctype, self.store.tmp_dir)

    @staticmethod
    def _check_size(environ) -> None:
        raw = environ.get("CONTENT_LENGTH")
        if raw is None:
            raise sfnt.FontError("请求头", "缺少 Content-Length")
        try:
            size = int(raw)
        except ValueError:
            raise sfnt.FontError("请求头",
                                 f"Content-Length 不是整数: {raw!r}")
        if size <= 0:
            raise sfnt.FontError("请求头", "请求体为空")
        if size > MAX_UPLOAD_BYTES:
            raise sfnt.FontError(
                "请求头",
                f"上传体积 {size} 字节超过上限 {MAX_UPLOAD_BYTES} 字节")

    @staticmethod
    def _json(payload, start_response, status: str = "200 OK"):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(status, [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ])
        return [body]

    @staticmethod
    def _error(start_response, code: int, error: str, message: str,
               location: str | None = None):
        payload = {"error": error, "location": location, "message": message}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(f"{code} {_STATUS_TEXT[code]}", [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
        ])
        return [body]

    def _serve_static(self, rel: str, forced_type: str | None,
                      start_response):
        # Prevent path traversal.
        rel = urllib.parse.unquote(rel)
        safe = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not safe.startswith(STATIC_DIR + os.sep) or not os.path.isfile(safe):
            return self._error(start_response, 404, "NOT_FOUND",
                               f"静态资源 {rel} 不存在")
        ctype = forced_type or _guess_type(safe)
        with open(safe, "rb") as f:
            body = f.read()
        start_response("200 OK", [
            ("Content-Type", ctype),
            ("Content-Length", str(len(body))),
        ])
        return [body]


_STATUS_TEXT = {400: "Bad Request", 404: "Not Found", 500: "Internal Server Error"}
_MIME = {".html": "text/html; charset=utf-8",
         ".js": "application/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8",
         ".svg": "image/svg+xml"}


def _guess_type(path: str) -> str:
    _, ext = os.path.splitext(path)
    return _MIME.get(ext, "application/octet-stream")


class _ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003 - stdlib signature
        pass


def create_app(data_dir: str) -> FontSwapApp:
    store = Store(data_dir)
    return FontSwapApp(store)


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    data_dir = os.environ.get("DATA_DIR", "/data")
    app = create_app(data_dir)
    with _rss_lock:
        _rss_baseline["value"] = _rss_bytes()
    httpd = make_server(host, port, app, server_class=_ThreadingServer,
                        handler_class=_QuietHandler)
    print(f"字体换字服务已启动: http://{host}:{port}  数据目录={data_dir}",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
