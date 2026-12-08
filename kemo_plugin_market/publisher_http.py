"""管理台与投稿入口各自绑定明确的本地 HTTP 服务。"""

from __future__ import annotations

import hmac
import ipaddress
import os
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import parse_qs, unquote, urlsplit

import yaml

from . import __version__
from .admin import AdminSession, SESSION_SECRET_ENV, TOKEN_ENV
from .agent_contract import INDEX_NAME, ZIP_MAX
from .agent_contract.wire import StoreError
from .capability import Market
from .fs import read_bounded
from .http_support import JsonHandler, LimitedServer, RateLimit, serve_http
from .intake import Inbox, SUB_ID, TTL, read_settings
from .public_verify import verify_capability

_PATH = Path(__file__).parent
_ASSETS = {
    "admin.css": "text/css; charset=utf-8",
    "market-ui.js": "text/javascript; charset=utf-8",
    "publisher.css": "text/css; charset=utf-8",
    "publisher.js": "text/javascript; charset=utf-8",
    "submit.js": "text/javascript; charset=utf-8",
    "favicon.svg": "image/svg+xml",
}


def _revision(value):
    if type(value) is not int or value < 1:
        raise StoreError("revision_required", "需要正整数 expected_revision")
    return value


class PublisherHandler(JsonHandler):
    def do_GET(self):
        self._safe_dispatch(lambda: self.dispatch("GET"))

    do_HEAD = do_GET

    def do_POST(self):
        self._safe_dispatch(lambda: self.dispatch("POST"))

    def do_PUT(self):
        self._safe_dispatch(lambda: self.dispatch("PUT"))

    @staticmethod
    def _method(actual, *allowed):
        if actual not in allowed:
            raise StoreError("method_not_allowed", "方法不允许", 405)

    def _asset(self, name, *, allowed):
        if name not in allowed:
            raise StoreError("not_found", "资源不存在", 404)
        self._respond(200, (_PATH / "admin_assets" / name).read_bytes(), _ASSETS[name])

    def _template(self, name, *, csrf="", headers=None):
        text = (_PATH / "templates" / name).read_text(encoding="utf-8")
        self._respond(200, text.replace("{{CSRF_TOKEN}}", csrf).replace("{{VERSION}}", __version__).encode(),
                      "text/html; charset=utf-8", headers=headers)

    def _upload(self, query):
        try:
            filename = (parse_qs(query, max_num_fields=4).get("filename") or [""])[0]
        except ValueError:
            raise StoreError("invalid_request", "上传参数过多") from None
        return filename, self._read_body(ZIP_MAX)

    def _preview(self, fn, query, **kwargs):
        if not self.previews.acquire(blocking=False):
            raise StoreError("preview_busy", "静态校验繁忙，请稍后再试", 503)
        try:
            filename, raw = self._upload(query)
            self._ok(fn(filename, raw, **kwargs))
        except StoreError as exc:
            self._error(exc, validation=True)
        finally:
            self.previews.release()


