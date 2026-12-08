"""Golden contract and static package validation, without importing package code."""

from __future__ import annotations

import io
import stat
import zipfile
from pathlib import Path

import pytest
import yaml

from examples.build_sample import archive, document, field_notes
from kemo_plugin_market.agent_contract import EXPANDED_MAX, INDEX_MAX, ZIP_MAX, inspect_package, read_index
from kemo_plugin_market.agent_contract.archives import zip_files
from kemo_plugin_market.agent_contract.wire import StoreError, dumps

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://market.example.com"
AT = "2026-12-08T00:00:00+00:00"


def replace_member(raw, name, value):
    with zipfile.ZipFile(io.BytesIO(raw)) as source:
        files = {row.filename: source.read(row) for row in source.infolist()}
    files[name] = value
    return archive(files)


def make_kind(kind, *, python="", files=None):
    name = "golden"
    anchors = {
        "knowledge": ({"chapter.md": "# Golden fixture"}, "shared", "knowledge/share/store"),
        "agent": ({"agent.json": document({"name": name, "version": "1.0", "description": "示例", "trigger": "trigger.md"}),
                   "agent-config.json": document({"schema_version": 1}), "AGENT.md": "# 示例", "trigger.md": "# 注册信息\n示例"},
                  "user", "users/{user}/agents"),
        "tool": ({"SKILL.md": "# " + name, "entry.py": python,
                  "plugin.yaml": yaml.safe_dump({"name": name, "description": "示例", "version": "1.0",
                      "input_schema": {"type": "object"}, "origin": "user", "enabled": True, "entrypoint": "entry.py:run"})},
                 "shared", "plugins"),
        "skill": ({"SKILL.md": "# 示例"}, "user", "users/{user}/user_skills/user_create"),
        "sense": ({"module.yaml": yaml.safe_dump({"kind": "sense", "name": name, "explain": "示例",
                      "update_script": "update.py", "health": "正常", "input_open": False, "control_open": False},
                     allow_unicode=True), "update.py": python}, "global", "sense"),
        "expand": ({"module.yaml": yaml.safe_dump({"kind": "expand", "name": name, "explain": "示例",
                      "update_script": "update.py", "health": "正常", "input_open": True, "input_file": "INPUT.md",
                      "control_open": False}, allow_unicode=True), "update.py": python, "INPUT.md": "# 示例"}, "user", "users/{user}/expand"),
        "message_route": ({"message.json": document({"schema_version": 1, "machine_id": name, "platform": name,
                              "display_name": "示例", "bound_user": "{user}",
                              "modules": {"input": "input.py", "output": "output.py", "detect": "detect.py"},
                              "capabilities": ["receive_text", "send_text"], "message_buffer": "buffer.md", "files_dir": "files"}),
                            "input.py": python + "\ndef start(): pass\ndef stop(): pass\n",
                            "output.py": python + "\ndef send(): pass\n",
                            "detect.py": python + "\ndef check(): pass\n"}, "user", "message/out"),
    }
    actual = "skill" if kind == "super_workflow" else kind
    members, scope, root = anchors[actual]
    manifest = {
        "id": name, "version": "1.0.0", "name": "示例能力", "schema_version": 1, "compatibility": ">=2.1,<3",
        "primary_kind": kind, "kinds": [actual], "supported_scopes": [scope],
        "components": [{"kind": actual, "name": name, "scope": scope, "source": "components/main.zip",
                        "target": f"{root}/{name}"}],
    }
    return archive({"kemo-package.json": document(manifest), "components/main.zip": archive({**members, **(files or {})})})


KINDS = ("knowledge", "agent", "tool", "skill", "sense", "expand", "message_route", "super_workflow")


@pytest.mark.parametrize("kind", KINDS)
def test_static_domain_loaders_never_execute_entry_code(kind):
    package = inspect_package(make_kind(kind, python="raise RuntimeError('This fixture must never be imported')\n"))
    assert package.manifest.primary_kind == kind
    assert package.review()["warnings"]


def test_golden_sample_wire_and_normal_secret_separation():
    pkg = inspect_package(field_notes())
    golden = (ROOT / "examples/kemo-index.sample.json").read_bytes()
    assert (dumps({"schema_version": 1, "packages": [pkg.entry(BASE, AT)]}) + "\n").encode() == golden
    [entry] = read_index(golden)
    view = inspect_package(field_notes(), entry=entry).review()
    assert set(view["questions"]["properties"]) == {"tone"}
    assert [row["id"] for row in view["secrets"]] == ["access_hint"]
    with pytest.raises(StoreError, match="SHA-256"):
        inspect_package(field_notes("1.1.0"), entry=entry)
    with pytest.raises(StoreError, match="不一致"):
        inspect_package(field_notes(), entry={**entry, "permissions": ["example"]})
    with pytest.raises(StoreError, match="重复"):
        read_index(dumps({"schema_version": 1, "packages": [entry, {**entry, "version": "1.0"}]}).encode())
    with pytest.raises(StoreError, match="2 MiB"):
        read_index(b" " * (INDEX_MAX + 1))


@pytest.mark.parametrize("raw", [
    b"not a zip",
    archive({"../notes.md": "bad"}),
    archive({"x/.hidden": "bad"}),
    archive({"Doc/one": "a", "doc/two": "b"}),
    archive({"folder": "file", "folder/entry": "bad"}),
    archive({"CON.txt": "not portable"}),
])
def test_malformed_and_nonportable_zip_rejected(raw):
    with pytest.raises(StoreError):
        inspect_package(raw)


def test_zip_link_and_compression_limits():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as output:
        link = zipfile.ZipInfo("component")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        output.writestr(link, "not-a-real-target")
    with pytest.raises(StoreError, match="特殊"):
        zip_files(buffer.getvalue())
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as output:
        output.writestr("notes.txt", b"0" * (512 * 1024))
    with pytest.raises(StoreError, match="压缩比"):
        zip_files(buffer.getvalue())
    with pytest.raises(StoreError, match="16 MiB"):
        inspect_package(b"0" * (ZIP_MAX + 1))
    with pytest.raises(StoreError, match="64 MiB"):
        zip_files(archive({"first": "abc", "other": "def"}), max_bytes=5)
    assert EXPANDED_MAX == 64 * 1024 * 1024


@pytest.mark.parametrize("change", [
    {"install_hooks": [{"entry": "x.py"}]},
    {"supported_scopes": ["global"]},
    {"components": [{"kind": "skill", "name": "field-notes", "scope": "user", "source": "components/notes.zip",
                     "target": "users/{user}/knowledge/wherever"}]},
    {"secrets": [{"id": "access_hint", "target": "config/shared.yaml", "key": "access_hint"}]},
])
def test_reject_unsupported_scope_targets_and_hooks(change):
    with pytest.raises(StoreError):
        inspect_package(field_notes(change=change))


def test_reject_secret_defaults_and_invalid_domain_manifest():
    schema = {"type": "object", "properties": {"access_hint": {
        "type": "string", "x-ui": "secret", "write_only": True, "default": "fixture-value",
    }}}
    with pytest.raises(StoreError, match="默认值"):
        inspect_package(replace_member(field_notes(), "secret-questions.json", document(schema)))
    with pytest.raises(StoreError, match="components.0"):
        inspect_package(make_kind("skill", files={"SKILL.md": "not a skill heading"}))
    with pytest.raises(StoreError, match="入口函数"):
        inspect_package(make_kind("message_route", files={"detect.py": "def other(): pass\n"}))
    with pytest.raises(StoreError, match="凭据文件"):
        inspect_package(replace_member(field_notes(), "credentials.yaml", "test: not a secret"))
