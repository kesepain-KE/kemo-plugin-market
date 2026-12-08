"""发布状态与原子存储。

`market-state.json` 是管理端的唯一真源：哪些 ZIP 允许进入索引、哪些已下架、
哪些在迁移时校验失败，全部记录在这里。公网索引保持原样，不新增管理字段。

所有写操作共用内容根锁，状态文件先写临时文件再替换，避免读到半个 JSON。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .fs import FileLock, LockTimeout, atomic_file
from .manifest import PackageError, manifest_fields, read_manifest, sha256_of
from .schema import EntryError, validate_id, validate_sha256, validate_version

STATE_NAME = "market-state.json"
LOCK_NAME = ".market-state.lock"
STATE_SCHEMA_VERSION = 1
STATUSES = ("listed", "unlisted", "error")


class StateError(ValueError):
    """发布状态文件不合法或无法写入。"""


class RevisionConflict(StateError):
    """状态 revision 已变化，写操作被拒绝。"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class RootLock(FileLock):
    def __init__(self, root: Path, *, timeout: float = 10.0):
        super().__init__(root / LOCK_NAME, timeout=timeout)

    def __enter__(self):
        try:
            return super().__enter__()
        except LockTimeout as exc:
            raise StateError(str(exc)) from None


@contextmanager
def root_lock(root: Path, **kwargs):
    with RootLock(root, **kwargs) as lock:
        yield lock


@dataclass
class PackageRecord:
    """一个 ZIP 的发布状态。sha256 为登记时的文件摘要。"""

    id: str
    version: str
    sha256: str
    size: int
    status: str = "listed"
    added_at: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "version": self.version,
            "sha256": self.sha256,
            "size": self.size,
            "status": self.status,
            "added_at": self.added_at,
        }
        if self.error:
            payload["error"] = self.error
        return payload


@dataclass
class MarketState:
    revision: int = 1
    packages: dict[str, PackageRecord] = field(default_factory=dict)
    last_build: dict[str, Any] | None = None
    schema_version: int = STATE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "revision": self.revision,
            "packages": {
                name: record.to_dict()
                for name, record in sorted(self.packages.items())
            },
            "last_build": self.last_build,
        }


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StateError(f"{path.name} 无法解析（{exc}）") from None


