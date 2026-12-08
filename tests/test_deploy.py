"""覆盖安装只切换已验证的完整代码树。"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "deploy/pack.py"
PACKAGE = "kemo_plugin_market"


@pytest.fixture
def pack():
    spec = importlib.util.spec_from_file_location("publisher_pack", PACK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_install_code_replaces_old_tree_and_preserves_venv(tmp_path):
    app = tmp_path / "app"
    command = [sys.executable, str(PACK), "--install-code", str(app)]
    subprocess.run(command, check=True)

    package = app / PACKAGE
    retired = {"obsolete.py": b"old = True\n", "admin_assets/obsolete.js": b"// retired\n"}
    for name, body in retired.items():
        (package / name).write_bytes(body)
    venv = app / ".venv" / "pyvenv.cfg"
    venv.parent.mkdir()
    venv.write_bytes(b"existing venv\n")
    subprocess.run(command, check=True)

    release = tmp_path / "release.zip"
    subprocess.run([sys.executable, str(PACK), "--output", str(release)], check=True)
    with zipfile.ZipFile(release) as archive:
        prefix = f"market_publisher/{PACKAGE}/"
        expected = {name.removeprefix(prefix): archive.read(name) for name in archive.namelist() if name.startswith(prefix)}
        active = {path.relative_to(package).as_posix(): path.read_bytes() for path in package.rglob("*") if path.is_file()}
        assert active == expected
        assert (app / "requirements.txt").read_bytes() == archive.read("market_publisher/requirements.txt")
    [backup] = app.glob(".code-backup-*")
    for name, body in retired.items():
        assert (backup / PACKAGE / name).read_bytes() == body
    assert venv.read_bytes() == b"existing venv\n"


def test_invalid_staging_does_not_move_active_code(pack, tmp_path, monkeypatch):
    source = tmp_path / "source"
    for name, body in pack.source_files(code_only=True).items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    (source / PACKAGE / "__main__.py").write_bytes(b"def broken syntax:\n")
    monkeypatch.setattr(pack, "ROOT", source)
    app = tmp_path / "app"
    package = app / PACKAGE
    package.mkdir(parents=True)
    old = b"old = True\n"
    (package / "__init__.py").write_bytes(old)

    with pytest.raises(SyntaxError):
        pack.install_code(app)
    assert (package / "__init__.py").read_bytes() == old
    assert not list(app.glob(".code-backup-*"))


def test_failed_switch_restores_previous_code(pack, tmp_path, monkeypatch):
    app = tmp_path / "app"
    active = app / PACKAGE
    active.mkdir(parents=True)
    (active / "previous.py").write_bytes(b"previous = True\n")
    requirement = app / "requirements.txt"
    requirement.write_bytes(b"previous requirement list\n")
    replace = pack.os.replace

    def busy(src, dst):
        if dst == requirement:
            raise PermissionError("installation metadata unavailable")
        return replace(src, dst)

    monkeypatch.setattr(pack.os, "replace", busy)
    with pytest.raises(PermissionError, match="installation metadata unavailable"):
        pack.install_code(app)
    assert list(active.iterdir()) == [active / "previous.py"]
    assert (active / "previous.py").read_bytes() == b"previous = True\n"
    assert requirement.read_bytes() == b"previous requirement list\n"
    assert not (app / ".code-install.lock").exists()
