"""导出可选的市场发布台源码包；打包始终使用白名单。"""

from __future__ import annotations

import argparse
import io
import json
import os
import stat
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "kemo_plugin_market"
_CODE = (
    f"{PACKAGE}/*.py", f"{PACKAGE}/agent_contract/*.py", f"{PACKAGE}/templates/*.html",
    f"{PACKAGE}/admin_assets/*.css", f"{PACKAGE}/admin_assets/*.js", f"{PACKAGE}/admin_assets/*.svg",
)
_CODE_FILES = (f"{PACKAGE}/contract-snapshot.yaml", "requirements.txt")
_DOCS = ("README.md", "README.en.md", "LICENSE", "CHANGELOG.md", "pyproject.toml", "version.json",
         "deploy/install.sh", "deploy/pack.py", "deploy/README.md", "deploy/nginx-location.conf",
         "deploy/Dockerfile", "deploy/compose.yaml", "deploy/.env.example", ".dockerignore", "deploy/secrets/admin.yaml.example",
         "deploy/docker.md",
         "deploy/kemo-market.service", "deploy/kemo-market-public.service", "deploy/kemo-market-admin.service",
         "deploy/kemo-market-submit.service", "docs/legacy-gateway.md", "examples/market.yaml", "examples/capability-market.yaml",
         "examples/build_sample.py", "examples/kemo-index.sample.json")


def source_files(*, code_only=False):
    candidates = [item for pattern in _CODE for item in ROOT.glob(pattern)]
    candidates += [ROOT / name for name in (*_CODE_FILES, *(() if code_only else _DOCS))]
    files = {}
    for path in sorted(candidates):
        name = path.relative_to(ROOT).as_posix()
        if not stat.S_ISREG(path.lstat().st_mode) or path.resolve() != path:
            raise ValueError(f"不能打包链接或特殊文件：{name}")
        files[name] = path.read_bytes()
    return files


def check_python(files):
    if not {f"{PACKAGE}/__init__.py", f"{PACKAGE}/__main__.py"} <= files.keys():
        raise ValueError("发行包缺少 Python 启动入口")
    for name, body in files.items():
        if name.endswith(".py"):
            compile(body, name, "exec")


def activate_code(app, stage):
    package = app / PACKAGE
    requirements = app / "requirements.txt"
    old_package = package.exists()
    old_requirements = requirements.exists()
    if (package.is_symlink() or (old_package and (not package.is_dir() or package.resolve() != package))
            or requirements.is_symlink() or (old_requirements and not stat.S_ISREG(requirements.lstat().st_mode))):
        raise ValueError("现有代码与依赖清单须是普通目录和文件")

    backup = None
    if old_package or old_requirements:
        backup = Path(tempfile.mkdtemp(prefix=".code-backup-", dir=app))
        if old_requirements:
            (backup / requirements.name).write_bytes(requirements.read_bytes())
        print(f"旧代码备份目录：{backup}", flush=True)

    staged = stage / PACKAGE
    staged_requirements = stage / requirements.name
    try:
        if old_package:
            os.replace(package, backup / PACKAGE)
        os.replace(staged, package)
        os.replace(staged_requirements, requirements)
    except BaseException:
        if not staged_requirements.exists():
            old = backup / requirements.name if old_requirements else requirements
            os.replace(old, requirements if old_requirements else staged_requirements)
        if not staged.exists():
            os.replace(package, staged)
        if old_package and (backup / PACKAGE).is_dir():
            os.replace(backup / PACKAGE, package)
        raise


def install_code(app):
    app = Path(os.path.abspath(app))
    if app == ROOT or app.resolve() != app:
        raise ValueError("安装目标不能是本发行源码目录或经过符号链接")
    app.mkdir(mode=0o755, parents=True, exist_ok=True)
    lock = app / ".code-install.lock"
    try:
        lock.mkdir()
    except FileExistsError:
        raise ValueError(f"已有代码安装锁，请先确认上次安装状态：{lock}") from None
    try:
        files = source_files(code_only=True)
        with tempfile.TemporaryDirectory(prefix=".code-stage-", dir=app) as tmp:
            stage = Path(tmp)
            for name, body in files.items():
                path = stage / name
                path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                path.write_bytes(body)
                path.chmod(0o644)
                if path.read_bytes() != body:
                    raise ValueError(f"暂存文件校验失败：{name}")
            check_python(files)
            activate_code(app, stage)
    finally:
        lock.rmdir()


def render(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for name, body in files.items():
            info = zipfile.ZipInfo("market_publisher/" + name)
            info.create_system = 3
            info.external_attr = (0o100755 if name == "deploy/install.sh" else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(info, body)
    return buffer.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="校验并在内存中构建 ZIP，不落盘")
    action.add_argument("--output", type=Path, help="输出 ZIP（不覆盖已有文件）")
    action.add_argument("--install-code", type=Path, help="暂存校验并替换运行代码；升级前停止相关服务")
    args = parser.parse_args()
    try:
        if args.install_code:
            install_code(args.install_code)
            return 0
        version = json.loads((ROOT / "version.json").read_bytes())["version"]
        files = source_files()
        check_python(files)
        raw = render(files)
        with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
            if bundle.testzip() is not None or set(bundle.namelist()) != {"market_publisher/" + name for name in files}:
                raise ValueError("发布包目录或 CRC 校验失败")
        if not args.check:
            target = args.output or ROOT / f"kemo-market-publisher-{version}.zip"
            with target.open("xb") as handle:
                handle.write(raw)
            print(target)
        print(f"发布包 {version}：{len(files)} 个文件，{len(raw)} 字节")
        return 0
    except (OSError, ValueError, SyntaxError) as exc:
        parser.exit(1, f"失败：{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