def save_state(root: Path, state: MarketState) -> Path:
    root = root.resolve()
    document = state.to_dict()
    _validate_document(document)
    atomic_file(root / STATE_NAME, (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode())
    return root / STATE_NAME


def _validate_package_name(name: str) -> None:
    if not name or len(name) > 200:
        raise StateError("market-state.json 的包文件名长度不合法")
    if name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        raise StateError(f"market-state.json 的包文件名包含路径分隔符：{name!r}")
    if ":" in name or Path(name).name != name:
        raise StateError(f"market-state.json 的包文件名必须是纯文件名：{name!r}")
    if not name.lower().endswith(".zip"):
        raise StateError(f"market-state.json 的包文件名必须以 .zip 结尾：{name!r}")


def _validate_document(raw: Any) -> MarketState:
    if not isinstance(raw, dict):
        raise StateError("market-state.json 顶层必须是对象")
    if raw.get("schema_version") != STATE_SCHEMA_VERSION:
        raise StateError(f"market-state.json schema_version 必须是 {STATE_SCHEMA_VERSION}")
    revision = raw.get("revision")
    if not isinstance(revision, int) or revision < 1:
        raise StateError("market-state.json revision 必须是从 1 开始的整数")
    packages_raw = raw.get("packages")
    if not isinstance(packages_raw, dict):
        raise StateError("market-state.json packages 必须是对象")

    packages: dict[str, PackageRecord] = {}
    for name, value in packages_raw.items():
        if not isinstance(name, str) or not name:
            raise StateError("market-state.json 的包文件名必须是非空字符串")
        _validate_package_name(name)
        if not isinstance(value, dict):
            raise StateError(f"market-state.json 的 {name} 必须是对象")
        status = value.get("status")
        if status not in STATUSES:
            raise StateError(f"market-state.json 的 {name}.status 不合法：{status!r}")
        size = value.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise StateError(f"market-state.json 的 {name}.size 必须是非负整数")
        identity = value.get("id", "")
        version = value.get("version", "")
        digest = value.get("sha256", "")
        added_at = value.get("added_at", "")
        error = value.get("error", "")
        if not isinstance(identity, str) or not isinstance(version, str):
            raise StateError(f"market-state.json 的 {name} id/version 必须是字符串")
        if not isinstance(digest, str) or not isinstance(added_at, str) or not isinstance(error, str):
            raise StateError(f"market-state.json 的 {name} 字段类型不合法")
        if status != "error":
            try:
                validate_id(identity)
                validate_version(version)
                validate_sha256(digest)
            except EntryError as exc:
                raise StateError(f"market-state.json 的 {name} 不合法：{exc}") from None
            if not added_at:
                raise StateError(f"market-state.json 的 {name}.added_at 不能为空")
        packages[name] = PackageRecord(
            id=identity,
            version=version,
            sha256=digest,
            size=size,
            status=status,
            added_at=added_at,
            error=error,
        )

    last_build = raw.get("last_build")
    if last_build is not None and not isinstance(last_build, dict):
        raise StateError("market-state.json 的 last_build 必须是对象或 null")
    return MarketState(
        revision=revision,
        packages=packages,
        last_build=last_build,
        schema_version=STATE_SCHEMA_VERSION,
    )


def read_state(root: Path) -> MarketState:
    root = root.resolve()
    path = root / STATE_NAME
    if not path.is_file():
        raise StateError(f"{path} 不存在")
    return _validate_document(_read_json(path))


def record_for_package(path: Path, *, status: str = "listed", error: str = "") -> PackageRecord:
    manifest = read_manifest(path)
    fields = manifest_fields(manifest, package=path)
    return PackageRecord(
        id=fields["id"],
        version=fields["version"],
        sha256=sha256_of(path),
        size=path.stat().st_size,
        status=status,
        added_at=utc_now(),
        error=error,
    )


def _migrate(
    root: Path,
    packages_dir: Path,
    *,
    strict: bool,
    now: str,
    persist: bool = True,
) -> MarketState:
    packages: dict[str, PackageRecord] = {}
    if packages_dir.is_dir():
        candidates = sorted(
            (
                p
                for p in packages_dir.iterdir()
                if p.is_file() and p.suffix.lower() == ".zip"
            ),
            key=lambda p: p.name,
        )
        for path in candidates:
            try:
                record = record_for_package(path)
            except (PackageError, OSError) as exc:
                if strict:
                    raise PackageError(str(exc)) from None
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                record = PackageRecord(
                    id="",
                    version="",
                    sha256="",
                    size=size,
                    status="error",
                    added_at=now,
                    error=str(exc),
                )
            packages[path.name] = record
    state = MarketState(revision=1, packages=packages, last_build=None)
    if persist:
        save_state(root, state)
    return state


def load_state(
    root: Path,
    packages_dir: Path,
    *,
    strict: bool = True,
    use_lock: bool = True,
    persist: bool = True,
    now: str | None = None,
) -> MarketState:
    """读取状态；首次运行扫描 packages/ 做一次迁移。

    strict=True 时，迁移遇到非法 ZIP 直接抛 PackageError（保持 CLI 原有行为）；
    strict=False 时记录为 error，供管理端展示并继续使用。
    persist=False 供 build --check / --dry-run 使用：只在内存里迁移，不写盘。
    """
    root = root.resolve()
    packages_dir = packages_dir.resolve()
    path = root / STATE_NAME
    if path.is_file():
        return read_state(root)

    if not use_lock:
        return _migrate(
            root,
            packages_dir,
            strict=strict,
            now=now or utc_now(),
            persist=persist,
        )

    with RootLock(root):
        if path.is_file():
            return read_state(root)
        return _migrate(
            root,
            packages_dir,
            strict=strict,
            now=now or utc_now(),
            persist=persist,
        )


def mutate_state(
    root: Path,
    packages_dir: Path,
    mutator,
    *,
    expected_revision: int | None = None,
    strict: bool = False,
) -> MarketState:
    """在内容根锁内读取、修改、递增 revision 并原子保存。"""
    root = root.resolve()
    with RootLock(root):
        state = load_state(root, packages_dir, strict=strict, use_lock=False)
        if expected_revision is not None and state.revision != expected_revision:
            raise RevisionConflict(
                f"发布状态已变化（当前 revision={state.revision}，请求 {expected_revision}），请刷新后重试"
            )
        mutator(state)
        state.revision += 1
        save_state(root, state)
        return state


def set_status(
    root: Path,
    packages_dir: Path,
    filename: str,
    status: str,
    *,
    expected_revision: int | None = None,
) -> MarketState:
    if status not in STATUSES:
        raise StateError(f"未知状态：{status}")

    def apply(state: MarketState) -> None:
        record = state.packages.get(filename)
        if record is None:
            raise StateError(f"插件包不在发布状态中：{filename}")
        record.status = status
        if status != "error":
            record.error = ""

    return mutate_state(
        root,
        packages_dir,
        apply,
        expected_revision=expected_revision,
        strict=False,
    )


def remove_package(
    root: Path,
    packages_dir: Path,
    filename: str,
    *,
    expected_revision: int | None = None,
) -> MarketState:
    def apply(state: MarketState) -> None:
        if filename not in state.packages:
            raise StateError(f"插件包不在发布状态中：{filename}")
        del state.packages[filename]

    return mutate_state(
        root,
        packages_dir,
        apply,
        expected_revision=expected_revision,
        strict=False,
    )


def describe_state(state: MarketState) -> dict[str, int]:
    counts = {status: 0 for status in STATUSES}
    for record in state.packages.values():
        counts[record.status] += 1
    counts["total"] = len(state.packages)
    return counts
