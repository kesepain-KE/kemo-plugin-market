"""Durability, concurrency and the three live HTTP surfaces."""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.cookies import SimpleCookie
from pathlib import Path

import pytest

from examples.build_sample import field_notes
from kemo_plugin_market.agent_contract import INDEX_NAME
from kemo_plugin_market.agent_contract.wire import StoreError
from kemo_plugin_market.capability import Market
from kemo_plugin_market.fs import FileLock, LockTimeout
from kemo_plugin_market.http_support import LimitedServer
from kemo_plugin_market.intake import write_settings
from kemo_plugin_market.public_verify import verify_capability
from kemo_plugin_market.publisher_http import serve_publisher, serve_submit
from kemo_plugin_market.server import serve

TOKEN = "isolated-admin-not-for-production"
SENSITIVE = "isolated-contact@example.test"


@pytest.fixture
def market(tmp_path):
    write_settings(tmp_path, {"base_url": "https://market.example.com"})
    service = Market(tmp_path)
    service.prepare()
    service.build()
    return service


def pending(market, version="1.0.0", *, raw=None):
    rev = market.snapshot()["revision"]
    staged = market.preview("original.zip", raw if raw is not None else field_notes(version), revision=rev)
    result = market.commit(staged["token"], staged["sha256"], revision=rev)
    return result["submission"]["id"], result["revision"]


def approve(market, ident, rev):
    return market.decision(ident, decision="approve", note="静态合同与权限已经核对", revision=rev)["revision"]


def release(market, version="1.0.0"):
    ident, rev = pending(market, version)
    return market.change_publication("field-notes", version, publish=True, revision=approve(market, ident, rev))


@contextmanager
def listener(fn, root, **kwargs):
    servers, failed = [], []
    ready = threading.Event()

    def factory(address, handler):
        server = LimitedServer(address, handler)
        servers.append(server)
        return server

    def loop():
        try:
            fn(root, port=0, quiet=True, ready=ready, server_factory=factory, **kwargs)
        except BaseException as exc:
            failed.append(exc)
            ready.set()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    assert ready.wait(8)
    if failed:
        raise failed[0]
    [server] = servers
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        thread.join(8)
        assert not thread.is_alive() and not failed


class Client:
    def __init__(self, port):
        self.port = port
        self.cookies = SimpleCookie()

    def call(self, path, method="GET", value=None, *, csrf=False, headers=None):
        options = dict(headers or {})
        if self.cookies:
            options["Cookie"] = "; ".join(f"{key}={item.value}" for key, item in self.cookies.items())
        if csrf:
            options["X-CSRF-Token"] = self.cookies["kemo_admin_csrf"].value
        if isinstance(value, dict):
            options["Content-Type"] = "application/json"
            value = json.dumps(value).encode()
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)) as conn:
            conn.request(method, path, body=value, headers=options)
            reply = conn.getresponse()
            raw = reply.read()
            for key, value in reply.getheaders():
                if key.lower() == "set-cookie":
                    self.cookies.load(value)
            return reply.status, raw, reply.headers

    def ok(self, path, method="GET", value=None, **kwargs):
        status, raw, _ = self.call(path, method, value, **kwargs)
        assert status == 200, (status, raw)
        return json.loads(raw)["data"]


def test_preview_replay_expiry_and_digest_binding(market, monkeypatch):
    service = market.inbox
    staged = service.preview("sample.zip", field_notes(), channel="submit")
    args = {"name": "fixture", "contact": SENSITIVE, "note": "test"}
    with pytest.raises(StoreError, match="确认摘要"):
        service.commit(staged["token"], "0" * 64, **args)
    directory = service.staging / "submit" / staged["token"]
    (directory / "package.zip").write_bytes(field_notes("1.1.0"))
    with pytest.raises(StoreError, match="暂存包体"):
        service.commit(staged["token"], staged["sha256"], **args)
    (directory / "package.zip").write_bytes(field_notes())
    before = time.time()
    with monkeypatch.context() as patch:
        patch.setattr("kemo_plugin_market.intake.time.time", lambda: before + 601)
        with pytest.raises(StoreError, match="失效"):
            service.commit(staged["token"], staged["sha256"], **args)
    result = service.commit(staged["token"], staged["sha256"], **args)
    assert service.receipt(result["receipt_id"])["status"] == "pending"
    with pytest.raises(StoreError, match="失效"):
        service.commit(staged["token"], staged["sha256"], **args)


def test_concurrent_review_and_immutable_equivalent_version(market):
    ident, rev = pending(market)
    # Workers use separate Market objects and OS lock handles.
    def decide():
        try:
            return approve(Market(market.root), ident, rev)
        except StoreError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = [f.result() for f in (pool.submit(decide), pool.submit(decide))]
    assert {one, two} == {rev + 1, "revision_conflict"}
    original = market.packages / "field-notes" / "1.0.0.zip"
    assert original.read_bytes() == field_notes()
    with pytest.raises(StoreError, match="不可覆盖"):
        market.preview("same.zip", field_notes("1.0"), revision=rev + 1)
    assert original.read_bytes() == field_notes()


