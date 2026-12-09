"""Optional end-to-end validation against the read-only local Agent source snapshot."""

from __future__ import annotations

import importlib.util
import os
import sys
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from packaging.version import Version

source = os.environ.get("KEMO_AGENT_SOURCE")
if not source:
    pytest.skip("未设置 KEMO_AGENT_SOURCE；独立发布台测试不依赖 Agent", allow_module_level=True)

agent = Path(source).resolve()
sys.path.append(str(agent))
spec = importlib.util.spec_from_file_location("publisher_agent_fixture", agent / "tests/store/test_market.py")
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
host = fixtures.host
market_app = fixtures.market_app
ALICE = fixtures.ALICE
URL = "https://market.example.com/kemo-index.json"

from store.runtime import network
from store.runtime.catalog import read_index
from store.runtime.contracts import StoreError
from store.runtime.packages import read_payload
from store.runtime.state import State

from examples.build_sample import field_notes
from kemo_plugin_market.agent_contract import INDEX_NAME
from kemo_plugin_market.server import serve
from test_capability_contract import KINDS, METHOD_TEXT, make_kind, method_sample
from test_capability_market import Client, approve, market, pending, release, listener


def test_pinned_inputs_and_agent_golden(tmp_path):
    root = Path(__file__).resolve().parents[1]
    pinned = yaml.safe_load((root / "kemo_plugin_market/contract-snapshot.yaml").read_bytes())
    for name, expected in pinned["sources"].items():
        assert sha256((agent / name).read_bytes()).hexdigest() == expected, name
    golden = (root / "examples/kemo-index.sample.json").read_bytes()
    [entry] = read_index(golden, URL)
    (tmp_path / "users/alice").mkdir(parents=True)
    state = State(tmp_path)
    payload, scope = read_payload(state, field_notes(), user="alice", version=Version("2.1.0"), entry=entry)
    assert scope == "user" and payload.checksum == entry["sha256"]
    assert set(payload.normal["properties"]) == {"tone"}
    assert set(payload.secret["properties"]) == {"access_hint"}
    for kind in KINDS:
        payload, _ = read_payload(state, make_kind(kind), user="alice", version=Version("2.1.0"))
        assert payload.manifest.primary_kind == kind


