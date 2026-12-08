"""管理端业务层：上传、发布状态、下架/删除与配置。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
import yaml

from kemo_plugin_market import publication
from kemo_plugin_market.admin_service import AdminError, AdminService, Conflict
from kemo_plugin_market.config import load as load_config

from conftest import MINIMAL_MANIFEST, make_package_bytes, write_package


def manifest(**overrides):
    data = dict(MINIMAL_MANIFEST)
    data.update(overrides)
    return data


def test_first_run_migrates_packages_as_pending(market_root: Path):
    write_package(market_root / "packages")
    service = AdminService(market_root)

    packages = service.list_packages()
    assert len(packages) == 1
    assert packages[0]["status"] == "pending"
    assert packages[0]["state_status"] == "listed"
    assert packages[0]["in_index"] is False
    assert service.overview()["counts"]["pending"] == 1


def test_preview_commit_build_and_publish(market_root: Path):
    write_package(market_root / "packages")
    service = AdminService(market_root)

    new_zip = make_package_bytes(manifest(version="1.0.1"))
    preview = service.preview_upload("demo_plugin-1.0.1.zip", new_zip)
    assert not (market_root / "packages" / preview["filename"]).exists()

    committed = service.commit_upload(preview["token"], expected_revision=preview["revision"])
    assert (market_root / "packages" / committed["filename"]).is_file()
    assert committed["needs_build"] is True

    statuses = {item["filename"]: item["status"] for item in service.list_packages()}
    assert statuses["demo_plugin-1.0.0.zip"] == "pending"
    assert statuses["demo_plugin-1.0.1.zip"] == "pending"

    built = service.build_index(expected_revision=committed["revision"])
    assert built["entries"] == 2
    published = {item["filename"]: item["status"] for item in service.list_packages()}
    assert set(published.values()) == {"published"}


def test_unlist_keeps_zip_until_build_and_then_delete(market_root: Path):
    package = write_package(market_root / "packages")
    service = AdminService(market_root)
    built = service.build_index()

    unlisted = service.unlist(package.name)
    assert (market_root / "packages" / package.name).is_file()
    assert unlisted["needs_build"] is True
    assert unlisted["index_contains"] is True

    with pytest.raises(Conflict) as caught:
        service.delete(package.name)
    assert caught.value.code == "build_required"
    assert (market_root / "packages" / package.name).is_file()

    rebuilt = service.build_index(expected_revision=unlisted["revision"])
    deleted = service.delete(package.name, expected_revision=rebuilt["revision"])
    assert not (market_root / "packages" / package.name).exists()
    assert service.list_packages() == []
    assert deleted["revision"] == rebuilt["revision"] + 1
    assert built["revision"] < unlisted["revision"]


def test_delete_requires_unlist_first(market_root: Path):
    package = write_package(market_root / "packages")
    service = AdminService(market_root)
    service.build_index()

    with pytest.raises(Conflict) as caught:
        service.delete(package.name)
    assert caught.value.code == "unlist_required"


def test_revision_conflict_does_not_change_state(market_root: Path):
    package = write_package(market_root / "packages")
    service = AdminService(market_root)
    state = service._state()

    with pytest.raises(Conflict) as caught:
        service.unlist(package.name, expected_revision=state.revision - 1)
    assert caught.value.code == "revision_conflict"
    assert service._state().revision == state.revision
    assert service._state().packages[package.name].status == "listed"


def test_duplicate_filename_and_version_are_rejected(market_root: Path):
    write_package(market_root / "packages")
    service = AdminService(market_root)

    with pytest.raises(Conflict) as caught:
        service.preview_upload("demo_plugin-1.0.0.zip", make_package_bytes())
    assert caught.value.code == "duplicate_filename"

    same_version = make_package_bytes(manifest(summary="另一个包"))
    with pytest.raises(Conflict) as caught:
        service.preview_upload("other-name.zip", same_version)
    assert caught.value.code == "duplicate_version"


def test_traversal_nested_and_bad_zip_are_rejected(market_root: Path):
    service = AdminService(market_root)

    traversal = io.BytesIO()
    with zipfile.ZipFile(traversal, "w") as archive:
        archive.writestr("../evil", "x")
        archive.writestr("plugin.yaml", yaml.safe_dump(MINIMAL_MANIFEST))
    with pytest.raises(AdminError) as caught:
        service.preview_upload("evil.zip", traversal.getvalue())
    assert caught.value.code == "invalid_zip"

    with pytest.raises(AdminError) as caught:
        service.preview_upload(
            "nested.zip",
            make_package_bytes(nest_under="nested"),
        )
    assert caught.value.code == "invalid_zip"

    with pytest.raises(AdminError) as caught:
        service.preview_upload("bad.zip", b"not a zip")
    assert caught.value.code == "invalid_zip"


def test_build_failure_does_not_replace_existing_index(market_root: Path):
    write_package(market_root / "packages")
    write_package(
        market_root / "packages",
        filename="demo_plugin-copy.zip",
    )
    service = AdminService(market_root)
    old_index = {"schema_version": 1, "plugins": []}
    (market_root / "index.json").write_text(
        json.dumps(old_index),
        encoding="utf-8",
    )

    with pytest.raises(AdminError) as caught:
        service.build_index()
    assert caught.value.code == "build_failed"
    assert json.loads((market_root / "index.json").read_text(encoding="utf-8")) == old_index


def test_overrides_are_saved_and_invalid_ones_roll_back(market_root: Path):
    write_package(market_root / "packages")
    service = AdminService(market_root)
    state = service._state()

    result = service.save_settings(
        {
            "base_url": "https://market.example.com",
            "packages_dir": "packages",
            "overrides": {
                "demo_plugin": {
                    "category": "model_account",
                    "summary": "覆盖说明",
                    "capabilities": ["llm", "embedding"],
                }
            },
            "revision": state.revision,
        }
    )
    assert result["base_url"] == "https://market.example.com"
    assert load_config(market_root).overrides["demo_plugin"].summary == "覆盖说明"

    before = (market_root / "market.yaml").read_text(encoding="utf-8")
    with pytest.raises(AdminError) as caught:
        service.save_settings(
            {
                "base_url": "https://market.example.com",
                "packages_dir": "packages",
                "overrides": {"demo_plugin": {"unknown": "字段"}},
                "revision": result["revision"],
            }
        )
    assert caught.value.code == "invalid_settings"
    assert (market_root / "market.yaml").read_text(encoding="utf-8") == before

def test_error_package_cannot_be_deleted_without_unlist(market_root: Path):
    (market_root / "packages" / "broken.zip").write_bytes(b"not a zip")
    service = AdminService(market_root)
    assert service.list_packages()[0]["status"] == "error"

    with pytest.raises(Conflict) as caught:
        service.delete("broken.zip")
    assert caught.value.code == "delete_not_allowed"
    assert (market_root / "packages" / "broken.zip").exists()

def test_commit_revision_conflict_keeps_preview_token(market_root: Path):
    write_package(market_root / "packages")
    service = AdminService(market_root)
    preview = service.preview_upload(
        "demo_plugin-1.0.1.zip",
        make_package_bytes(manifest(version="1.0.1")),
    )

    with pytest.raises(Conflict) as caught:
        service.commit_upload(preview["token"], expected_revision=preview["revision"] - 1)
    assert caught.value.code == "revision_conflict"

    committed = service.commit_upload(preview["token"], expected_revision=preview["revision"])
    assert committed["filename"] == "demo_plugin-1.0.1.zip"