def test_lock_is_cross_process_and_released_after_exit(market):
    path = market.private / "market.lock"
    startup = ("import sys; from pathlib import Path; from kemo_plugin_market.fs import FileLock;"
               "lock=FileLock(Path(sys.argv[1])); lock.__enter__(); print('locked',flush=True); sys.stdin.readline()")
    with subprocess.Popen([sys.executable, "-c", startup, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, cwd=Path(__file__).resolve().parents[1]) as child:
        try:
            assert child.stdout.readline().strip() == "locked"
            with pytest.raises(LockTimeout), FileLock(path, timeout=.15):
                pytest.fail("lock was acquired while another process held it")
        finally:
            child.terminate()
            child.wait(timeout=5)
    with FileLock(path, timeout=.5):
        assert path.is_file()


def test_failed_unpublish_retains_live_index_receipt_and_rebuild_repairs(market):
    preview = market.inbox.preview("first.zip", field_notes(), channel="submit")
    receipt = market.inbox.commit(preview["token"], preview["sha256"], name="fixture", contact=SENSITIVE, note="test")
    ident = receipt["receipt_id"]
    rev = approve(market, ident, market.snapshot()["revision"])
    market.change_publication("field-notes", "1.0.0", publish=True, revision=rev)
    result = release(market, "1.1.0")
    original = market.index.read_bytes()
    path = market.packages / "field-notes" / "1.1.0.zip"
    path.write_bytes(b"unexpected")
    with pytest.raises(StoreError, match="摘要"):
        market.change_publication("field-notes", "1.0.0", publish=False, revision=result["revision"])
    assert market.index.read_bytes() == original
    restarted = Market(market.root)
    restarted.prepare()
    assert restarted.inbox.receipt(ident)["status"] == "published"
    assert restarted.overview()["index"]["status"] == "stale"
    path.write_bytes(field_notes("1.1.0"))
    assert restarted.build()["index"]["entries"] == 1
    assert restarted.inbox.receipt(ident)["status"] == "unpublished"


@pytest.mark.parametrize("bind", ["127.0.0.1", "0.0.0.0"])
def test_admin_and_submit_accept_explicit_bind(market, tmp_path, bind):
    credentials = tmp_path / "admin.yaml"
    credentials.write_text(f"token: {TOKEN}\nsession_secret: {'s' * 40}\n", encoding="utf-8")
    with (listener(serve_publisher, market.root, bind=bind, credentials_path=credentials) as admin_port,
          listener(serve_submit, market.root, bind=bind) as submit_port):
        assert Client(admin_port).call("/admin/")[0] == 200
        assert Client(admin_port).call("/admin/api/overview")[0] == 401
        assert Client(submit_port).call("/submit/")[0] == 200


@pytest.mark.parametrize("fn", [serve_publisher, serve_submit])
def test_publisher_services_reject_other_binds(market, fn):
    with pytest.raises(StoreError, match="只允许监听 127.0.0.1 或 0.0.0.0"):
        fn(market.root, bind="192.168.1.10")


def test_three_http_services_auth_privacy_routes_and_verified_release(market, tmp_path):
    credentials = tmp_path / "admin.yaml"
    credentials.write_text(f"token: {TOKEN}\nsession_secret: {'s' * 40}\n", encoding="utf-8")
    with (listener(serve_publisher, market.root, credentials_path=credentials) as admin_port,
          listener(serve_submit, market.root) as submit_port,
          listener(serve, market.public, index_name=INDEX_NAME, capability=True) as public_port):
        admin, submit, public = (Client(port) for port in (admin_port, submit_port, public_port))
        assert admin.call("/admin/api/overview")[0] == 401
        assert admin.call("/admin/")[0] == 200
        assert admin.call("/admin/api/login", "POST", {"token": TOKEN})[0] == 403
        code, _, response = admin.call("/admin/api/login", "POST", {"token": TOKEN}, csrf=True)
        assert code == 200 and "HttpOnly" in response["Set-Cookie"] and "SameSite=Strict" in response["Set-Cookie"]
        assert admin.call("/admin/api/build", "POST", {})[0] == 403
        assert submit.call("/admin/api/overview")[0] == 404
        assert submit.call("/submit/")[0] == 200
        code, invalid, _ = submit.call("/submit/api/preview?filename=notes.zip", "POST", b"broken zip")
        assert code == 400 and json.loads(invalid)["errors"] and json.loads(invalid)["warnings"] == []
        staged = submit.ok("/submit/api/preview?filename=notes.zip", "POST", field_notes())
        result = submit.ok("/submit/api/commit", "POST", {"token": staged["token"], "sha256": staged["sha256"],
                           "name": "测试投稿", "contact": SENSITIVE, "note": "验证"})
        ident = result["receipt_id"]
        assert set(submit.ok("/submit/api/status/" + ident)) == {"status", "message"}
        assert submit.call("/submit/api/status/sub-" + "0" * 32)[0] == 404
        detail = admin.ok("/admin/api/submissions/" + ident)
        assert detail["submission"]["submitter"]["contact"] == SENSITIVE
        assert SENSITIVE not in json.dumps(admin.ok("/admin/api/submissions"))
        assert SENSITIVE not in market.log_file.read_text("utf-8")
        path = "/admin/api/submissions/" + ident + "/decision"
        decision = {"decision": "approve", "note": "审核通过", "expected_revision": detail["revision"] - 1}
        assert admin.call(path, "POST", decision, csrf=True)[0] == 409
        decision["expected_revision"] = detail["revision"]
        approved = admin.ok(path, "POST", decision, csrf=True)
        package_url = "/packages/field-notes-1.0.0.zip"
        assert public.call(package_url)[0] == 404
        publish = "/admin/api/packages/field-notes/1.0.0/"
        result = admin.ok(publish + "publish", "POST", {"expected_revision": approved["revision"]}, csrf=True)
        assert public.call(package_url)[1] == field_notes()
        assert public.call(package_url, "HEAD")[2]["Content-Length"] == str(len(field_notes()))
        result_verify = verify_capability(f"http://127.0.0.1:{public_port}", local=True)
        assert result_verify["ok"] and result_verify["entries"] == 1
        assert SENSITIVE.encode() not in public.call("/" + INDEX_NAME)[1]
        for route in ("/", "/packages", "/packages/", "/private/state.json", "/admin/", "/submit/", "/packages/other.zip"):
            code, _, headers = public.call(route)
            assert code == 404 and headers["Content-Type"].startswith("application/json") and not headers.get("Location")
        assert public.call("/" + INDEX_NAME, "PROPFIND")[0] == 405
        assert public.call("/" + INDEX_NAME, "POST", b"x")[0] == 405
        admin.ok(publish + "unpublish", "POST", {"expected_revision": result["revision"]}, csrf=True)
        assert public.call(package_url)[0] == 404
        assert submit.ok("/submit/api/status/" + ident)["status"] == "unpublished"
    state = Market(market.root).snapshot()
    assert state["packages"]["field-notes"]["1.0.0"]["status"] == "unpublished"


def test_public_refuses_internal_symlink_even_if_index_mentions_name(market):
    release(market)
    public_path = market.public / "packages/field-notes-1.0.0.zip"
    before = public_path.with_name("backup.zip")
    public_path.rename(before)
    try:
        public_path.symlink_to(before)
    except (OSError, NotImplementedError):
        pytest.skip("当前用户不能创建符号链接")
    with listener(serve, market.public, index_name=INDEX_NAME, capability=True) as port:
        assert Client(port).call("/packages/field-notes-1.0.0.zip")[0] == 404



def test_index_switch_failure_never_serves_unreferenced_copy(market, monkeypatch):
    release(market)
    before = market.index.read_bytes()
    ident, rev = pending(market, "1.1.0")
    rev = approve(market, ident, rev)
    import os

    replace = os.replace

    def stop_at_index(src, dest):
        if dest == market.index:
            raise OSError("simulated index swap failure")
        return replace(src, dest)

    monkeypatch.setattr("kemo_plugin_market.capability.os.replace", stop_at_index)
    with pytest.raises(StoreError, match="写入公网目录失败"):
        market.change_publication("field-notes", "1.1.0", publish=True, revision=rev)
    assert market.index.read_bytes() == before
    assert (market.public / "packages/field-notes-1.1.0.zip").is_file()
    with listener(serve, market.public, index_name=INDEX_NAME, capability=True) as port:
        public = Client(port)
        assert public.call("/packages/field-notes-1.1.0.zip")[0] == 404
        assert public.call("/packages/field-notes-1.0.0.zip")[0] == 200


def test_submit_limit_and_admin_requires_both_credentials(market, monkeypatch):
    monkeypatch.setenv("KEMO_MARKET_ADMIN_TOKEN", TOKEN)
    monkeypatch.delenv("KEMO_MARKET_ADMIN_SESSION_SECRET", raising=False)
    with pytest.raises(StoreError, match="会话密钥"):
        serve_publisher(market.root, port=0)
    write_settings(market.root, {"base_url": "https://market.example.com", "preview_per_hour": 1})
    with listener(serve_submit, market.root) as port:
        submit = Client(port)
        submit.ok("/submit/api/preview?filename=notes.zip", "POST", field_notes())
        assert submit.call("/submit/api/preview?filename=notes.zip", "POST", field_notes())[0] == 429
