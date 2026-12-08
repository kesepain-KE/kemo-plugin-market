"""管理端业务服务。

所有写操作都经过内容根锁与 revision 校验；上传只预览、不落正式目录，
确认后才写入 packages/ 并登记为 listed。业务层不接触 HTTP，便于测试。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import stat
import threading
import time
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import yaml

from . import config as config_module
from . import publication
from .builder import BuildError, build, write
from .manifest import MANIFEST_NAME, PackageError, manifest_fields, read_manifest, sha256_of
from .schema import (
    CATEGORIES,
    DEFAULT_CATEGORY,
    DEFAULT_COMPATIBILITY,
    MAX_PACKAGE_BYTES,
    CatalogEntry,
    EntryError,
    validate_document,
)
from .verify import VerifyError, verify_source

PREVIEW_TTL_SECONDS = 10 * 60
MAX_UPLOAD_FILES = 500
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_COMPRESSION_RATIO = 1000
LOG_RELATIVE = Path("logs") / "admin.log"


class AdminError(Exception):
    """可直接映射为 HTTP JSON 的业务错误。"""

    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class NotFound(AdminError):
    def __init__(self, message: str):
        super().__init__("not_found", message, status=404)


class Conflict(AdminError):
    def __init__(self, message: str, *, code: str = "conflict"):
        super().__init__(code, message, status=409)


@dataclass
class UploadInfo:
    filename: str
    sha256: str
    size: int
    fields: dict[str, Any]
    file_count: int
    expanded_size: int


@dataclass
class PreviewRecord:
    token: str
    filename: str
    sha256: str
    size: int
    data: bytes
    fields: dict[str, Any]
    file_count: int
    expanded_size: int
    created_at: float
    expires_at: float


@dataclass
class IndexView:
    exists: bool
    entries: list[CatalogEntry] = field(default_factory=list)
    error: str = ""
    size: int = 0
    mtime: str = ""

    def filenames(self) -> set[str]:
        names: set[str] = set()
        for entry in self.entries:
            path = unquote(urlsplit(entry.url).path)
            names.add(path.rsplit("/", 1)[-1])
        return names


class AdminService:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self._previews: dict[str, PreviewRecord] = {}
        self._preview_lock = threading.Lock()
        self._op_lock = threading.RLock()
        self._log_lock = threading.Lock()

    # ---------------------------------------------------------------- helpers

    def _config(self) -> config_module.Config:
        try:
            return config_module.load(self.root)
        except config_module.ConfigError as exc:
            raise AdminError("config_error", str(exc), status=500) from None

    def _state(self) -> publication.MarketState:
        try:
            return publication.load_state(
                self.root,
                self._config().packages_dir,
                strict=False,
                use_lock=True,
            )
        except publication.StateError as exc:
            raise AdminError("state_error", str(exc), status=500) from None

    def _index(self) -> IndexView:
        path = self.root / "index.json"
        if not path.is_file():
            return IndexView(exists=False)
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            entries = validate_document(raw)
        except (OSError, UnicodeError, json.JSONDecodeError, EntryError) as exc:
            return IndexView(
                exists=True,
                error=str(exc),
                size=path.stat().st_size if path.exists() else 0,
            )
        return IndexView(
            exists=True,
            entries=entries,
            size=path.stat().st_size,
            mtime=datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(
                timespec="seconds"
            ),
        )

    def _index_names(self) -> set[str]:
        return self._index().filenames()

    @staticmethod
    def _iso_from_mtime(value: float) -> str:
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat(timespec="seconds")

    def _log(self, level: str, action: str, message: str, **detail: Any) -> None:
        entry: dict[str, Any] = {
            "time": publication.utc_now(),
            "level": level.upper(),
            "action": action,
            "message": message,
        }
        if detail:
            entry["detail"] = detail
        path = self.root / LOG_RELATIVE
        with self._log_lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                # 日志不可写不应让管理操作失败
                pass

    def _assert_revision(self, state: publication.MarketState, expected: int | None) -> None:
        if expected is not None and state.revision != expected:
            raise Conflict(
                f"发布状态已变化（当前 {state.revision}，请求 {expected}），请刷新后重试",
                code="revision_conflict",
            )

    def _market_fields(
        self,
        fields: dict[str, Any] | None,
        cfg: config_module.Config,
        identity: str | None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "name": "",
            "category": "",
            "summary": "",
            "author": "",
            "capabilities": [],
            "compatibility": "",
        }
        if fields:
            override = cfg.overrides.get(fields["id"]) if identity else None
            capabilities = override.capabilities if override and override.capabilities is not None else None
            if capabilities is None:
                capabilities = ["llm"] if fields["provider_enabled"] else []
            result = {
                "name": fields["name"],
                "category": override.category if override and override.category else fields["category"],
                "summary": override.summary if override and override.summary is not None else fields["summary"],
                "author": override.author if override and override.author is not None else fields["author"],
                "capabilities": capabilities,
                "compatibility": (
                    override.compatibility
                    if override and override.compatibility
                    else fields["compatibility"] or DEFAULT_COMPATIBILITY
                ),
            }
        return result

    def _package_item(
        self,
        filename: str,
        record: publication.PackageRecord | None,
        *,
        cfg: config_module.Config,
        exists: bool,
        fields: dict[str, Any] | None,
        manifest_error: str,
        index_names: set[str],
    ) -> dict[str, Any]:
        identity = record.id if record and record.id else (fields["id"] if fields else "")
        market = self._market_fields(fields, cfg, identity)
        if record is None:
            state_status = ""
            added_at = ""
        else:
            state_status = record.status
            added_at = record.added_at

        in_index = filename in index_names
        if not exists:
            ui_status = "missing"
        elif state_status == "unlisted":
            ui_status = "unlisted"
        elif state_status == "error":
            ui_status = "error"
        elif in_index:
            ui_status = "published"
        elif state_status == "listed":
            ui_status = "pending"
        else:
            ui_status = "unregistered"

        path = cfg.packages_dir / filename
        size = record.size if record else 0
        if exists:
            try:
                size = path.stat().st_size
            except OSError:
                pass
        error = (record.error if record else "") or manifest_error

        return {
            "filename": filename,
            "id": identity,
            "name": market["name"] or identity or filename,
            "version": record.version if record else (fields["version"] if fields else ""),
            "category": market["category"] or DEFAULT_CATEGORY,
            "summary": market["summary"],
            "author": market["author"],
            "capabilities": market["capabilities"],
            "compatibility": market["compatibility"],
            "size": size,
            "sha256": record.sha256 if record else "",
            "status": ui_status,
            "state_status": state_status,
            "in_index": in_index,
            "exists": exists,
            "error": error,
            "added_at": added_at,
            "url": f"{cfg.base_url}/packages/{filename}",
            "mtime": self._iso_from_mtime(path.stat().st_mtime) if exists else "",
        }

    # ---------------------------------------------------------------- read API

    def overview(self) -> dict[str, Any]:
        cfg = self._config()
        state = self._state()
        index = self._index()
        packages = self.list_packages()
        counts = {
            "total": len(packages),
            "published": sum(1 for p in packages if p["status"] == "published"),
            "pending": sum(1 for p in packages if p["status"] == "pending"),
            "unlisted": sum(1 for p in packages if p["status"] == "unlisted"),
            "error": sum(1 for p in packages if p["status"] == "error"),
            "missing": sum(1 for p in packages if p["status"] == "missing"),
            "unregistered": sum(1 for p in packages if p["status"] == "unregistered"),
        }
        recent = sorted(
            packages,
            key=lambda item: (item["added_at"] or item["mtime"] or "", item["filename"]),
            reverse=True,
        )[:6]
        return {
            "revision": state.revision,
            "base_url": cfg.base_url,
            "index_url": f"{cfg.base_url}/index.json",
            "packages_dir": self._display_packages_dir(cfg),
            "counts": counts,
            "index": {
                "exists": index.exists,
                "entries": len(index.entries),
                "size": index.size,
                "mtime": index.mtime,
                "error": index.error,
            },
            "last_build": state.last_build,
            "recent": recent,
        }

    def list_packages(self) -> list[dict[str, Any]]:
        cfg = self._config()
        state = self._state()
        index_names = self._index_names()
        items: list[dict[str, Any]] = []

        for filename, record in state.packages.items():
            path = cfg.packages_dir / filename
            exists = path.is_file()
            fields: dict[str, Any] | None = None
            manifest_error = ""
            if exists:
                try:
                    fields = manifest_fields(read_manifest(path), package=path)
                except (PackageError, OSError) as exc:
                    manifest_error = str(exc)
            items.append(
                self._package_item(
                    filename,
                    record,
                    cfg=cfg,
                    exists=exists,
                    fields=fields,
                    manifest_error=manifest_error,
                    index_names=index_names,
                )
            )

        known = set(state.packages)
        if cfg.packages_dir.is_dir():
            for path in sorted(cfg.packages_dir.iterdir(), key=lambda p: p.name):
                if not path.is_file() or path.suffix.lower() != ".zip" or path.name in known:
                    continue
                fields = None
                manifest_error = ""
                try:
                    fields = manifest_fields(read_manifest(path), package=path)
                except (PackageError, OSError) as exc:
                    manifest_error = str(exc)
                items.append(
                    self._package_item(
                        path.name,
                        None,
                        cfg=cfg,
                        exists=True,
                        fields=fields,
                        manifest_error=manifest_error,
                        index_names=index_names,
                    )
                )

        items.sort(
            key=lambda item: (
                1 if item["status"] in {"missing", "unregistered"} else 0,
                -(int(datetime.fromisoformat(item["added_at"]).timestamp()) if item["added_at"] else 0),
                item["filename"].lower(),
            )
        )
        return items

    def get_package(self, filename: str) -> dict[str, Any]:
        for item in self.list_packages():
            if item["filename"] == filename:
                return item
        raise NotFound(f"插件包不存在：{filename}")

    def _display_packages_dir(self, cfg: config_module.Config) -> str:
        try:
            return cfg.packages_dir.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return str(cfg.packages_dir)

    def get_settings(self) -> dict[str, Any]:
        cfg = self._config()
        state = self._state()
        overrides = {
            identity: {key: value for key, value in asdict(value).items() if value is not None}
            for identity, value in sorted(cfg.overrides.items())
        }
        return {
            "revision": state.revision,
            "base_url": cfg.base_url,
            "packages_dir": self._display_packages_dir(cfg),
            "overrides": overrides,
            "index_url": f"{cfg.base_url}/index.json",
            "last_build": state.last_build,
        }

    def read_logs(self, *, level: str = "", query: str = "", limit: int = 100) -> list[dict[str, Any]]:
        path = self.root / LOG_RELATIVE
        if not path.is_file():
            return []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return []
        wanted_level = level.strip().upper()
        needle = query.strip().lower()
        rows: list[dict[str, Any]] = []
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            if wanted_level and str(row.get("level", "")).upper() != wanted_level:
                continue
            haystack = " ".join(
                str(row.get(key, "")) for key in ("action", "message", "level", "time")
            ) + " " + json.dumps(row.get("detail") or {}, ensure_ascii=False)
            if needle and needle not in haystack.lower():
                continue
            rows.append(row)
            if len(rows) >= max(1, min(int(limit), 500)):
                break
        return rows

    def export_logs(self) -> str:
        path = self.root / LOG_RELATIVE
        if not path.is_file():
            return ""
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return ""

    # ---------------------------------------------------------------- upload

    @staticmethod
    def _safe_filename(filename: str) -> str:
        value = (filename or "").strip()
        if not value or len(value) > 120:
            raise AdminError("invalid_filename", "文件名必须是非空且不超过 120 字符")
        if value != Path(value).name or "/" in value or "\\" in value or "\x00" in value:
            raise AdminError("invalid_filename", "文件名不能包含路径分隔符")
        if not value.lower().endswith(".zip"):
            raise AdminError("invalid_filename", "只接受 .zip 文件")
        if value.startswith("."):
            raise AdminError("invalid_filename", "文件名不能以点开头")
        if not re.match(r"^[\w.\-]+\.zip$", value, re.UNICODE):
            raise AdminError("invalid_filename", "文件名只能包含字母、数字、下划线、点和连字符")
        return value

    @staticmethod
    def _check_member(name: str) -> None:
        if not name:
            raise AdminError("invalid_zip", "ZIP 中存在空文件名")
        if name.startswith("/") or name.startswith("\\"):
            raise AdminError("invalid_zip", f"ZIP 中存在绝对路径：{name}")
        if re.match(r"^[A-Za-z]:", name):
            raise AdminError("invalid_zip", f"ZIP 中存在盘符路径：{name}")
        if "\\" in name or "\x00" in name:
            raise AdminError("invalid_zip", f"ZIP 路径包含非法字符：{name!r}")
        if "//" in name:
            raise AdminError("invalid_zip", f"ZIP 路径包含空段：{name}")
        parts = PurePosixPath(name.rstrip("/")).parts
        if not parts or any(part in {"", ".", ".."} for part in parts):
            raise AdminError("invalid_zip", f"ZIP 路径非法：{name}")

    def inspect_upload(self, filename: str, data: bytes) -> UploadInfo:
        if not data:
            raise AdminError("invalid_zip", "上传内容为空")
        if len(data) > MAX_PACKAGE_BYTES:
            raise AdminError(
                "too_large",
                f"ZIP 大小 {len(data)} 字节超过 {MAX_PACKAGE_BYTES // (1024 * 1024)} MiB 上限",
            )
        if data[:2] != b"PK":
            raise AdminError("invalid_zip", "上传内容不是 ZIP")

        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise AdminError("invalid_zip", "不是有效的 ZIP") from None

        names: set[str] = set()
        file_count = 0
        expanded = 0
        try:
            for info in archive.infolist():
                self._check_member(info.filename)
                folded = info.filename.rstrip("/").casefold()
                if folded in names:
                    raise AdminError("invalid_zip", f"ZIP 中存在重复路径：{info.filename}")
                names.add(folded)
                if info.flag_bits & 0x1:
                    raise AdminError("invalid_zip", f"ZIP 中存在加密条目：{info.filename}")
                mode = (info.external_attr >> 16) & 0xFFFF
                file_type = mode & 0o170000
                if file_type == stat.S_IFLNK:
                    raise AdminError("invalid_zip", f"ZIP 中存在符号链接：{info.filename}")
                if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise AdminError("invalid_zip", f"ZIP 中存在特殊文件：{info.filename}")
                if info.is_dir():
                    continue
                file_count += 1
                if file_count > MAX_UPLOAD_FILES:
                    raise AdminError("invalid_zip", f"ZIP 文件数超过 {MAX_UPLOAD_FILES}")
                expanded += info.file_size
                if expanded > MAX_EXPANDED_BYTES:
                    raise AdminError(
                        "invalid_zip",
                        f"ZIP 展开后超过 {MAX_EXPANDED_BYTES // (1024 * 1024)} MiB",
                    )
                if info.file_size > 1024 * 1024 and info.compress_size > 0:
                    ratio = info.file_size / info.compress_size
                    if ratio > MAX_COMPRESSION_RATIO:
                        raise AdminError("invalid_zip", f"ZIP 压缩比异常：{info.filename}")

            if MANIFEST_NAME not in archive.namelist():
                raise AdminError("invalid_zip", "ZIP 根目录必须直接包含 plugin.yaml")
            if "plugin.yaml" in names and archive.namelist().count("plugin.yaml") > 1:
                raise AdminError("invalid_zip", "ZIP 中存在重复的 plugin.yaml")
            manifest_info = archive.getinfo(MANIFEST_NAME)
            if manifest_info.file_size > MAX_MANIFEST_BYTES:
                raise AdminError(
                    "invalid_manifest",
                    f"plugin.yaml 超过 {MAX_MANIFEST_BYTES // 1024} KiB 上限",
                )
            raw_manifest = archive.read(MANIFEST_NAME)
        finally:
            archive.close()

        try:
            manifest = yaml.safe_load(raw_manifest.decode("utf-8-sig"))
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            raise AdminError("invalid_manifest", f"plugin.yaml 无法解析（{exc}）") from None
        if not isinstance(manifest, dict):
            raise AdminError("invalid_manifest", "plugin.yaml 顶层必须是映射")

        try:
            fields = manifest_fields(manifest, package=Path(filename))
        except PackageError as exc:
            raise AdminError("invalid_manifest", str(exc)) from None
        if fields["category"] not in CATEGORIES:
            raise AdminError(
                "invalid_manifest",
                f"category 必须是 {', '.join(CATEGORIES)} 之一",
            )

        digest = hashlib.sha256(data).hexdigest()
        capabilities = ["llm"] if fields["provider_enabled"] else []
        try:
            CatalogEntry(
                id=fields["id"],
                name=fields["name"],
                version=fields["version"],
                url=f"https://example.invalid/packages/{filename}",
                sha256=digest,
                summary=fields["summary"],
                author=fields["author"],
                category=fields["category"],
                capabilities=capabilities,
                compatibility=fields["compatibility"] or DEFAULT_COMPATIBILITY,
            ).validate()
        except EntryError as exc:
            raise AdminError("invalid_manifest", str(exc)) from None

        return UploadInfo(
            filename=filename,
            sha256=digest,
            size=len(data),
            fields=fields,
            file_count=file_count,
            expanded_size=expanded,
        )

    def _assert_no_conflict(
        self,
        filename: str,
        identity: str,
        version: str,
        state: publication.MarketState,
        packages_dir: Path,
    ) -> None:
        folded = filename.casefold()
        existing = {name.casefold() for name in state.packages}
        if packages_dir.is_dir():
            existing |= {path.name.casefold() for path in packages_dir.iterdir() if path.is_file()}
        if folded in existing:
            raise Conflict(f"同名插件包已存在：{filename}", code="duplicate_filename")

        for name, record in state.packages.items():
            if record.status != "error" and record.id == identity and record.version == version:
                raise Conflict(
                    f"已存在同 ID 同版本插件包：{name}",
                    code="duplicate_version",
                )
        if packages_dir.is_dir():
            for path in packages_dir.iterdir():
                if not path.is_file() or path.suffix.lower() != ".zip" or path.name == filename:
                    continue
                try:
                    fields = manifest_fields(read_manifest(path), package=path)
                except (PackageError, OSError):
                    continue
                if fields["id"] == identity and fields["version"] == version:
                    raise Conflict(
                        f"已存在同 ID 同版本插件包：{path.name}",
                        code="duplicate_version",
                    )

    def _cleanup_previews(self) -> None:
        now = time.monotonic()
        with self._preview_lock:
            expired = [token for token, item in self._previews.items() if item.expires_at <= now]
            for token in expired:
                self._previews.pop(token, None)

    def preview_upload(self, filename: str, data: bytes) -> dict[str, Any]:
        filename = self._safe_filename(filename)
        info = self.inspect_upload(filename, data)
        cfg = self._config()
        state = self._state()
        self._assert_no_conflict(filename, info.fields["id"], info.fields["version"], state, cfg.packages_dir)

        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        record = PreviewRecord(
            token=token,
            filename=filename,
            sha256=info.sha256,
            size=info.size,
            data=data,
            fields=info.fields,
            file_count=info.file_count,
            expanded_size=info.expanded_size,
            created_at=now,
            expires_at=now + PREVIEW_TTL_SECONDS,
        )
        self._cleanup_previews()
        with self._preview_lock:
            self._previews[token] = record

        self._log(
            "INFO",
            "upload.preview",
            f"预览插件包 {filename}",
            filename=filename,
            id=info.fields["id"],
            version=info.fields["version"],
            sha256=info.sha256,
        )
        return {
            "token": token,
            "expires_in": PREVIEW_TTL_SECONDS,
            "filename": filename,
            "id": info.fields["id"],
            "name": info.fields["name"],
            "version": info.fields["version"],
            "summary": info.fields["summary"],
            "author": info.fields["author"],
            "category": info.fields["category"],
            "capabilities": ["llm"] if info.fields["provider_enabled"] else [],
            "compatibility": info.fields["compatibility"] or DEFAULT_COMPATIBILITY,
            "size": info.size,
            "sha256": info.sha256,
            "file_count": info.file_count,
            "expanded_size": info.expanded_size,
            "revision": state.revision,
        }

    def commit_upload(self, token: str, *, expected_revision: int | None = None) -> dict[str, Any]:
        self._cleanup_previews()
        with self._preview_lock:
            preview = self._previews.get(token)
        if preview is None:
            raise AdminError("preview_expired", "预览令牌不存在或已过期，请重新上传")
        if preview.expires_at <= time.monotonic():
            with self._preview_lock:
                self._previews.pop(token, None)
            raise AdminError("preview_expired", "预览令牌已过期，请重新上传")

        with self._op_lock:
            with publication.RootLock(self.root):
                cfg = self._config()
                state = publication.load_state(
                    self.root, cfg.packages_dir, strict=False, use_lock=False
                )
                self._assert_revision(state, expected_revision)
                self._assert_no_conflict(
                    preview.filename,
                    preview.fields["id"],
                    preview.fields["version"],
                    state,
                    cfg.packages_dir,
                )

                incoming = self.root / "incoming"
                incoming.mkdir(parents=True, exist_ok=True)
                temporary = incoming / f".upload-{token}.zip"
                target = cfg.packages_dir / preview.filename
                temporary.write_bytes(preview.data)
                try:
                    os.replace(temporary, target)
                except OSError as exc:
                    temporary.unlink(missing_ok=True)
                    raise AdminError("write_failed", f"写入插件包失败：{exc}", status=500) from None

                record = publication.PackageRecord(
                    id=preview.fields["id"],
                    version=preview.fields["version"],
                    sha256=preview.sha256,
                    size=preview.size,
                    status="listed",
                    added_at=publication.utc_now(),
                )
                state.packages[preview.filename] = record
                state.revision += 1
                try:
                    publication.save_state(self.root, state)
                except publication.StateError:
                    target.unlink(missing_ok=True)
                    raise

        with self._preview_lock:
            self._previews.pop(token, None)

        self._log(
            "INFO",
            "upload.commit",
            f"已写入插件包 {preview.filename}，等待构建索引",
            filename=preview.filename,
            id=preview.fields["id"],
            version=preview.fields["version"],
            sha256=preview.sha256,
        )
        return {
            "filename": preview.filename,
            "id": preview.fields["id"],
            "version": preview.fields["version"],
            "size": preview.size,
            "sha256": preview.sha256,
            "revision": state.revision,
            "needs_build": True,
        }

    # ---------------------------------------------------------------- publish ops

    def unlist(self, filename: str, *, expected_revision: int | None = None) -> dict[str, Any]:
        with self._op_lock:
            with publication.RootLock(self.root):
                cfg = self._config()
                state = publication.load_state(
                    self.root, cfg.packages_dir, strict=False, use_lock=False
                )
                self._assert_revision(state, expected_revision)
                record = state.packages.get(filename)
                if record is None:
                    raise NotFound(f"插件包不在发布状态中：{filename}")
                if record.status == "error":
                    raise Conflict(
                        "异常包不能直接下架，请先修复 ZIP 或手工清理",
                        code="error_not_listed",
                    )
                if record.status != "unlisted":
                    record.status = "unlisted"
                    record.error = ""
                    state.revision += 1
                    publication.save_state(self.root, state)
                index_contains = filename in self._index_names()

        self._log(
            "INFO",
            "package.unlist",
            f"下架 {filename}，本地 ZIP 保留",
            filename=filename,
            needs_build=index_contains,
        )
        return {
            "filename": filename,
            "status": "unlisted",
            "revision": state.revision,
            "index_contains": index_contains,
            "needs_build": index_contains,
        }

    def restore(self, filename: str, *, expected_revision: int | None = None) -> dict[str, Any]:
        with self._op_lock:
            with publication.RootLock(self.root):
                cfg = self._config()
                state = publication.load_state(
                    self.root, cfg.packages_dir, strict=False, use_lock=False
                )
                self._assert_revision(state, expected_revision)
                record = state.packages.get(filename)
                if record is None:
                    raise NotFound(f"插件包不在发布状态中：{filename}")
                if record.status != "unlisted":
                    raise Conflict(
                        f"仅允许恢复已下架的包，当前状态为 {record.status}",
                        code="restore_not_allowed",
                    )
                record.status = "listed"
                record.error = ""
                state.revision += 1
                publication.save_state(self.root, state)

        self._log(
            "INFO",
            "package.restore",
            f"恢复 {filename}，等待构建索引",
            filename=filename,
        )
        return {
            "filename": filename,
            "status": "listed",
            "revision": state.revision,
            "needs_build": True,
        }

    def delete(self, filename: str, *, expected_revision: int | None = None) -> dict[str, Any]:
        with self._op_lock:
            with publication.RootLock(self.root):
                cfg = self._config()
                state = publication.load_state(
                    self.root, cfg.packages_dir, strict=False, use_lock=False
                )
                self._assert_revision(state, expected_revision)
                record = state.packages.get(filename)
                if record is None:
                    raise NotFound(f"插件包不在发布状态中：{filename}")
                if record.status == "listed":
                    raise Conflict("已发布或待发布的包必须先下架，不能直接删除", code="unlist_required")
                if record.status != "unlisted":
                    raise Conflict(
                        f"仅允许删除已下架的包，当前状态为 {record.status}",
                        code="delete_not_allowed",
                    )

                index = self._index()
                if index.error:
                    raise Conflict(
                        f"index.json 无法解析，无法确认包是否仍在索引中：{index.error}",
                        code="index_invalid",
                    )
                if filename in index.filenames():
                    raise Conflict(
                        "索引仍包含该包，请先重建索引，确认下架生效后再删除",
                        code="build_required",
                    )

                path = cfg.packages_dir / filename
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    raise AdminError("delete_failed", f"删除 ZIP 失败：{exc}", status=500) from None

                del state.packages[filename]
                state.revision += 1
                publication.save_state(self.root, state)

        self._log("INFO", "package.delete", f"删除插件包 {filename}", filename=filename)
        return {"filename": filename, "revision": state.revision}

    def build_index(self, *, expected_revision: int | None = None) -> dict[str, Any]:
        with self._op_lock:
            with publication.RootLock(self.root):
                cfg = self._config()
                state = publication.load_state(
                    self.root, cfg.packages_dir, strict=False, use_lock=False
                )
                self._assert_revision(state, expected_revision)

                old_index = self._index()
                old_map = {
                    (entry.id, entry.version): (entry.sha256, entry.url)
                    for entry in old_index.entries
                }

                try:
                    result = build(self.root, config=cfg, state=state)
                except (BuildError, PackageError) as exc:
                    self._log("ERROR", "index.build", f"构建失败：{exc}")
                    raise AdminError("build_failed", str(exc)) from None

                write(self.root, result)
                new_map = {
                    (entry.id, entry.version): (entry.sha256, entry.url)
                    for entry in result.entries
                }
                added = sorted(set(new_map) - set(old_map))
                removed = sorted(set(old_map) - set(new_map))
                updated = sorted(key for key in set(new_map) & set(old_map) if new_map[key] != old_map[key])

                state.last_build = {
                    "at": publication.utc_now(),
                    "entries": len(result.entries),
                    "size": result.size,
                    "sha256": hashlib.sha256(result.payload.encode("utf-8")).hexdigest(),
                    "added": [f"{identity} v{version}" for identity, version in added],
                    "updated": [f"{identity} v{version}" for identity, version in updated],
                    "removed": [f"{identity} v{version}" for identity, version in removed],
                    "warnings": result.warnings,
                }
                state.revision += 1
                publication.save_state(self.root, state)

        self._log(
            "INFO",
            "index.build",
            f"索引构建完成：{len(result.entries)} 个条目，{result.size} 字节",
            added=len(added),
            updated=len(updated),
            removed=len(removed),
            warnings=len(result.warnings),
        )
        return {
            "revision": state.revision,
            "entries": len(result.entries),
            "size": result.size,
            "added": [f"{identity} v{version}" for identity, version in added],
            "updated": [f"{identity} v{version}" for identity, version in updated],
            "removed": [f"{identity} v{version}" for identity, version in removed],
            "warnings": result.warnings,
            "skipped": result.skipped,
        }

    def verify(self, url: str | None = None) -> dict[str, Any]:
        cfg = self._config()
        target = (url or "").strip() or f"{cfg.base_url}/index.json"
        try:
            result = verify_source(target)
        except VerifyError as exc:
            raise AdminError("invalid_url", str(exc)) from None

        self._log(
            "INFO" if result.ok else "ERROR",
            "source.verify",
            f"线上校验{'通过' if result.ok else '失败'}：{result.entry_count} 个条目",
            url=result.index_url,
            failures=result.failures,
        )
        return {
            "ok": result.ok,
            "index_url": result.index_url,
            "index_bytes": result.index_bytes,
            "entries": result.entry_count,
            "failures": result.failures,
            "lines": result.lines,
        }

    # ---------------------------------------------------------------- settings

    def save_settings(self, payload: dict[str, Any], *, expected_revision: int | None = None) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise AdminError("invalid_settings", "配置必须是对象")
        unknown = sorted(set(payload) - {"base_url", "packages_dir", "overrides", "revision"})
        if unknown:
            raise AdminError("invalid_settings", "未知配置字段：" + ", ".join(unknown))

        base_url = payload.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise AdminError("invalid_settings", "base_url 必须是非空字符串")
        base_url = base_url.strip().rstrip("/")
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise AdminError("invalid_settings", "base_url 必须是 http(s) 地址")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise AdminError("invalid_settings", "base_url 不能包含凭据、查询参数或 fragment")

        overrides = payload.get("overrides") or {}
        if not isinstance(overrides, dict):
            raise AdminError("invalid_settings", "overrides 必须是对象")

        with self._op_lock:
            with publication.RootLock(self.root):
                cfg = self._config()
                state = publication.load_state(
                    self.root, cfg.packages_dir, strict=False, use_lock=False
                )
                self._assert_revision(state, expected_revision)

                packages_dir_value = payload.get("packages_dir")
                if packages_dir_value is not None:
                    if not isinstance(packages_dir_value, str) or not packages_dir_value.strip():
                        raise AdminError("invalid_settings", "packages_dir 必须是非空字符串")
                    requested = Path(packages_dir_value.strip())
                    if requested.is_absolute() or ".." in requested.parts:
                        raise AdminError("invalid_settings", "packages_dir 必须是内容根内的相对路径")
                    resolved = (self.root / requested).resolve()
                    try:
                        resolved.relative_to(self.root)
                    except ValueError:
                        raise AdminError("invalid_settings", "packages_dir 必须位于内容根内") from None
                    if not resolved.is_dir():
                        raise AdminError("invalid_settings", f"packages_dir 目录不存在：{requested}")
                    if resolved != cfg.packages_dir.resolve() and state.packages:
                        raise AdminError(
                            "invalid_settings",
                            "已有发布状态时不能切换 packages_dir；请先清空状态或手工迁移",
                        )
                    display_dir = requested.as_posix()
                else:
                    display_dir = self._display_packages_dir(cfg)

                config_path = self.root / config_module.CONFIG_NAME
                old_text = config_path.read_text(encoding="utf-8")
                document = {
                    "base_url": base_url,
                    "packages_dir": display_dir,
                }
                if overrides:
                    document["overrides"] = overrides

                new_text = yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
                temporary = config_path.with_name(f".{config_path.name}.tmp")
                temporary.write_text(new_text, encoding="utf-8", newline="\n")
                os.replace(temporary, config_path)
                try:
                    config_module.load(self.root)
                except config_module.ConfigError as exc:
                    new_text_path = config_path.with_name(f".{config_path.name}.tmp")
                    new_text_path.write_text(old_text, encoding="utf-8", newline="\n")
                    os.replace(new_text_path, config_path)
                    raise AdminError("invalid_settings", str(exc)) from None

                state.revision += 1
                publication.save_state(self.root, state)

        self._log(
            "INFO",
            "settings.save",
            "market.yaml 已保存，重新构建索引后生效",
            base_url=base_url,
            packages_dir=display_dir,
        )
        return self.get_settings()
