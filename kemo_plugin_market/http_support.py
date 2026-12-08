"""同源 JSON 接口、受限请求体与轻量限流。"""

from __future__ import annotations

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore, Lock

from .agent_contract.wire import StoreError, object_from
from .fs import LockTimeout


class RateLimit:
    def __init__(self):
        self.lock = Lock()
        self.attempts = {}
        self.next_sweep = 0

    def check(self, key, limit, seconds):
        stamp = time.monotonic()
        with self.lock:
            if stamp >= self.next_sweep:
                self.attempts = {k: [t for t in times if t > stamp] for k, times in self.attempts.items()
                                 if times[-1] > stamp}
                self.next_sweep = stamp + 60
            if key not in self.attempts and len(self.attempts) >= 8192:
                raise StoreError("rate_limited", "请求过多，请稍后再试", 429)
            times = [t for t in self.attempts.get(key, ()) if t > stamp]
            if len(times) >= limit:
                raise StoreError("rate_limited", "请求次数过多，请稍后再试", 429)
            times.append(stamp + seconds)
            self.attempts[key] = times

    def clear(self, key):
        with self.lock:
            self.attempts.pop(key, None)


class LimitedServer(ThreadingHTTPServer):
    def __init__(self, address, handler):
        self.slots = BoundedSemaphore(16)
        super().__init__(address, handler)

    def process_request(self, request, addr):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, addr)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, addr):
        try:
            super().process_request_thread(request, addr)
        finally:
            self.slots.release()


class JsonHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "kemo-market"
    sys_version = ""
    quiet = False

    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def _security_headers(self):
        return [
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"),
            ("Content-Security-Policy",
             "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
             "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"),
        ]

    def _respond(self, status, body, content_type, *, head=False, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (*self._security_headers(), *(headers or ())):
            self.send_header(name, value)
        self.end_headers()
        if not head and self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, payload, *, headers=None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._respond(status, body, "application/json; charset=utf-8", headers=headers)

    def _ok(self, data, *, headers=None, revision=None):
        payload = {"ok": True, "data": data}
        if revision is None and isinstance(data, dict):
            revision = data.get("revision")
        if revision is not None:
            payload["revision"] = revision
        self._json(200, payload, headers=headers)

    def _error(self, exc, *, validation=False):
        self.close_connection = True
        payload = {"error": {"code": exc.code, "message": str(exc), "status": exc.status}}
        if validation:
            payload.update(errors=[str(exc)], warnings=[])
        self._json(exc.status, payload)

    def _read_body(self, limit):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
            raise StoreError("invalid_request", "请求必须使用单个 Content-Length")
        size = lengths[0] if lengths else "0"
        if not size.isascii() or not size.isdecimal() or len(size) > 10:
            raise StoreError("invalid_request", "Content-Length 不合法")
        length = int(size)
        if length > limit:
            raise StoreError("too_large", f"请求体超过 {limit} 字节", 413)
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise StoreError("invalid_request", "请求体不完整")
        return raw

    def _json_body(self, limit=32 * 1024):
        return object_from(self._read_body(limit) or b"{}", "bad_json")

    def _safe_dispatch(self, dispatch):
        try:
            dispatch()
        except StoreError as exc:
            self._error(exc)
        except LockTimeout as exc:
            self._error(StoreError("lock_busy", str(exc), 503))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as exc:
            print(f"{self.server_version} 请求失败：{type(exc).__name__}", file=sys.stderr, flush=True)
            self._error(StoreError("internal_error", "服务内部错误，请核对状态或存储", 500))

    def send_error(self, code, message=None, explain=None):
        if code == 501:
            code = 405
        self._error(StoreError("request_failed", "方法不允许" if code == 405 else "请求无效", code))

    def log_request(self, code="-", size="-"):
        if not self.quiet:
            print(f"{self.server_version} HTTP {code}", flush=True)


def serve_http(handler, *, bind, port, ready, server_factory):
    if bind not in {"127.0.0.1", "0.0.0.0"}:
        raise StoreError("invalid_bind", "服务只允许监听 127.0.0.1 或 0.0.0.0")
    with server_factory((bind, port), handler) as httpd:
        print(f"{handler.server_version} 监听 {bind}:{httpd.server_address[1]}", flush=True)
        if ready is not None:
            ready.set()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
