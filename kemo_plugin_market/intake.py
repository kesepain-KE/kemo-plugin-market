"""管理员和公网投稿共用的隔离预览、确认与回执。投稿入口不读取审核状态。"""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path

import yaml

from .agent_contract import ZIP_MAX, inspect_package, parse_web_url
from .agent_contract.wire import SHA, StoreError, digest, dumps, object_from, now
from .fs import FileLock, atomic_file, plain_stat, read_bounded, sync_directory

TTL = 600
MAX_PREVIEWS = 64
SUB_ID = re.compile(r"sub-[a-f0-9]{32}")
TOKEN = re.compile(r"[a-f0-9]{64}")
SETTINGS = "market.yaml"
_LIMITS = {"preview_per_hour": 10, "commit_per_hour": 5}
_RECEIPTS = {"pending": "已提交，等待审核", "approved": "审核已通过，等待发布",
             "rejected": "审核未通过", "published": "已发布", "unpublished": "已下架"}


def settings(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) - {"base_url", *_LIMITS}:
        raise StoreError("invalid_settings", "market.yaml 只允许 base_url、preview_per_hour、commit_per_hour")
    url = value.get("base_url")
    parsed = parse_web_url(url, https=True)
    if parsed.path not in {"", "/"}:
        raise StoreError("invalid_settings", "base_url 必须是部署站点的 HTTPS 根地址")
    host = parsed.hostname.rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host.endswith(".localhost"):
            raise StoreError("invalid_settings", "base_url 必须使用公网域名或地址") from None
    else:
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise StoreError("invalid_settings", "base_url 不允许使用非公网 IP")
    result = {"base_url": url.rstrip("/")}
    for key, default in _LIMITS.items():
        limit = value.get(key, default)
        if type(limit) is not int or not 1 <= limit <= 120:
            raise StoreError("invalid_settings", f"{key} 必须是 1 到 120 的整数")
        result[key] = limit
    return result


def read_settings(root: Path) -> dict:
    try:
        return settings(yaml.safe_load(read_bounded(root / SETTINGS, 16 * 1024).decode("utf-8-sig")))
    except FileNotFoundError:
        raise StoreError("invalid_settings", "缺少 market.yaml，请先运行 init 或配置内容根") from None
    except (ValueError, yaml.YAMLError):
        raise StoreError("invalid_settings", "market.yaml 必须是有效的 YAML 配置") from None


def write_settings(root: Path, value: dict) -> None:
    atomic_file(root / SETTINGS, yaml.safe_dump(value, allow_unicode=True, sort_keys=False).encode(), mode=0o640)


def _text(value, name, limit, *, required=False) -> str:
    if not isinstance(value, str):
        raise StoreError("invalid_request", f"{name} 必须是文本")
    value = value.strip()
    if len(value) > limit or any(ord(c) < 32 and c not in "\n\t\r" for c in value) or (required and not value):
        raise StoreError("invalid_request", f"{name} 内容或长度不符合要求（最多 {limit} 字符）")
    return value


def checked_upload(filename, raw):
    filename = _text(filename, "文件名", 180, required=True)
    if (not filename.lower().endswith(".zip") or "/" in filename or "\\" in filename
            or any(ord(c) < 32 for c in filename)):
        raise StoreError("invalid_request", "请选择 ZIP 文件")
    return filename, inspect_package(raw)


def _json(path, *, limit=64 * 1024):
    return object_from(read_bounded(path, limit), "state_invalid")


