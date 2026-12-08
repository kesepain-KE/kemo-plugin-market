"""能力市场的审核状态、不可变包存储与原子公网发布。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from packaging.version import Version

from .agent_contract import CONTRACT_VERSION, INDEX_MAX, INDEX_NAME, MAX_ENTRIES, ZIP_MAX, inspect_package, public_filename, read_index
from .agent_contract.archives import archive_path
from .agent_contract.wire import ID, SHA, StoreError, digest, dumps, now
from .fs import atomic_file, plain_stat, read_bounded, sync_directory
from .intake import Inbox, SUB_ID, _json, _text, checked_upload, read_settings, settings, write_settings

SCHEMA_VERSION = 2
_STATE_LIMIT = 64 * 1024 * 1024
_STATUS = {"approved", "published", "unpublished"}


def _state_error():
    return StoreError("state_invalid", "审核状态损坏或 schema 不受支持；请从对应版本的备份恢复", 500)


def _identity(package_id, version) -> str:
    if not isinstance(package_id, str) or not ID.fullmatch(package_id) or not isinstance(version, str) or len(version) > 64:
        raise StoreError("invalid_request", "能力包 ID 或版本无效")
    archive_path(package_id)
    try:
        return str(Version(version))
    except ValueError:
        raise StoreError("invalid_request", "能力包版本无效") from None


def _build_failure(exc):
    if isinstance(exc, StoreError):
        return str(exc)
    return "读取源包或写入公网目录失败，请检查目录权限、空间和文件状态"


class Market:
    def __init__(self, root: Path):
        self.inbox = Inbox(root)
        self.root = self.inbox.root
        self.private = self.inbox.private
        self.state_file = self.private / "state.json"
        self.log_file = self.private / "logs" / "admin.jsonl"
        self.packages = self.root / "packages"
        self.public = self.root / "public"
        self.index = self.public / INDEX_NAME

    def prepare(self):
        read_settings(self.root)
        self.inbox.prepare()
        for path in (self.packages, self.public, self.public / "packages", self.log_file.parent):
            mode = 0o755 if path in (self.public, self.public / "packages") else 0o750
            path.mkdir(mode=mode, exist_ok=True)
            plain_stat(path, directory=True)
        with self.inbox.lock():
            state = self._sync()
            if not self.state_file.exists():
                self._save(state)
            try:
                _, entries = self._read_public()
            except (StoreError, ValueError):
                return
            self._sync_receipts(state, entries)

    def _state(self):
        try:
            plain_stat(self.private, directory=True)
            state = _json(self.state_file, limit=_STATE_LIMIT)
        except FileNotFoundError:
            if (self.root / "market-state.json").exists():
                raise StoreError("legacy_state", "检测到网关旧状态；请使用 --mode legacy 和独立能力市场内容根", 409) from None
            return {"schema_version": SCHEMA_VERSION, "revision": 1, "submissions": {}, "packages": {},
                    "last_build": None, "last_verify": None}
        except (StoreError, ValueError):
            raise _state_error() from None
        if (type(state.get("schema_version")) is not int or state["schema_version"] != SCHEMA_VERSION
                or type(state.get("revision")) is not int or state["revision"] < 1
                or not isinstance(state.get("submissions"), dict) or not isinstance(state.get("packages"), dict)):
            raise _state_error()
        return state

    def _save(self, state):
        raw = (dumps(state) + "\n").encode()
        if len(raw) > _STATE_LIMIT:
            raise StoreError("state_limit", "审核状态已经达到存储上限", 507)
        atomic_file(self.state_file, raw)

    def _bump(self, state):
        state["revision"] += 1
        self._save(state)

    def _sync(self):
        state = self._state()
        added = []
        for folder in sorted(self.inbox.submissions.iterdir()):
            if not SUB_ID.fullmatch(folder.name) or folder.name in state["submissions"]:
                continue
            plain_stat(folder, directory=True)
            row = _json(folder / "submission.json")
            if row.get("id") != folder.name or row.get("status") != "pending":
                raise _state_error()
            state["submissions"][folder.name] = row
            added.append(folder.name)
        if added:
            self._bump(state)
            for ident in added:
                self._log("submit", submission_id=ident)
        return state

    def snapshot(self):
        with self.inbox.lock():
            return self._sync()

    def _expect(self, revision):
        state = self._sync()
        if type(revision) is not int or revision != state["revision"]:
            raise StoreError("revision_conflict", f"状态已更新（revision={state['revision']}），请刷新后重试", 409)
        return state

    def _log(self, action, **fields):
        row = {"action": action, "at": now(), **fields}
        with self.log_file.open("ab") as handle:
            handle.write((dumps(row) + "\n").encode())

    def logs(self):
        try:
            plain_stat(self.log_file)
            with self.log_file.open("rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                handle.seek(max(size - 128 * 1024, 0))
                if size > 128 * 1024:
                    handle.readline()
                lines = handle.readlines()
            return [json.loads(line) for line in reversed(lines[-100:])]
        except FileNotFoundError:
            return []

    def _submission(self, state, ident):
        self.inbox.submission_dir(ident)
        try:
            return state["submissions"][ident]
        except KeyError:
            raise StoreError("not_found", "投稿不存在", 404) from None

    def _package(self, state, package_id, version):
        canonical = _identity(package_id, version)
        versions = state["packages"].get(package_id, {})
        for spelling, row in versions.items():
            if str(Version(spelling)) == canonical or Version(spelling) == Version(version):
                return row
        raise StoreError("not_found", "能力包版本不存在", 404)

    def _raw(self, row):
        directory = self.inbox.submission_dir(row["id"])
        plain_stat(directory, directory=True)
        raw = read_bounded(directory / "package.zip", ZIP_MAX)
        if not SHA.fullmatch(row["sha256"]) or digest(raw) != row["sha256"]:
            raise StoreError("checksum_mismatch", "投稿包体与登记摘要不一致", 409)
        return raw

    def _source(self, package_id, version):
        canonical = _identity(package_id, version)
        return self.packages / package_id / (canonical + ".zip")

    def _version_conflict(self, state, package):
        wanted = Version(package["version"])
        if any(Version(version) == wanted for version in state["packages"].get(package["id"], {})):
            raise StoreError("version_conflict", "已审核的同一能力版本不可覆盖，请提交新版本", 409)

    def _sync_receipts(self, state, entries):
        keys = {(item["id"], item["version"], item["sha256"]) for item in entries}
        for row in state["submissions"].values():
            if not row["public_receipt"]:
                continue
            status = row["status"]
            ref = row.get("package_ref")
            if ref:
                item = self._package(state, ref["id"], ref["version"])
                key = (item["id"], item["version"], item["sha256"])
                status = ("published" if key in keys else
                          "unpublished" if item["index_revision"] is not None else "approved")
            if self.inbox.receipt(row["id"])["status"] != status:
                self.inbox.set_receipt(row, status)

    @staticmethod
    def _submission_summary(row):
        return {key: row[key] for key in ("id", "created_at", "package", "status", "warnings")}

    def submissions(self):
        state = self.snapshot()
        rows = [self._submission_summary(row) for row in state["submissions"].values()]
        rows.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
        return {"submissions": rows, "revision": state["revision"]}

    def submission(self, ident):
        state = self.snapshot()
        row = self._submission(state, ident)
        details = dict(row)
        details.pop("public_receipt")
        if row.get("package_ref"):
            reference = row["package_ref"]
            details["package_status"] = self.package_view(state, reference["id"], reference["version"])
        try:
            details["validation"] = inspect_package(self._raw(row)).review()
        except (StoreError, ValueError, FileNotFoundError):
            details["validation"] = {"errors": ["投稿包体丢失、摘要变化或未通过当前合同"], "warnings": row["warnings"]}
        return {"submission": details, "revision": state["revision"]}

    def preview(self, filename, raw, *, revision):
        filename, package = checked_upload(filename, raw)
        with self.inbox.lock():
            state = self._expect(revision)
            self._version_conflict(state, package.brief())
            result = self.inbox.save_preview(filename, raw, package, channel="admin")
            return {**result, "revision": state["revision"]}

    def commit(self, token, checksum, *, revision):
        with self.inbox.lock():
            state = self._expect(revision)
            path, preview, raw = self.inbox.load_preview("admin", token, checksum)
            self._version_conflict(state, preview["package"])
            row = self.inbox.save_submission(
                path, preview, raw, submitter={"name": "管理员", "contact": "", "note": ""}, public=False,
            )
            state["submissions"][row["id"]] = row
            self._bump(state)
            self._log("submit", submission_id=row["id"])
            return {"submission": self._submission_summary(row), "revision": state["revision"]}

    def decision(self, ident, *, decision, note, revision):
        if decision not in ("approve", "reject"):
            raise StoreError("invalid_request", "decision 必须是 approve 或 reject")
        note = _text(note, "审核备注", 2000, required=True)
        with self.inbox.lock():
            state = self._expect(revision)
            row = self._submission(state, ident)
            if row["status"] != "pending":
                raise StoreError("decision_conflict", "只有待审核的投稿可以作出决定", 409)
            if decision == "approve":
                raw = self._raw(row)
                validated = inspect_package(raw)
                package = validated.brief()
                pid, version = package["id"], package["version"]
                self._version_conflict(state, package)
                target = self._source(pid, version)
                target.parent.mkdir(mode=0o750, exist_ok=True)
                plain_stat(target.parent, directory=True)
                self._immutable(target, raw, row["sha256"])
                state["packages"].setdefault(pid, {})[version] = {
                    "id": pid, "version": version, "name": package["name"], "primary_kind": package["primary_kind"],
                    "sha256": row["sha256"], "size": len(raw), "source_submission": ident, "status": "approved",
                    "published_at": None, "index_revision": None, "dependencies": validated.manifest.dependencies,
                }
                row.update(status="approved", package_ref={"id": pid, "version": version})
            else:
                row["status"] = "rejected"
            row["review"] = {"decision": decision, "note": note, "reviewed_at": now()}
            self._bump(state)
            self.inbox.set_receipt(row, row["status"])
            self._log(decision, submission_id=ident)
            return {"submission": self._submission_summary(row), "revision": state["revision"]}

    @staticmethod
    def _immutable(path, raw, checksum, *, mode=0o600):
        try:
            before = read_bounded(path, ZIP_MAX)
        except FileNotFoundError:
            atomic_file(path, raw, mode=mode)
        else:
            if digest(before) != checksum:
                raise StoreError("version_conflict", "同名不可变包的摘要不同，拒绝覆盖", 409)

    def _desired(self, state):
        result = []
        for package_id, versions in state["packages"].items():
            if not isinstance(versions, dict):
                raise _state_error()
            for version, row in versions.items():
                if (row.get("status") not in _STATUS or row.get("id") != package_id or row.get("version") != version
                        or not isinstance(row.get("sha256"), str) or not SHA.fullmatch(row["sha256"])):
                    raise _state_error()
                if row["status"] == "published":
                    result.append(row)
        if len(result) > MAX_ENTRIES:
            raise StoreError("index_invalid", "公网索引最多 500 个版本条目")
        return sorted(result, key=lambda row: (row["id"], Version(row["version"])))

    def _render(self, state, stage=None):
        base = read_settings(self.root)["base_url"]
        entries = []
        for row in self._desired(state):
            path = self._source(row["id"], row["version"])
            plain_stat(path.parent, directory=True)
            raw = read_bounded(path, ZIP_MAX)
            if digest(raw) != row["sha256"]:
                raise StoreError("checksum_mismatch", f"{row['id']} {row['version']} 的源包摘要不一致", 409)
            package = inspect_package(raw)
            if (package.manifest.id, package.manifest.version) != (row["id"], row["version"]):
                raise StoreError("manifest_mismatch", "登记版本与包清单不一致", 409)
            entry = package.entry(base, row["published_at"])
            name = public_filename(row["id"], row["version"])
            target = self.public / "packages" / name
            try:
                existing = read_bounded(target, ZIP_MAX)
            except FileNotFoundError:
                if stage is not None:
                    atomic_file(stage / name, raw, mode=0o644)
            else:
                if digest(existing) != row["sha256"]:
                    raise StoreError("version_conflict", "公网不可变包的摘要不同，拒绝覆盖", 409)
            entries.append(entry)
        raw = (dumps({"schema_version": 1, "packages": entries}) + "\n").encode()
        read_index(raw)
        return raw, base, entries

    def check(self):
        return self._render(self._state())[0]

    def _build(self, state):
        finished = now()
        try:
            plain_stat(self.public, directory=True)
            distribution = self.public / "packages"
            plain_stat(distribution, directory=True)
            with tempfile.TemporaryDirectory(prefix="build-", dir=self.inbox.staging) as tmp:
                stage = Path(tmp)
                raw, base, entries = self._render(state, stage)
                atomic_file(stage / INDEX_NAME, raw, mode=0o644)
                for item in stage.iterdir():
                    if item.name != INDEX_NAME:
                        os.replace(item, distribution / item.name)
                sync_directory(distribution)
                os.replace(stage / INDEX_NAME, self.index)
        except (StoreError, OSError, ValueError) as exc:
            previous = state.get("last_build") or {}
            state["last_build"] = {"status": "failed", "at": finished, "last_success": previous.get("last_success"),
                                   "error": _build_failure(exc)}
            self._bump(state)
            self._log("build_failed")
            raise StoreError("build_failed", state["last_build"]["error"], 409) from None
        sync_directory(self.public)
        for row in self._desired(state):
            row["index_revision"] = state["revision"] + 1
            state["submissions"][row["source_submission"]]["status"] = "published"
        state["last_build"] = {"status": "ready", "at": finished, "last_success": finished,
                               "entries": len(entries), "size": len(raw), "sha256": digest(raw), "base_url": base}
        self._bump(state)
        self._sync_receipts(state, entries)
        self._log("build", entries=len(entries))
        return {"index": self.index_status(state), "revision": state["revision"]}

    def build(self, *, revision=None):
        with self.inbox.lock():
            state = self._sync() if revision is None else self._expect(revision)
            return self._build(state)

    def change_publication(self, package_id, version, *, publish, revision):
        with self.inbox.lock():
            state = self._expect(revision)
            row = self._package(state, package_id, version)
            if not publish and row["status"] == "approved":
                raise StoreError("action_conflict", "未发布的版本不能下架", 409)
            status = "published" if publish else "unpublished"
            row["status"] = status
            if publish:
                row["published_at"] = row["published_at"] or now()
            self._bump(state)
            self._log("publish" if publish else "unpublish", package_id=row["id"], version=row["version"])
            return self._build(state)

    def _read_public(self):
        try:
            raw = read_bounded(self.index, INDEX_MAX)
            return raw, read_index(raw)
        except FileNotFoundError:
            return None, []

    def index_status(self, state):
        last_build = state.get("last_build") or {}
        verify = state.get("last_verify")
        try:
            raw, entries = self._read_public()
            actual = {(row["id"], row["version"], row["sha256"]) for row in entries}
            desired = {(row["id"], row["version"], row["sha256"]) for row in self._desired(state)}
            base = read_settings(self.root)["base_url"]
            matching = raw is not None and actual == desired and all(
                entry["package_url"] == f"{base}/packages/{public_filename(entry['id'], entry['version'])}"
                for entry in entries
            )
            return {"status": ("ready" if matching else "stale") if raw is not None else "missing",
                    "entries": len(entries), "size": len(raw or b""), "last_build": last_build, "verify": verify}
        except (OSError, ValueError, StoreError):
            return {"status": "error", "last_build": last_build, "verify": verify}

    def _public_keys(self):
        try:
            _, rows = self._read_public()
            return {(row["id"], row["version"], row["sha256"]) for row in rows}
        except (OSError, ValueError, StoreError):
            return set()

    @staticmethod
    def _version_view(row, keys):
        return {**row, "public": (row["id"], row["version"], row["sha256"]) in keys}

    def list_packages(self):
        state = self.snapshot()
        keys = self._public_keys()
        rows = [self._version_view(row, keys) for versions in state["packages"].values() for row in versions.values()]
        rows.sort(key=lambda row: (row["id"], Version(row["version"])), reverse=True)
        return {"packages": rows, "revision": state["revision"]}

    def package_view(self, state, package_id, version):
        row = self._package(state, package_id, version)
        keys = self._public_keys()
        impact = [{"id": candidate["id"], "version": candidate["version"]}
                  for versions in state["packages"].values() for candidate in versions.values()
                  if row["id"] in candidate["dependencies"] and
                  (candidate["id"], candidate["version"], candidate["sha256"]) in keys]
        return {**self._version_view(row, keys), "dependents": impact}

    def _anomalies(self, state, keys):
        count = 0
        for versions in state["packages"].values():
            for row in versions.values():
                pid, version, checksum = row["id"], row["version"], row["sha256"]
                try:
                    source = self._source(pid, version)
                    plain_stat(source.parent, directory=True)
                    paths = [source]
                    if (pid, version, checksum) in keys:
                        public = self.public / "packages" / public_filename(pid, version)
                        plain_stat(public.parent, directory=True)
                        paths.append(public)
                    if any(plain_stat(path).st_size != row["size"] for path in paths):
                        count += 1
                except (OSError, ValueError):
                    count += 1
        return count

    def overview(self):
        state = self.snapshot()
        index = self.index_status(state)
        pending = [self._submission_summary(row) for row in state["submissions"].values() if row["status"] == "pending"]
        pending.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
        keys = self._public_keys()
        published = sum(1 for versions in state["packages"].values() for row in versions.values()
                        if (row["id"], row["version"], row["sha256"]) in keys)
        return {"revision": state["revision"], "pending": len(pending), "published": published,
                "anomalies": self._anomalies(state, keys),
                "submissions": pending[:30], "index": index, "activity": self.logs()[:10]}

    def save_settings(self, value, *, revision):
        updated = settings(value)
        with self.inbox.lock():
            state = self._expect(revision)
            self._bump(state)
            write_settings(self.root, updated)
            self._log("settings")
            return {"settings": updated, "revision": state["revision"]}

    def save_verify(self, *, revision, result):
        with self.inbox.lock():
            state = self._expect(revision)
            state["last_verify"] = result
            self._bump(state)
            self._log("verify" if result["ok"] else "verify_failed")
            return {**result, "revision": state["revision"]}

    def diagnostics(self):
        state = self.snapshot()
        checks = []
        for name, path in (("私有存储", self.private), ("写入暂存区", self.inbox.staging),
                           ("包存储", self.packages), ("公网上架目录", self.public)):
            try:
                plain_stat(path, directory=True)
                ok = os.access(path, os.R_OK | os.W_OK)
            except (ValueError, OSError):
                ok = False
            checks.append({"name": name, "ok": ok, "detail": "可读写" if ok else "不可读写或不是普通目录"})
        faults = self._anomalies(state, self._public_keys())
        checks.append({"name": "包缓存与分发副本", "ok": faults == 0, "detail": f"{faults} 个缺失或大小异常"})
        checks.append({"name": "跨进程写锁", "ok": True, "detail": "已取得并释放"})
        return {"revision": state["revision"], "checks": checks, "index": self.index_status(state),
                "contract": CONTRACT_VERSION}
