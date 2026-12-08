"""本机管理 HTTP 服务。

与公网只读 serve 完全分离：默认只监听 127.0.0.1:8100，必须设置
KEMO_MARKET_ADMIN_TOKEN 才能启动。页面使用服务端渲染 + 同源静态资源，
所有写接口要求会话、CSRF 与发布状态 revision。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from . import publication
from .admin_service import AdminError, AdminService
from .schema import MAX_PACKAGE_BYTES

DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8100
TOKEN_ENV = "KEMO_MARKET_ADMIN_TOKEN"
SESSION_SECRET_ENV = "KEMO_MARKET_ADMIN_SESSION_SECRET"
SESSION_COOKIE = "kemo_admin_session"
CSRF_COOKIE = "kemo_admin_csrf"
SESSION_TTL_SECONDS = 8 * 60 * 60
MAX_BODY_BYTES = MAX_PACKAGE_BYTES + 1024 * 1024

_ASSETS = {
    "admin.css": "text/css; charset=utf-8",
    "admin.js": "text/javascript; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}


class AdminRequestError(AdminError):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(code, message, status=status)


class AdminSession:
    auth_error = AdminRequestError
    admin_token: str = ""
    session_secret: bytes = b""

    def _cookies(self) -> SimpleCookie:
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            return SimpleCookie()
        return cookie

    def _csrf_cookie(self) -> str:
        morsel = self._cookies().get(CSRF_COOKIE)
        value = morsel.value if morsel else ""
        return value if re.fullmatch(r"[A-Za-z0-9_-]{32,64}", value) else ""

    def _ensure_csrf(self) -> tuple[str, str | None]:
        existing = self._csrf_cookie()
        if existing:
            return existing, None
        token = secrets.token_urlsafe(32)
        header = (
            f"{CSRF_COOKIE}={token}; Path=/admin; SameSite=Strict; Max-Age={SESSION_TTL_SECONDS}"
        )
        return token, header

    def _require_csrf(self) -> None:
        cookie = self._csrf_cookie()
        supplied = self.headers.get("X-CSRF-Token", "")
        if not cookie or not supplied.isascii() or not hmac.compare_digest(cookie, supplied):
            raise self.auth_error("csrf_failed", "CSRF 校验失败，请刷新页面后重试", status=403)

    def _session_cookie_value(self) -> str:
        cookie = self._cookies()
        morsel = cookie.get(SESSION_COOKIE)
        return morsel.value if morsel else ""

    def _issue_session(self) -> str:
        issued = int(time.time())
        nonce = secrets.token_hex(8)
        payload = f"v1.{issued}.{nonce}"
        signature = hmac.new(self.session_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{signature}"

    def _session_valid(self) -> bool:
        value = self._session_cookie_value()
        if not value:
            return False
        parts = value.split(".")
        if len(parts) != 4 or parts[0] != "v1" or not re.fullmatch(r"[0-9a-f]{64}", parts[3]):
            return False
        try:
            issued = int(parts[1])
        except ValueError:
            return False
        payload = ".".join(parts[:3])
        signature = hmac.new(self.session_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, parts[3]):
            return False
        now = time.time()
        if issued > now + 300 or now - issued > SESSION_TTL_SECONDS:
            return False
        return True

    def _require_session(self) -> None:
        if not self._session_valid():
            raise self.auth_error("unauthorized", "请先登录管理端", status=401)

    def _session_header(self) -> list[tuple[str, str]]:
        return [
            (
                "Set-Cookie",
                f"{SESSION_COOKIE}={self._issue_session()}; Path=/admin; "
                f"HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL_SECONDS}",
            )
        ]

    def _clear_session_header(self) -> list[tuple[str, str]]:
        return [
            (
                "Set-Cookie",
                f"{SESSION_COOKIE}=; Path=/admin; HttpOnly; SameSite=Strict; Max-Age=0",
            )
        ]


class AdminHandler(AdminSession, BaseHTTPRequestHandler):
    server_version = f"kemo-plugin-market-admin/{__version__}"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # 由 serve_admin 注入
    service: AdminService
    quiet: bool = False

    _login_failures: dict[str, list[float]] = {}
    _login_lock = threading.Lock()

    # ---------------------------------------------------------------- responses

    def _security_headers(self) -> list[tuple[str, str]]:
        return [
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"),
            (
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self'; script-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                "form-action 'self'; frame-ancestors 'none'",
            ),
        ]

    def _respond(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        head: bool = False,
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in self._security_headers():
            self.send_header(name, value)
        for name, value in headers or []:
            self.send_header(name, value)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, status: int, payload: dict, *, headers: list[tuple[str, str]] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._respond(status, body, "application/json; charset=utf-8", headers=headers)

    def _ok(
        self,
        data,
        *,
        revision: int | None = None,
        headers: list[tuple[str, str]] | None = None,
    ) -> None:
        payload: dict = {"ok": True, "data": data}
        if revision is not None:
            payload["revision"] = revision
        self._json(200, payload, headers=headers)

    def _error(self, error: AdminError) -> None:
        self._json(
            error.status,
            {"ok": False, "error": {"code": error.code, "message": error.message}},
        )

    # ---------------------------------------------------------------- body / revision

    def _read_body(self, limit: int = MAX_BODY_BYTES) -> bytes:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError:
            raise AdminRequestError("bad_request", "Content-Length 不合法") from None
        if length < 0:
            raise AdminRequestError("bad_request", "Content-Length 不合法")
        if length > limit:
            self.close_connection = True
            raise AdminRequestError("too_large", f"请求体超过 {limit} 字节", status=413)
        return self.rfile.read(length) if length else b""

    def _json_body(self, limit: int = MAX_BODY_BYTES) -> dict:
        raw = self._read_body(limit)
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise AdminRequestError("bad_json", "请求体必须是合法 JSON") from None
        if not isinstance(value, dict):
            raise AdminRequestError("bad_json", "请求体必须是 JSON 对象")
        return value

    def _revision_from(self, body: dict | None = None) -> int:
        raw = self.headers.get("X-Market-Revision")
        if raw is None and body is not None:
            raw = body.get("revision")
        if raw is None:
            raise AdminRequestError("revision_required", "缺少发布状态 revision")
        if isinstance(raw, bool):
            raise AdminRequestError("revision_required", "revision 必须是整数")
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise AdminRequestError("revision_required", "revision 必须是整数") from None
        if value < 1:
            raise AdminRequestError("revision_required", "revision 必须是从 1 开始的整数")
        return value

    # ---------------------------------------------------------------- routing

    def do_GET(self) -> None:
        self._handle("GET")

    def do_HEAD(self) -> None:
        self._handle("GET", head=True)

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def _handle(self, method: str, *, head: bool = False) -> None:
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
            if path in {"/", "/admin", "/admin/"}:
                if method != "GET":
                    raise AdminRequestError("method_not_allowed", "方法不允许", status=405)
                self._serve_page(head=head)
                return
            if path in {
                "/admin/assets/admin.css",
                "/admin/assets/admin.js",
                "/admin/assets/favicon.svg",
            }:
                if method != "GET":
                    raise AdminRequestError("method_not_allowed", "方法不允许", status=405)
                self._serve_asset(path.rsplit("/", 1)[-1], head=head)
                return
            if path.startswith("/admin/api/"):
                self._handle_api(method, path, parse_qs(parsed.query))
                return
            raise AdminRequestError("not_found", "页面不存在", status=404)
        except AdminError as exc:
            self._error(exc)
        except publication.RevisionConflict as exc:
            self._error(AdminError("revision_conflict", str(exc), status=409))
        except publication.StateError as exc:
            self._error(AdminError("state_error", str(exc), status=500))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 - 管理服务不能把栈泄露给浏览器
            if not self.quiet:
                print(f"admin error: {exc!r}", file=sys.stderr, flush=True)
            self._error(AdminError("internal_error", "管理服务内部错误", status=500))

    def _serve_page(self, *, head: bool = False) -> None:
        token, cookie_header = self._ensure_csrf()
        template = (Path(__file__).parent / "templates" / "admin.html").read_text(encoding="utf-8")
        body = template.replace("{{CSRF_TOKEN}}", token).replace("{{VERSION}}", __version__)
        headers = [("Set-Cookie", cookie_header)] if cookie_header else []
        self._respond(
            200,
            body.encode("utf-8"),
            "text/html; charset=utf-8",
            head=head,
            headers=headers,
        )

    def _serve_asset(self, name: str, *, head: bool = False) -> None:
        content_type = _ASSETS.get(name)
        if content_type is None:
            raise AdminRequestError("not_found", "资源不存在", status=404)
        path = Path(__file__).parent / "admin_assets" / name
        if not path.is_file():
            raise AdminRequestError("not_found", "资源不存在", status=404)
        self._respond(200, path.read_bytes(), content_type, head=head)

    def _handle_api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        if path == "/admin/api/login" and method == "POST":
            self._login()
            return
        if path == "/admin/api/logout" and method == "POST":
            self._logout()
            return
        if path == "/admin/api/session" and method == "GET":
            self._ok({"authenticated": self._session_valid()})
            return

        self._require_session()

        if path == "/admin/api/overview" and method == "GET":
            data = self.service.overview()
            self._ok(data, revision=data.get("revision"))
            return
        if path == "/admin/api/packages" and method == "GET":
            packages = self.service.list_packages()
            state = self.service._state()
            self._ok({"packages": packages, "index": self.service.overview()["index"]}, revision=state.revision)
            return
        if path == "/admin/api/settings" and method == "GET":
            data = self.service.get_settings()
            self._ok(data, revision=data.get("revision"))
            return
        if path == "/admin/api/logs" and method == "GET":
            level = (query.get("level") or [""])[0]
            needle = (query.get("q") or [""])[0]
            try:
                limit = int((query.get("limit") or ["100"])[0])
            except ValueError:
                limit = 100
            self._ok({"logs": self.service.read_logs(level=level, query=needle, limit=limit)})
            return
        if path == "/admin/api/logs/export" and method == "GET":
            body = self.service.export_logs().encode("utf-8")
            self._respond(
                200,
                body,
                "text/plain; charset=utf-8",
                headers=[("Content-Disposition", 'attachment; filename="kemo-market-admin.log"')],
            )
            return

        if path == "/admin/api/uploads/preview" and method == "POST":
            self._require_csrf()
            filename = (query.get("filename") or [""])[0]
            body = self._read_body(limit=MAX_BODY_BYTES)
            data = self.service.preview_upload(filename, body)
            self._ok(data, revision=data.get("revision"))
            return

        if path == "/admin/api/uploads/commit" and method == "POST":
            self._require_csrf()
            body = self._json_body()
            revision = self._revision_from(body)
            relay = self.service.commit_upload(str(body.get("token") or ""), expected_revision=revision)
            self._ok(relay, revision=relay.get("revision"))
            return

        if path == "/admin/api/build" and method == "POST":
            self._require_csrf()
            body = self._json_body()
            revision = self._revision_from(body)
            relay = self.service.build_index(expected_revision=revision)
            self._ok(relay, revision=relay.get("revision"))
            return

        if path == "/admin/api/verify" and method == "POST":
            self._require_csrf()
            body = self._json_body()
            relay = self.service.verify(body.get("url") if isinstance(body.get("url"), str) else None)
            self._ok(relay)
            return

        if path == "/admin/api/settings" and method == "PUT":
            self._require_csrf()
            body = self._json_body()
            revision = self._revision_from(body)
            data = self.service.save_settings(body, expected_revision=revision)
            self._ok(data, revision=data.get("revision"))
            return

        action_match = None
        if method == "POST":
            action_match = _match_package_action(path)
            if action_match:
                self._require_csrf()
                body = self._json_body()
                revision = self._revision_from(body)
                filename, action = action_match
                if action == "unlist":
                    relay = self.service.unlist(filename, expected_revision=revision)
                else:
                    relay = self.service.restore(filename, expected_revision=revision)
                self._ok(relay, revision=relay.get("revision"))
                return

        if method == "DELETE":
            delete_match = _match_package_delete(path)
            if delete_match:
                self._require_csrf()
                body = self._json_body()
                revision = self._revision_from(body)
                relay = self.service.delete(delete_match, expected_revision=revision)
                self._ok(relay, revision=relay.get("revision"))
                return

        raise AdminRequestError("not_found", "接口不存在", status=404)

    # ---------------------------------------------------------------- auth routes

    def _login_allowed(self) -> bool:
        host = self.client_address[0]
        now = time.time()
        with self._login_lock:
            attempts = [stamp for stamp in self._login_failures.get(host, []) if now - stamp < 300]
            self._login_failures[host] = attempts
            return len(attempts) < 5

    def _record_login_failure(self) -> None:
        host = self.client_address[0]
        with self._login_lock:
            self._login_failures.setdefault(host, []).append(time.time())

    def _login(self) -> None:
        self._require_csrf()
        if not self._login_allowed():
            raise AdminRequestError("rate_limited", "登录失败次数过多，请稍后再试", status=429)
        body = self._json_body()
        supplied = str(body.get("token") or "")
        if not supplied or not hmac.compare_digest(
            supplied.encode("utf-8"), self.admin_token.encode("utf-8")
        ):
            self._record_login_failure()
            raise AdminRequestError("invalid_token", "管理令牌不正确", status=401)
        with self._login_lock:
            self._login_failures.pop(self.client_address[0], None)
        self._ok({"authenticated": True}, headers=self._session_header())

    def _logout(self) -> None:
        self._require_csrf()
        self._ok({"authenticated": False}, headers=self._clear_session_header())

    # ---------------------------------------------------------------- logging

    def log_message(self, fmt: str, *args) -> None:
        if self.quiet:
            return
        sys.stdout.write("%s %s\n" % (self.address_string(), fmt % args))
        sys.stdout.flush()


def _match_package_action(path: str):
    prefix = "/admin/api/packages/"
    if not path.startswith(prefix):
        return None
    tail = path[len(prefix):]
    if "/" not in tail:
        return None
    filename, action = tail.rsplit("/", 1)
    if action not in {"unlist", "list"} or not filename:
        return None
    return unquote(filename), action


def _match_package_delete(path: str):
    prefix = "/admin/api/packages/"
    if not path.startswith(prefix):
        return None
    filename = path[len(prefix):]
    if not filename or "/" in filename:
        return None
    return unquote(filename)


def serve_admin(
    root: Path,
    *,
    bind: str = DEFAULT_BIND,
    port: int = DEFAULT_PORT,
    token: str | None = None,
    session_secret: bytes | str | None = None,
    quiet: bool = False,
    ready: threading.Event | None = None,
    server_factory: type[ThreadingHTTPServer] = ThreadingHTTPServer,
) -> None:
    root = Path(root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"内容根不存在：{root}")

    token = token if token is not None else os.environ.get(TOKEN_ENV, "")
    if not token:
        raise RuntimeError(f"未设置环境变量 {TOKEN_ENV}，管理服务拒绝启动")

    if session_secret is None:
        session_secret = os.environ.get(SESSION_SECRET_ENV, "").encode("utf-8")
    elif isinstance(session_secret, str):
        session_secret = session_secret.encode("utf-8")
    secret = session_secret or secrets.token_bytes(32)

    # 启动前先确认 market.yaml 可用
    from . import config as config_module

    config_module.load(root)

    service = AdminService(root)
    handler = type(
        "BoundAdminHandler",
        (AdminHandler,),
        {
            "service": service,
            "admin_token": token,
            "session_secret": secret,
            "quiet": quiet,
        },
    )

    httpd = server_factory((bind, port), handler)
    httpd.daemon_threads = True
    try:
        print(
            f"kemo-plugin-market admin 监听 {bind}:{port} 内容根={root}"
            f"（令牌来自 {TOKEN_ENV}）",
            flush=True,
        )
        if ready is not None:
            ready.set()
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
