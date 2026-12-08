"""管理端 HTTP 层：登录、CSRF、会话、上传发布闭环。"""

from __future__ import annotations

import json
import re
import threading
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from http.server import ThreadingHTTPServer

import pytest

from kemo_plugin_market.admin import serve_admin

from conftest import MINIMAL_MANIFEST, make_package_bytes, write_package


def manifest(**overrides):
    data = dict(MINIMAL_MANIFEST)
    data.update(overrides)
    return data


class Client:
    def __init__(self, base_url: str):
        self.base_url = base_url
        self.jar = CookieJar()
        self.opener = build_opener(HTTPCookieProcessor(self.jar))
        self.csrf = ""

    def request(self, path: str, *, method: str = "GET", data: bytes | None = None, headers=None):
        req = Request(self.base_url + path, data=data, method=method, headers=headers or {})
        try:
            with self.opener.open(req, timeout=10) as response:
                return response.status, response.read(), response.headers
        except HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def json(self, path: str, *, method: str = "GET", payload=None, csrf: bool = True, revision=None):
        body = None
        headers = {}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if csrf and self.csrf:
            headers["X-CSRF-Token"] = self.csrf
        if revision is not None:
            headers["X-Market-Revision"] = str(revision)
        status, raw, _ = self.request(path, method=method, data=body, headers=headers)
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        return status, parsed

    def page(self):
        status, raw, _ = self.request("/admin/")
        text = raw.decode("utf-8")
        match = re.search(r'<meta name="csrf-token" content="([^"]+)"', text)
        if match:
            self.csrf = match.group(1)
        return status, text

    def login(self, token: str):
        return self.json("/admin/api/login", method="POST", payload={"token": token})


@pytest.fixture
def admin_client(market_root: Path):
    holder = {}
    ready = threading.Event()

    class Server(ThreadingHTTPServer):
        daemon_threads = True

    def factory(address, handler):
        server = Server(address, handler)
        holder["server"] = server
        return server

    thread = threading.Thread(
        target=serve_admin,
        kwargs={
            "root": market_root,
            "port": 0,
            "token": "test-admin-token",
            "session_secret": "test-session-secret",
            "quiet": True,
            "ready": ready,
            "server_factory": factory,
        },
        daemon=True,
    )
    thread.start()
    assert ready.wait(5), "管理服务未启动"
    server = holder["server"]
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield Client(base)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_page_sets_csrf_and_static_assets(admin_client: Client):
    status, page = admin_client.page()
    assert status == 200
    assert "Kemo Plugin Market" in page
    assert admin_client.csrf

    status, body, headers = admin_client.request("/admin/assets/admin.css")
    assert status == 200
    assert b"--" in body
    assert "text/css" in headers["Content-Type"]

    status, body, headers = admin_client.request("/admin/assets/admin.js")
    assert status == 200
    assert b"function" in body
    assert "javascript" in headers["Content-Type"]


def test_api_requires_session(admin_client: Client):
    status, payload = admin_client.json("/admin/api/overview")
    assert status == 401
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unauthorized"


def test_login_requires_csrf(admin_client: Client):
    status, payload = admin_client.json(
        "/admin/api/login", method="POST", payload={"token": "test-admin-token"}, csrf=False
    )
    assert status == 403
    assert payload["error"]["code"] == "csrf_failed"


def test_login_session_and_csrf_protected_write(admin_client: Client):
    admin_client.page()
    status, payload = admin_client.login("test-admin-token")
    assert status == 200
    assert payload["ok"] is True

    status, payload = admin_client.json("/admin/api/session")
    assert status == 200
    assert payload["data"]["authenticated"] is True

    status, payload = admin_client.json("/admin/api/overview")
    assert status == 200
    assert payload["data"]["base_url"] == "https://plugins.example.com"
    assert payload["data"]["revision"] == 1

    status, payload = admin_client.json(
        "/admin/api/unlist", method="POST", payload={"revision": 1}
    )
    assert status == 404


def test_upload_flow(market_root: Path, admin_client: Client):
    write_package(market_root / "packages")
    admin_client.page()
    assert admin_client.login("test-admin-token")[0] == 200

    data = make_package_bytes(manifest(version="1.0.1"))
    status, body, _ = admin_client.request(
        "/admin/api/uploads/preview?filename=demo_plugin-1.0.1.zip",
        method="POST",
        data=data,
        headers={
            "Content-Type": "application/zip",
            "X-CSRF-Token": admin_client.csrf,
        },
    )
    preview = json.loads(body.decode("utf-8"))
    assert status == 200
    assert preview["data"]["version"] == "1.0.1"
    assert not (market_root / "packages" / "demo_plugin-1.0.1.zip").exists()

    status, result = admin_client.json(
        "/admin/api/uploads/commit",
        method="POST",
        payload={"token": preview["data"]["token"], "revision": preview["revision"]},
    )
    assert status == 200
    assert result["data"]["needs_build"] is True
    assert (market_root / "packages" / "demo_plugin-1.0.1.zip").is_file()

    status, built = admin_client.json(
        "/admin/api/build",
        method="POST",
        payload={"revision": result["revision"]},
    )
    assert status == 200
    assert built["data"]["entries"] == 2
    assert built["data"]["added"]

    status, packages = admin_client.json("/admin/api/packages")
    assert status == 200
    by_name = {item["filename"]: item["status"] for item in packages["data"]["packages"]}
    assert by_name["demo_plugin-1.0.0.zip"] == "published"
    assert by_name["demo_plugin-1.0.1.zip"] == "published"

    status, unlisted = admin_client.json(
        "/admin/api/packages/demo_plugin-1.0.1.zip/unlist",
        method="POST",
        payload={"revision": built["revision"]},
    )
    assert status == 200
    assert unlisted["data"]["needs_build"] is True

    status, failed = admin_client.json(
        "/admin/api/packages/demo_plugin-1.0.1.zip",
        method="DELETE",
        payload={"revision": unlisted["revision"]},
    )
    assert status == 409
    assert failed["error"]["code"] == "build_required"

    status, rebuilt = admin_client.json(
        "/admin/api/build",
        method="POST",
        payload={"revision": unlisted["revision"]},
    )
    assert status == 200
    assert rebuilt["data"]["entries"] == 1

    status, deleted = admin_client.json(
        "/admin/api/packages/demo_plugin-1.0.1.zip",
        method="DELETE",
        payload={"revision": rebuilt["revision"]},
    )
    assert status == 200
    assert not (market_root / "packages" / "demo_plugin-1.0.1.zip").exists()


def test_revision_conflict_over_http(market_root: Path, admin_client: Client):
    write_package(market_root / "packages")
    admin_client.page()
    admin_client.login("test-admin-token")

    status, payload = admin_client.json(
        "/admin/api/build", method="POST", payload={"revision": 999}
    )
    assert status == 409
    assert payload["error"]["code"] == "revision_conflict"
