"""Kemo Agent 能力包静态校验与公网索引 v1。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl, urlsplit

import yaml
from jsonschema import SchemaError
from packaging.version import Version

from .archives import (
    EXPANDED_MAX, ZIP_FILES, ZIP_MAX, _SECRET_FILE, _inventory_paths, _json_member, _split_component,
    _targets, archive_path, component_target, unwrap, zip_files,
)
from .domains import AgentError, InvalidRequestError, MessagePluginError, PluginManifestError, validate_component
from .wire import ID, IndexEntry, Manifest, StoreError, digest, dumps, match_index, method_document, model, object_from, questions

INDEX_NAME = "kemo-index.json"
INDEX_MAX = 2 * 1024 * 1024
MAX_ENTRIES = 500
CONTRACT_VERSION = "agent-market-v1-20261209-local"
_LINKS = ("source_url", "readme_url", "issues_url", "privacy_url")
_CREDENTIAL_QUERY = re.compile(r"token|password|secret|credential|(?:api|access)[_-]?key|signature|authorization|^key$", re.I)
_KEY_ARMOR = re.compile(rb"(?m)^-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[ \t\r]*$")


def parse_web_url(url: str, *, https=False, query=False):
    try:
        if (not isinstance(url, str) or not 1 <= len(url) <= 2048
                or not url.isascii() or any(ord(c) < 33 or ord(c) == 127 for c in url) or "\\" in url):
            raise ValueError
        parts = urlsplit(url)
        schemes = {"https"} if https else {"http", "https"}
        if (parts.scheme not in schemes or not parts.hostname or parts.username is not None or "#" in url
                or (parts.port is not None and parts.port != (443 if parts.scheme == "https" else 80))
                or ("?" in url and (not query or any(_CREDENTIAL_QUERY.search(key)
                    for key, _ in parse_qsl(parts.query, max_num_fields=100))))):
            raise ValueError
    except ValueError:
        raise StoreError("invalid_source_url", "需要不含凭据或片段的绝对公网地址；下载地址必须是 HTTPS 且不能带查询参数") from None
    return parts


def public_filename(package_id: str, version: str) -> str:
    return f"{package_id}-{Version(version)}.zip"


def _validate_links(entry: dict, *, package=True) -> None:
    for key in _LINKS:
        if entry.get(key):
            parse_web_url(entry[key], query=True)
    for image in entry.get("images", []):
        parse_web_url(image, query=True)
    avatar = (entry.get("developer") or {}).get("avatar_url")
    if avatar:
        parse_web_url(avatar, query=True)
    if package:
        parse_web_url(entry["package_url"], https=True)


def read_index(raw: bytes) -> list[dict]:
    if len(raw) > INDEX_MAX:
        raise StoreError("index_invalid", "索引超过 2 MiB")
    doc = object_from(raw, "index_invalid")
    if (set(doc) != {"schema_version", "packages"} or type(doc["schema_version"]) is not int
            or doc["schema_version"] != 1 or not isinstance(doc["packages"], list)
            or len(doc["packages"]) > MAX_ENTRIES):
        raise StoreError("index_invalid", "索引必须声明 schema_version=1，最多包含 500 个版本条目")
    entries, seen = [], set()
    for i, row in enumerate(doc["packages"]):
        try:
            entry = model(IndexEntry, row, "index_invalid").model_dump(exclude_none=True)
            _validate_links(entry)
        except StoreError as exc:
            raise StoreError("index_invalid", f"packages.{i}：{exc}") from None
        key = entry["id"], Version(entry["version"])
        if key in seen:
            raise StoreError("index_invalid", "索引包含重复的能力版本")
        seen.add(key)
        entries.append(entry)
    return entries


def _secret_files(files, *, schemas=()) -> None:
    for path, blob in files.items():
        name = path.rsplit("/", 1)[-1]
        if (_KEY_ARMOR.search(blob) or (path not in schemas
                and (_SECRET_FILE.search(name) or Path(name).suffix.casefold() in {".pem", ".key", ".p12", ".pfx"}))):
            raise StoreError("package_invalid", "ZIP 不能包含私钥或凭据文件")


@dataclass(frozen=True)
class Package:
    manifest: Manifest
    checksum: str
    normal: dict
    secret: dict
    targets: dict
    warnings: tuple[str, ...]
    method_text: str | None = None

    def brief(self) -> dict:
        return self.manifest.model_dump(include={"id", "version", "name", "primary_kind"})

    def review(self) -> dict:
        return {
            **self.manifest.model_dump(exclude={"questions_schema", "secret_questions_schema", "secrets", "config_targets",
                                                "install_hooks", "uninstall_hooks", "persistent_paths"}, exclude_none=True),
            "sha256": self.checksum,
            "questions": self.normal,
            "secrets": [{"id": name, "target": item["path"], "key": item["key"]}
                        for name, item in self.targets.items() if item["secret"]],
            "errors": [],
            "warnings": list(self.warnings),
            **({"method_text": self.method_text} if self.method_text is not None else {}),
        }

    def entry(self, base_url: str, published_at: str) -> dict:
        fields = self.manifest.model_dump(include=set(IndexEntry.model_fields), exclude_none=True)
        if not fields["tags"]:
            del fields["tags"]
        name = public_filename(self.manifest.id, self.manifest.version)
        fields.update(
            summary=self.manifest.name,
            sha256=self.checksum,
            package_url=f"{base_url}/packages/{name}",
            published_at=published_at,
            downloads=0,
        )
        return fields


def inspect_package(raw: bytes, *, entry: dict | None = None) -> Package:
    if len(raw) > ZIP_MAX:
        raise StoreError("package_too_large", "ZIP 超过 16 MiB", 413)
    checksum = digest(raw)
    if entry is not None and checksum != entry["sha256"]:
        raise StoreError("checksum_mismatch", "下载字节与索引 SHA-256 不一致", 409)
    files = unwrap(zip_files(raw), "kemo-package.json")
    doc = _json_member(files, "kemo-package.json")
    if type(doc.get("schema_version")) is not int:
        raise StoreError("manifest_mismatch", "包清单必须声明 schema_version=1")
    manifest = model(Manifest, doc, "manifest_mismatch")
    archive_path(manifest.id)
    archive_path(str(Version(manifest.version)))
    _validate_links(manifest.model_dump(exclude_none=True), package=False)
    if entry is not None:
        match_index(entry, manifest)
        if set(entry.get("network_domains", [])) != set(manifest.network_domains):
            raise StoreError("manifest_mismatch", "索引与包内声明的网络域名不一致")
    kinds = {item.kind for item in manifest.components}
    primary = manifest.primary_kind
    if ((primary != "super_workflow" and primary not in kinds)
            or kinds - {primary} != set(manifest.kinds) - {primary}
            or manifest.id in manifest.dependencies):
        raise StoreError("manifest_mismatch", "组件类型、依赖与包声明不一致")

    def schema(name, *, secret):
        return questions(_json_member(files, archive_path(name).as_posix()) if name else None, secret=secret)

    normal = schema(manifest.questions_schema, secret=False)
    secret = schema(manifest.secret_questions_schema, secret=True)
    targets = _targets(manifest, normal, secret)
    _secret_files(files, schemas=(manifest.questions_schema, manifest.secret_questions_schema))
    seen, used, size, count = set(), set(), 0, 0
    method_text = None
    with TemporaryDirectory(prefix="kemo-market-validate-") as tmp:
        for i, component in enumerate(manifest.components):
            try:
                for scope in manifest.supported_scopes:
                    target = component_target(component, manifest, scope)
                source = archive_path(component.source).as_posix()
                if (not source.startswith("components/") or not source.endswith(".zip")
                        or source not in files or target.casefold() in seen):
                    raise StoreError("manifest_mismatch", "须引用 components/ 下的独立组件 ZIP，且安装目标不得重复")
                seen.add(target.casefold())
                used.add(source)
                data = _split_component(
                    zip_files(files[source], max_bytes=EXPANDED_MAX - size, max_files=ZIP_FILES - count),
                    component.kind, component.name,
                )
                _inventory_paths(data, component.kind)
                _secret_files(data)
                if manifest.method:
                    archive_path(manifest.method.document)
                    method_text = method_document(manifest.method, data)
                count += len(data)
                size += sum(map(len, data.values()))
                directory = Path(tmp) / str(i) / component.name
                for name, blob in data.items():
                    path = directory / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(blob)
                validate_component(directory, component.kind, component.scope, user="market-validation")
            except StoreError as exc:
                raise StoreError(exc.code, f"components.{i} ({component.name})：{exc}", exc.status) from None
            except (AgentError, MessagePluginError, PluginManifestError, InvalidRequestError, ValueError,
                    SyntaxError, SchemaError, RecursionError, TypeError, AttributeError) as exc:
                detail = str(exc).replace(str(directory), component.name) if isinstance(exc, InvalidRequestError) else ""
                raise StoreError("manifest_mismatch", f"components.{i} ({component.name})：{detail or '领域清单不符合运行时合同'}") from None
            except FileNotFoundError:
                raise StoreError("manifest_mismatch", f"components.{i} ({component.name})：缺少领域清单或入口文件") from None
            except yaml.YAMLError:
                raise StoreError("manifest_mismatch", f"components.{i} ({component.name})：清单 YAML 无效") from None
    if any(name.startswith("components/") and name.endswith(".zip") and name not in used for name in files):
        raise StoreError("manifest_mismatch", "components/ 中包含未声明的组件 ZIP")
    warnings = ["方法文档只供查看，不会安装或自动执行。" if manifest.method
                else "静态校验不证明包代码安全；请审核权限及来源。"]
    if manifest.dependencies:
        warnings.append("依赖项须由发布者确认同源版本可用。")
    return Package(manifest, checksum, normal, secret, targets, tuple(warnings), method_text)
