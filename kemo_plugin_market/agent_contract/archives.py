"""ZIP 与安装目录的 Agent v1 静态合同。"""

from __future__ import annotations

import io
import re
import stat
import zipfile
import zlib
from pathlib import PurePosixPath

from .domains import InvalidRequestError
from .wire import SCOPES, Component, StoreError, object_from


_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)


_WINDOWS_INVALID_PATH_CHARS = frozenset('<>:"|?*')


def _validated_skill_archive_path(value: str) -> PurePosixPath:
    """Normalize one ZIP member while keeping extraction portable and contained."""

    normalized = str(value or "").replace("\\", "/")
    if not normalized or "\x00" in normalized or normalized.startswith("/"):
        raise InvalidRequestError("技能压缩包包含无效路径")
    pure = PurePosixPath(normalized.rstrip("/"))
    if not pure.parts or pure.is_absolute() or ".." in pure.parts:
        raise InvalidRequestError("技能压缩包包含路径穿越或绝对路径")
    for part in pure.parts:
        if part in {"", ".", ".."}:
            raise InvalidRequestError("技能压缩包包含无效路径片段")
        if part.endswith((" ", ".")) or any(char in _WINDOWS_INVALID_PATH_CHARS for char in part):
            raise InvalidRequestError(f"技能压缩包路径不兼容 Windows：{part}")
        device_name = part.split(".", 1)[0].upper()
        if device_name in _WINDOWS_RESERVED_NAMES:
            raise InvalidRequestError(f"技能压缩包包含 Windows 保留名称：{part}")
    return pure


def _zip_member_kind(info: zipfile.ZipInfo) -> str:
    """Return file/directory and reject links or other special archive entries."""

    unix_mode = (info.external_attr >> 16) & 0xFFFF
    file_type = stat.S_IFMT(unix_mode)
    if file_type == stat.S_IFLNK or (info.external_attr & 0x400):
        raise InvalidRequestError("技能压缩包不能包含符号链接、目录联接或重解析点")
    is_directory = info.is_dir() or file_type == stat.S_IFDIR
    if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
        raise InvalidRequestError("技能压缩包不能包含设备、套接字等特殊文件")
    return "directory" if is_directory else "file"


ZIP_MAX = 16 * 1024 * 1024


EXPANDED_MAX = 64 * 1024 * 1024


ZIP_FILES = 4096


_METADATA = 128 * 1024


_SECRET_FILE = re.compile(r"^(?:secrets?|credentials?|id_rsa|id_ed25519)(?:[._ -]|$)", re.I)


def archive_path(value: str) -> PurePosixPath:
    if (not value or len(value) > 240 or "\\" in value
            or any(not part or part.startswith(".") or part.casefold() in {"__pycache__", "node_modules"}
                   or len(part) > 96 or any(ord(char) < 32 for char in part) for part in value.split("/"))):
        raise StoreError("package_invalid", "包路径无效或包含隐藏文件")
    try:
        return _validated_skill_archive_path(value)
    except InvalidRequestError:
        raise StoreError("package_invalid", "包路径不兼容或越出允许范围") from None


def zip_files(data: bytes, *, max_bytes=EXPANDED_MAX, max_files=ZIP_FILES) -> dict[str, bytes]:
    if len(data) > ZIP_MAX:
        raise StoreError("package_too_large", "ZIP 超过 16 MiB", 413)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > max_files or sum(e.file_size for e in entries) > max_bytes:
                raise StoreError("package_too_large", "ZIP 展开内容超过 64 MiB 或 4096 项", 413)
            files, visited, paths = {}, set(), {}
            for info in entries:
                name = info.orig_filename.removesuffix("/")
                path = archive_path(name)
                if (info.flag_bits & 1 or info.external_attr & 2 or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                        or info.file_size > max(1, info.compress_size) * 250):
                    raise StoreError("package_invalid", "ZIP 包含加密文件、不支持的压缩方式或异常压缩比")
                kind = _zip_member_kind(info)
                for i in range(len(path.parts)):
                    key = "/".join(path.parts[:i + 1])
                    normalized = key.casefold()
                    node = key, kind if i == len(path.parts) - 1 else "directory"
                    if paths.setdefault(normalized, node) != node:
                        raise StoreError("package_invalid", "ZIP 路径含大小写冲突或文件目录冲突")
                if name.casefold() in visited:
                    raise StoreError("package_invalid", "ZIP 包含重复路径")
                visited.add(name.casefold())
                if kind == "file":
                    files[name] = archive.read(info)
            return files
    except (zipfile.BadZipFile, InvalidRequestError, ValueError, OSError, NotImplementedError, RuntimeError, EOFError, zlib.error) as exc:
        if isinstance(exc, StoreError):
            raise
        raise StoreError("package_invalid", "ZIP 损坏、压缩方式不支持或包含特殊文件") from None


def unwrap(files: dict[str, bytes], filename: str) -> dict[str, bytes]:
    if filename in files:
        return files
    roots = {name.split("/", 1)[0] for name in files}
    if len(roots) == 1:
        prefix = next(iter(roots)) + "/"
        if prefix + filename in files:
            return {key.removeprefix(prefix): value for key, value in files.items()}
    raise StoreError("manifest_mismatch", f"ZIP 根目录或唯一外层目录须包含 {filename}")