class PublisherAdmin(AdminSession, PublisherHandler):
    auth_error = StoreError
    server_version = "kemo-market-admin"
    market: Market

    def dispatch(self, method):
        parsed = urlsplit(self.path)
        path = parsed.path
        pages = {"/admin", "/admin/", "/admin/overview", "/admin/submissions", "/admin/packages",
                 "/admin/diagnostics", "/admin/settings"}
        detail = path.removeprefix("/admin/submissions/")
        if path in pages or (path.startswith("/admin/submissions/") and SUB_ID.fullmatch(detail)):
            self._method(method, "GET")
            token, header = self._ensure_csrf()
            self._template("publisher.html", csrf=token, headers=[("Set-Cookie", header)] if header else None)
            return
        if path.startswith("/admin/assets/"):
            self._method(method, "GET")
            self._asset(path.removeprefix("/admin/assets/"), allowed={"admin.css", "publisher.css", "market-ui.js", "publisher.js", "favicon.svg"})
            return
        if not path.startswith("/admin/api/"):
            raise StoreError("not_found", "页面不存在", 404)
        target = path.removeprefix("/admin/api/")
        if target == "login":
            self._method(method, "POST")
            self._login()
            return
        if target == "session":
            self._method(method, "GET")
            self._ok({"authenticated": self._session_valid(), "environment": "管理会话"})
            return

        self._require_session()
        if method != "GET":
            self._require_csrf()
        if target == "logout":
            self._method(method, "POST")
            self._ok({"authenticated": False}, headers=self._clear_session_header())
            return

        if method == "GET":
            reads = {"overview": self.market.overview, "submissions": self.market.submissions,
                     "packages": self.market.list_packages, "diagnostics": self.market.diagnostics}
            if target in reads:
                self._ok(reads[target]())
                return
            if target == "settings":
                state = self.market.snapshot()
                self._ok({"settings": read_settings(self.market.root), "revision": state["revision"]})
                return
            if target == "logs":
                self._ok({"logs": self.market.logs()})
                return
        parts = target.split("/")
        if len(parts) == 2 and parts[0] == "submissions":
            self._method(method, "GET")
            self._ok(self.market.submission(parts[1]))
            return
        if len(parts) == 3 and parts[0] == "packages":
            self._method(method, "GET")
            state = self.market.snapshot()
            self._ok({"package": self.market.package_view(state, parts[1], unquote(parts[2])),
                      "revision": state["revision"]})
            return

        if target == "uploads/preview":
            self._method(method, "POST")
            value = self.headers.get("X-Market-Revision", "")
            rev = _revision(int(value) if value.isascii() and value.isdecimal() and len(value) <= 20 else None)
            self._preview(self.market.preview, parsed.query, revision=rev)
            return
        is_decision = len(parts) == 3 and parts[0] == "submissions" and parts[2] == "decision"
        is_publication = len(parts) == 4 and parts[0] == "packages" and parts[3] in {"publish", "unpublish"}
        if target in {"uploads/commit", "build", "verify", "settings"} or is_decision or is_publication:
            self._method(method, "PUT" if target == "settings" else "POST")
            body = self._json_body()
            rev = _revision(body.pop("expected_revision", None))
            if target == "uploads/commit":
                self._ok(self.market.commit(body.get("token"), body.get("sha256"), revision=rev))
                return
            if target == "build":
                self._ok(self.market.build(revision=rev))
                return
            if target == "verify":
                state = self.market.snapshot()
                if rev != state["revision"]:
                    raise StoreError("revision_conflict", "状态已更新，请先刷新页面", 409)
                base = read_settings(self.market.root)["base_url"]
                self._ok(self.market.save_verify(revision=rev, result=verify_capability(base + "/" + INDEX_NAME)))
                return
            if target == "settings":
                self._ok(self.market.save_settings(body, revision=rev))
                return
            if is_decision:
                self._ok(self.market.decision(parts[1], decision=body.get("decision"),
                                              note=body.get("note"), revision=rev))
                return
            if is_publication:
                self._ok(self.market.change_publication(parts[1], unquote(parts[2]),
                                                       publish=parts[3] == "publish", revision=rev))
                return
        raise StoreError("not_found", "接口不存在", 404)

    def _login(self):
        self._require_csrf()
        peer = self.client_address[0]
        self.rate.check(peer, 5, 300)
        token = self._json_body(limit=4096).get("token")
        if not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.admin_token.encode()):
            self.market._log("login_failed")
            raise StoreError("invalid_token", "管理令牌不正确", 401)
        self.rate.clear(peer)
        self.market._log("login")
        self._ok({"authenticated": True}, headers=self._session_header())