class Inbox:
    def __init__(self, root: Path):
        self.root = root.absolute()
        self.private = self.root / "private"
        self.staging = self.private / "staging"
        self.submissions = self.private / "submissions"

    def lock(self):
        return FileLock(self.private / "market.lock")

    def prepare(self):
        for folder in (self.root, self.private, self.staging, self.submissions):
            folder.mkdir(mode=0o750, exist_ok=True)
            plain_stat(folder, directory=True)
        for kind in ("admin", "submit"):
            folder = self.staging / kind
            folder.mkdir(mode=0o750, exist_ok=True)
            plain_stat(folder, directory=True)

    def check_submit_layout(self):
        for folder in (self.root, self.private, self.staging, self.submissions, self.staging / "submit"):
            plain_stat(folder, directory=True)

    def submission_dir(self, ident):
        if not isinstance(ident, str) or not SUB_ID.fullmatch(ident):
            raise StoreError("not_found", "投稿不存在", 404)
        return self.submissions / ident

    def _preview_dir(self, channel, token):
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            raise StoreError("preview_expired", "预览不存在或已失效，请重新上传", 409)
        return self.staging / channel / token

    def preview(self, filename, raw, *, channel):
        filename, package = checked_upload(filename, raw)
        with self.lock():
            return self.save_preview(filename, raw, package, channel=channel)

    def save_preview(self, filename, raw, package, *, channel):
        folder = self.staging / channel
        stamp = time.time()
        count = 0
        for path in folder.iterdir():
            if TOKEN.fullmatch(path.name):
                if plain_stat(path, directory=True).st_mtime <= stamp - TTL:
                    shutil.rmtree(path)
                else:
                    count += 1
        if count >= MAX_PREVIEWS:
            raise StoreError("preview_capacity", "等待确认的预览太多，请稍后再试", 503)
        token = secrets.token_hex(32)
        record = {"filename": filename, "sha256": package.checksum, "package": package.brief(),
                  "warnings": list(package.warnings), "expires": stamp + TTL}
        with tempfile.TemporaryDirectory(prefix="upload-", dir=folder) as tmp:
            path = Path(tmp) / "ready"
            path.mkdir(mode=0o750)
            atomic_file(path / "package.zip", raw)
            atomic_file(path / "upload.json", dumps(record).encode())
            target = self._preview_dir(channel, token)
            os.replace(path, target)
            sync_directory(folder)
        return {"token": token, "expires_in": TTL, "package": package.review(), "sha256": package.checksum,
                "errors": [], "warnings": list(package.warnings)}

    def load_preview(self, channel, token, checksum):
        path = self._preview_dir(channel, token)
        try:
            plain_stat(path, directory=True)
            record = _json(path / "upload.json")
            if record["expires"] <= time.time():
                raise StoreError("preview_expired", "预览已失效，请重新上传", 409)
            if not isinstance(checksum, str) or not SHA.fullmatch(checksum) or checksum != record["sha256"]:
                raise StoreError("checksum_mismatch", "确认摘要与预览不一致", 409)
            raw = read_bounded(path / "package.zip", ZIP_MAX)
        except FileNotFoundError:
            raise StoreError("preview_expired", "预览不存在或已失效，请重新上传", 409) from None
        if digest(raw) != checksum:
            raise StoreError("checksum_mismatch", "暂存包体已改变，请重新上传", 409)
        return path, record, raw

    def save_submission(self, path, preview, raw, *, submitter, public):
        ident = "sub-" + secrets.token_hex(16)
        submitted = {
            "id": ident, "created_at": now(), "submitter": submitter, "filename": preview["filename"],
            "sha256": preview["sha256"], "package": preview["package"], "warnings": preview["warnings"],
            "status": "pending", "review": None, "package_ref": None, "public_receipt": public,
        }
        with tempfile.TemporaryDirectory(prefix="submission-", dir=self.staging) as tmp:
            ready = Path(tmp) / "ready"
            ready.mkdir(mode=0o750)
            atomic_file(ready / "package.zip", raw)
            atomic_file(ready / "submission.json", dumps(submitted).encode())
            if public:
                self._receipt_file(ready, "pending")
            (path / "upload.json").unlink()
            sync_directory(path)
            os.replace(ready, self.submission_dir(ident))
            sync_directory(self.submissions)
        shutil.rmtree(path)
        return submitted

    def commit(self, token, checksum, *, name, contact, note):
        submitter = {"name": _text(name, "昵称", 120, required=True),
                     "contact": _text(contact, "联系方式", 254, required=True),
                     "note": _text(note, "说明", 2000, required=True)}
        with self.lock():
            path, preview, raw = self.load_preview("submit", token, checksum)
            row = self.save_submission(path, preview, raw, submitter=submitter, public=True)
            return {"receipt_id": row["id"], **self._receipt("pending")}

    @staticmethod
    def _receipt(status):
        return {"status": status, "message": _RECEIPTS[status]}

    def _receipt_file(self, directory, status):
        atomic_file(directory / "receipt.json", dumps(self._receipt(status)).encode())

    def set_receipt(self, row, status):
        if row["public_receipt"]:
            self._receipt_file(self.submission_dir(row["id"]), status)

    def receipt(self, ident):
        folder = self.submission_dir(ident)
        try:
            plain_stat(folder, directory=True)
            value = _json(folder / "receipt.json")
        except FileNotFoundError:
            raise StoreError("not_found", "回执不存在", 404) from None
        return self._receipt(value["status"])