def test_publisher_to_agent_install_update_uninstall_and_unpublish(market, host, monkeypatch):
    http, consumer, provider, _peers = host
    ok = fixtures.ok
    recorded = []

    with listener(serve, market.public, index_name=INDEX_NAME, capability=True) as port:
        published = Client(port)

        def fetch(url, limit, *, size_code, source_url):
            parts = urlsplit(url)
            assert parts.scheme == "https" and parts.netloc == "market.example.com"
            code, raw, _ = published.call(parts.path)
            recorded.append((parts.path, code))
            if code != 200 or len(raw) > limit:
                raise StoreError(size_code, f"fixture HTTP {code}", 502)
            return raw, url

        monkeypatch.setattr(network, "fetch", fetch)
        release(market)
        source = fixtures.add(http, url=URL)["id"]
        rows = ok(http.get(ALICE + "/catalog"))["packages"]
        assert [row["version"] for row in rows] == ["1.0.0"]
        view = ok(fixtures.preview(http, source, "field-notes"))
        assert "tone" in view["questions_schema"]["properties"]
        assert "access_hint" in view["secret_questions_schema"]["properties"]
        path = consumer.state.root / "users/alice/user_skills/user_create/field-notes/SKILL.md"

        def execute(preview_id, request_id, *, survey=False):
            data = {"preview_id": preview_id, "request_id": request_id}
            if survey:
                data.update(answers={"tone": "fixture style"}, secret_answers={"access_hint": fixtures.SENSITIVE})
            task = ok(http.post(ALICE + "/tasks", json=data))["store_task_id"]
            finished = fixtures.wait_task(http, task)
            assert finished["status"] == "succeeded", finished
            return finished

        first = execute(view["preview_id"], "install-release", survey=True)
        assert "1.0.0" in path.read_text(encoding="utf-8")
        ledger = f"/api/users/alice/workspace/agents/{first['agent_task_id']}?source=store&session_id=store-alice"
        whitebox = ok(http.get(ledger))["task"]
        assert whitebox["status"] == "completed" and any(e.get("tool_name") == "store_manage" for e in whitebox["events"])
        assert all(fixtures.SENSITIVE not in req.model_dump_json() for req in provider.requests)

        release(market, "1.1.0")
        ok(http.post(f"{ALICE}/sources/{source}/refresh"))
        [binding] = ok(http.get(ALICE + "/installations"))["installations"]
        assert binding["available_version"] == "1.1.0"
        url = f"{ALICE}/installations/{binding['id']}"
        execute(ok(http.post(url + "/preview-update"))["preview_id"], "update-release", survey=True)
        assert "1.1.0" in path.read_text(encoding="utf-8")
        execute(ok(http.post(url + "/preview-uninstall"))["preview_id"], "uninstall-release")
        assert not path.exists()
        config = consumer.state.directory / "users/alice/store_data/field-notes"
        assert yaml.safe_load((config / "settings.yaml").read_bytes()) == {"tone": "fixture style"}
        assert (config / "private/answers.yaml").is_file()

        stale = ok(fixtures.preview(http, source, "field-notes", version="1.1.0"))["preview_id"]
        for version in ("1.1.0", "1.0.0"):
            market.change_publication("field-notes", version, publish=False, revision=market.snapshot()["revision"])
        ok(http.post(f"{ALICE}/sources/{source}/refresh"))
        assert not ok(http.get(ALICE + "/catalog"))["packages"]
        reply = fixtures.preview(http, source, "field-notes", version="1.1.0")
        assert reply.status_code == 404 and reply.json()["error"]["code"] == "package_not_found"
        reply = http.post(ALICE + "/tasks", json={"preview_id": stale, "request_id": "stale-after-unpublish",
                          "answers": {"tone": "fixture"}})
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "permission_changed"
        assert ("/packages/field-notes-1.0.0.zip", 200) in recorded and ("/packages/field-notes-1.1.0.zip", 200) in recorded


def test_published_method_is_filterable_and_only_previews_text(market, host):
    http, consumer, provider, peers = host
    ok = fixtures.ok
    raw = method_sample()
    ident, revision = pending(market, raw=raw)
    assert market.submission(ident)["submission"]["validation"]["method_text"] == METHOD_TEXT
    market.change_publication("golden", "1.0.0", publish=True, revision=approve(market, ident, revision))
    market.build()
    index = (market.public / INDEX_NAME).read_bytes()
    [entry] = read_index(index, URL)
    assert entry["tags"] == ["其他", "记录"] and entry["method"]["document"] == "METHOD.md"
    assert METHOD_TEXT.encode() not in index and b"method_text" not in index
    peers.documents.update({URL: index, entry["package_url"]: raw})
    source = fixtures.add(http, url=URL)["id"]
    params = [("tags", "其他"), ("tags", "记录"), ("kinds", "skill")]
    assert [row["id"] for row in ok(http.get(ALICE + "/catalog", params=params))["packages"]] == ["golden"]
    assert not ok(http.get(ALICE + "/catalog", params=[*params, ("tags", "不匹配")]))["packages"]
    assert not ok(http.get(ALICE + "/catalog", params={"tags": "其他", "kinds": "tool"}))["packages"]
    path = f"{ALICE}/packages/{source}/golden/method"
    method = ok(http.get(path, params={"version": "1.0.0"}))
    assert method["text"] == METHOD_TEXT and method["sha256"] == entry["sha256"]
    assert fixtures.preview(http, source, "golden").json()["error"]["code"] == "method_read_only"
    reply = http.post(ALICE + "/packages/local/preview", files={"file": ("method.zip", raw)})
    assert reply.json()["error"]["code"] == "method_read_only"
    assert not ok(http.get(ALICE + "/tasks"))["tasks"]
    assert not ok(http.get(ALICE + "/installations"))["installations"]
    assert not provider.requests
    assert not (consumer.state.root / "users/alice/user_skills").exists()