class PublicSubmit(PublisherHandler):
    server_version = "kemo-market-submit"
    inbox: Inbox
    trust_proxy = False

    def _peer(self):
        if self.trust_proxy:
            try:
                return str(ipaddress.ip_address(self.headers["X-Real-IP"]))
            except ValueError:
                pass
        return self.client_address[0]

    def dispatch(self, method):
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/submit/":
            self._method(method, "GET")
            self._template("submit.html")
        elif path.startswith("/submit/assets/"):
            self._method(method, "GET")
            self._asset(path.removeprefix("/submit/assets/"), allowed={"admin.css", "publisher.css", "market-ui.js", "submit.js", "favicon.svg"})
        elif path == "/submit/api/config":
            self._method(method, "GET")
            config = read_settings(self.inbox.root)
            self._ok({"max_zip_bytes": ZIP_MAX, "expires_in": TTL, "preview_per_hour": config["preview_per_hour"],
                      "commit_per_hour": config["commit_per_hour"]})
        elif path == "/submit/api/preview":
            self._method(method, "POST")
            self.rate.check(("preview", self._peer()), read_settings(self.inbox.root)["preview_per_hour"], 3600)
            self._preview(self.inbox.preview, parsed.query, channel="submit")
        elif path == "/submit/api/commit":
            self._method(method, "POST")
            self.rate.check(("commit", self._peer()), read_settings(self.inbox.root)["commit_per_hour"], 3600)
            body = self._json_body()
            self._ok(self.inbox.commit(body.get("token"), body.get("sha256"), name=body.get("name"),
                                       contact=body.get("contact"), note=body.get("note")))
        elif path.startswith("/submit/api/status/"):
            self._method(method, "GET")
            self._ok(self.inbox.receipt(path.removeprefix("/submit/api/status/")))
        else:
            raise StoreError("not_found", "页面不存在", 404)


def credentials(path=None):
    if path is None:
        value = {"token": os.environ.get(TOKEN_ENV), "session_secret": os.environ.get(SESSION_SECRET_ENV)}
    else:
        try:
            value = yaml.safe_load(read_bounded(Path(path), 16 * 1024).decode("utf-8-sig"))
        except (ValueError, OSError, yaml.YAMLError):
            raise StoreError("invalid_credentials", "无法读取管理凭据 YAML；检查文件和权限") from None
    if (not isinstance(value, dict) or set(value) != {"token", "session_secret"}
            or not isinstance(value["token"], str) or not value["token"].strip()
            or not isinstance(value["session_secret"], str) or len(value["session_secret"].encode()) < 32
            or value["token"] == value["session_secret"]):
        raise StoreError("invalid_credentials", "启动需要管理令牌与至少 32 字节的独立会话密钥")
    return value["token"], value["session_secret"].encode()


def serve_publisher(root, *, bind="127.0.0.1", port=8100, credentials_path=None, quiet=False,
                    ready=None, server_factory=LimitedServer):
    if bind not in {"127.0.0.1", "0.0.0.0"}:
        raise StoreError("invalid_bind", "管理服务只允许监听 127.0.0.1 或 0.0.0.0")
    token, secret = credentials(credentials_path)
    market = Market(root)
    market.prepare()
    handler = type("BoundPublisherAdmin", (PublisherAdmin,), {
        "market": market, "admin_token": token, "session_secret": secret, "quiet": quiet,
        "rate": RateLimit(), "previews": BoundedSemaphore(2),
    })
    serve_http(handler, bind=bind, port=port, ready=ready, server_factory=server_factory)


def serve_submit(root, *, bind="127.0.0.1", port=8101, trust_proxy=False, quiet=False,
                 ready=None, server_factory=LimitedServer):
    if bind not in {"127.0.0.1", "0.0.0.0"}:
        raise StoreError("invalid_bind", "投稿服务只允许监听 127.0.0.1 或 0.0.0.0")
    read_settings(root)
    inbox = Inbox(root)
    inbox.check_submit_layout()
    handler = type("BoundPublicSubmit", (PublicSubmit,), {
        "inbox": inbox, "trust_proxy": trust_proxy, "quiet": quiet, "rate": RateLimit(),
        "previews": BoundedSemaphore(2),
    })
    serve_http(handler, bind=bind, port=port, ready=ready, server_factory=server_factory)