def _json_member(files, name):
    if name not in files or len(files[name]) > _METADATA:
        raise StoreError("manifest_mismatch", "包内清单文件缺失或超过大小限制")
    return object_from(files[name], "manifest_mismatch")


def tree_root(kind, scope, user):
    return {
        ("knowledge", "user"): f"users/{user}/knowledge/store", ("knowledge", "shared"): "knowledge/share/store",
        ("agent", "user"): f"users/{user}/agents", ("tool", "shared"): "plugins",
        ("skill", "user"): f"users/{user}/user_skills/user_create", ("skill", "shared"): "skills",
        ("sense", "global"): "sense", ("expand", "user"): f"users/{user}/expand",
        ("expand", "shared"): "expand/share", ("message_route", "user"): "message/out",
    }[(kind, scope)]


def component_target(component: Component, package, selected_scope):
    scope, kind = component.scope, component.kind
    allowed = kind != "super_workflow" and scope in SCOPES[kind]
    if not allowed or (package.primary_kind != "super_workflow" and scope != selected_scope):
        raise StoreError("unsupported_scope", "组件类型不支持此作用域")
    # User approval of a narrower install cannot authorize wider components.
    if ("user", "shared", "global").index(scope) > ("user", "shared", "global").index(selected_scope):
        raise StoreError("unsupported_scope", "组合包包含超出所选作用域的组件")
    if kind == "knowledge" and component.name != package.id:
        raise StoreError("manifest_mismatch", "知识库组件名称须为包 ID")
    if component.name in {"register", "configuration", "manifest", "init", "main", "plugins", "out", "global", "share"}:
        raise StoreError("target_conflict", "组件使用了运行时保留名称")
    archive_path(component.target)
    target = f"{tree_root(kind, scope, '{user}')}/{component.name}"
    if component.target != target:
        raise StoreError("target_conflict", "组件目标不符合现有领域安装目录")
    return target


def _split_component(files, kind, name):
    anchor = {"skill": "SKILL.md", "agent": "agent.json", "tool": "plugin.yaml",
              "sense": "module.yaml", "expand": "module.yaml", "message_route": "message.json"}.get(kind)
    if anchor:
        return unwrap(files, anchor)
    prefix = name + "/"
    return {key.removeprefix(prefix): data for key, data in files.items()} if files and all(
        key.startswith(prefix) for key in files
    ) else files


def _inventory_paths(files, kind):
    if not files:
        raise StoreError("manifest_mismatch", "组件 ZIP 为空")
    for name in files:
        path = PurePosixPath(name)
        if kind == "skill" and path.name.casefold() == "skill.md" and name != "SKILL.md":
            raise StoreError("manifest_mismatch", "每个技能组件只能声明一个 SKILL.md")
        if (_SECRET_FILE.search(path.name) or path.name.casefold() in {"_runtime.json", "_last_run.json"}
                or path.suffix.casefold() in {".db", ".sqlite", ".sqlite3", ".key", ".pem", ".pfx", ".p12"}
                or kind != "knowledge" and path.parts[0].casefold() in {"artifacts", "data", "logs", "runtime"}):
            raise StoreError("package_invalid", "组件不能携带密钥、数据库或本机运行数据")


def _targets(package, normal, secret):
    prefix = f"store/data/users/{{user}}/store_data/{package.id}/"
    result = {}
    files, keys = {}, set()
    for is_secret, fields, targets in ((False, normal, package.config_targets), (True, secret, package.secrets)):
        for target in targets:
            name = target.target if is_secret else target.path
            archive_path(name)
            tail = name.removeprefix(prefix)
            if is_secret:
                if not name.startswith(prefix) or not tail.startswith("private/"):
                    raise StoreError("manifest_mismatch", "密钥目标须在包专属的 private/ 目录")
                tail = tail.removeprefix("private/")
            if not name.startswith(prefix) or "/" in tail or not tail.endswith((".yaml", ".yml")):
                raise StoreError("manifest_mismatch", "问卷必须写入包专属目录中的独立 YAML")
            location = name.casefold()
            key = location, target.key
            if (target.id not in fields["properties"] or target.id in result or key in keys
                    or files.setdefault(location, (name, is_secret)) != (name, is_secret)):
                raise StoreError("manifest_mismatch", "问卷字段与写入目标不匹配或冲突")
            result[target.id] = {"path": name, "key": target.key, "secret": is_secret}
            keys.add(key)
    if set(result) != set(normal["properties"]) | set(secret["properties"]) or set(normal["properties"]) & set(secret["properties"]):
        raise StoreError("manifest_mismatch", "每个问卷字段须声明一个独立写入位置")
    for value in package.persistent_paths:
        archive_path(value.rstrip("/"))
        if value.rstrip("/") != prefix.rstrip("/") and not value.startswith(prefix):
            raise StoreError("target_conflict", "保留路径须在包专属数据目录内")
    return result
