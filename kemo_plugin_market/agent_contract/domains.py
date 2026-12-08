"""组件领域静态清单解析器，裁剪自 Agent 源码（不带运行器、注册与 Web 服务）。"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal, NoReturn

import yaml
from jsonschema import Draft202012Validator, SchemaError

from .wire import dumps, object_from


class InvalidRequestError(ValueError):
    pass


_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)$")


_ATX_HEADING_RE = re.compile(
    r"^ {0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$"
)


@dataclass(frozen=True, slots=True)
class MarkdownHeading:
    line: int
    level: int
    text: str


@dataclass(frozen=True, slots=True)
class MarkdownFence:
    start_line: int
    end_line: int
    info: str
    content: str
    closed: bool


@dataclass(frozen=True, slots=True)
class MarkdownStructure:
    headings: tuple[MarkdownHeading, ...]
    fences: tuple[MarkdownFence, ...]
    code_lines: frozenset[int]


def scan_markdown_structure(text: str) -> MarkdownStructure:
    """Return real headings/fences while ignoring fenced and indented code.

    Line numbers are zero-based so callers can slice ``str.splitlines()``
    without conversions.  This is intentionally a bounded structural scanner,
    not a renderer; it implements only the Markdown pieces used by SKILL.md.
    """

    lines = text.splitlines()
    headings: list[MarkdownHeading] = []
    fences: list[MarkdownFence] = []
    code_lines: set[int] = set()
    fence_marker = ""
    fence_length = 0
    fence_info = ""
    fence_start = -1
    fence_content: list[str] = []
    html_comment = False

    for index, line in enumerate(lines):
        if fence_marker:
            code_lines.add(index)
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)
            if (
                indent <= 3
                and stripped.startswith(fence_marker * fence_length)
                and not stripped.rstrip().strip(fence_marker)
            ):
                fences.append(
                    MarkdownFence(
                        start_line=fence_start,
                        end_line=index,
                        info=fence_info,
                        content="\n".join(fence_content),
                        closed=True,
                    )
                )
                fence_marker = ""
                fence_content = []
            else:
                fence_content.append(line)
            continue

        if html_comment:
            code_lines.add(index)
            if "-->" in line:
                html_comment = False
            continue

        if line.startswith("\t") or line.startswith("    "):
            code_lines.add(index)
            continue

        stripped = line.lstrip(" ")
        if len(line) - len(stripped) <= 3 and stripped.startswith("<!--"):
            code_lines.add(index)
            if "-->" not in stripped[4:]:
                html_comment = True
            continue

        opened = _FENCE_OPEN_RE.fullmatch(line)
        if opened:
            marker = opened.group(1)
            if marker[0] == "`" and "`" in opened.group(2):
                continue
            fence_marker = marker[0]
            fence_length = len(marker)
            fence_info = opened.group(2).strip()
            fence_start = index
            fence_content = []
            code_lines.add(index)
            continue

        matched = _ATX_HEADING_RE.fullmatch(line)
        if matched:
            title = matched.group(2).strip()
            if title:
                headings.append(
                    MarkdownHeading(index, len(matched.group(1)), title)
                )

    if fence_marker:
        fences.append(
            MarkdownFence(
                start_line=fence_start,
                end_line=len(lines),
                info=fence_info,
                content="\n".join(fence_content),
                closed=False,
            )
        )

    return MarkdownStructure(
        headings=tuple(headings),
        fences=tuple(fences),
        code_lines=frozenset(code_lines),
    )


TOOL_TIMEOUT_POLICIES = frozenset({"argument_or_default", "agent_runtime", "submission"})


class PluginManifestError(RuntimeError):
    pass


def _validate_plugin_tool(raw: dict[str, Any], path: Path, title: str) -> None:
    required = ("name", "description", "input_schema", "version", "enabled", "entrypoint")
    missing = [name for name in required if name not in raw]
    if missing:
        raise PluginManifestError(f"插件工具定义缺少字段 {', '.join(missing)}：{path}")
    directory_name = path.parent.name
    if title != directory_name or raw.get("name") != directory_name:
        raise PluginManifestError(f"插件标题、工具名与目录名必须一致：{path}")
    if not isinstance(raw["description"], str) or not raw["description"].strip():
        raise PluginManifestError(f"插件 description 必须是非空字符串：{path}")
    schema = raw["input_schema"]
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise PluginManifestError(f"插件 input_schema 必须是 object JSON Schema：{path}")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise PluginManifestError(
            f"插件 input_schema 无效；null 类型需写成字符串 'null'：{path}（{exc.message}）"
        ) from exc
    if raw.get("origin", "builtin") not in ("builtin", "user"):
        raise PluginManifestError(f"插件 origin 必须是 builtin 或 user：{path}")
    if not isinstance(raw["version"], str) or not raw["version"].strip():
        raise PluginManifestError(f"插件 version 必须是非空字符串：{path}")
    if not isinstance(raw["enabled"], bool):
        raise PluginManifestError(f"插件 enabled 必须是布尔值：{path}")
    if "strict" in raw and not isinstance(raw["strict"], bool):
        raise PluginManifestError(f"插件 strict 必须是布尔值：{path}")
    permission = raw.get("permission", "write")
    if not isinstance(permission, str) or permission not in {
        "read", "write", "delete", "external"
    }:
        raise PluginManifestError(
            f"插件 permission 必须是 read、write、delete 或 external：{path}"
        )
    timeout_policy = raw.get("timeout_policy", "argument_or_default")
    if not isinstance(timeout_policy, str) or timeout_policy not in TOOL_TIMEOUT_POLICIES:
        raise PluginManifestError(
            f"插件 timeout_policy 必须是 {', '.join(sorted(TOOL_TIMEOUT_POLICIES))}：{path}"
        )
    execution_mode = raw.get("execution_mode", "process")
    if execution_mode not in {"process", "thread"}:
        raise PluginManifestError(
            f"插件 execution_mode 必须是 process 或 thread：{path}"
        )
    timeout_grace = raw.get("timeout_grace_seconds", 0)
    if (
        isinstance(timeout_grace, bool)
        or not isinstance(timeout_grace, (int, float))
        or timeout_grace < 0
        or timeout_grace > 30
    ):
        raise PluginManifestError(
            f"插件 timeout_grace_seconds 必须是 0..30 秒的数字：{path}"
        )
    entrypoint = raw["entrypoint"]
    if not isinstance(entrypoint, str):
        raise PluginManifestError(f"插件 entrypoint 必须是字符串：{path}")
    file_name, separator, function_name = entrypoint.partition(":")
    if not separator or not file_name or not function_name:
        raise PluginManifestError(f"插件 entrypoint 无效：{path}")
    entry_path = Path(file_name)
    if entry_path.is_absolute() or ".." in entry_path.parts:
        raise PluginManifestError(f"插件 entrypoint 不得跳出插件目录：{path}")
    try:
        (path.parent / entry_path).resolve().relative_to(path.parent.resolve())
    except ValueError as exc:
        raise PluginManifestError(f"插件 entrypoint 不得跳出插件目录：{path}") from exc


AGENT_SCHEMA_VERSION = 2


_LEGACY_SCHEMA_VERSION = 1


_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


_EXECUTIONS = {"sync", "background_serial"}


_WRITE_POLICIES = {"none", "derived_cache", "user_memory", "user_task"}


_EXPOSURES = {"internal", "tool"}


_PLUGIN_PERMISSIONS = {"read", "write", "delete", "external"}


_COMPACT_MANIFEST_FIELDS = {"name", "version", "description", "trigger"}


_LOOSE_OBJECT_SCHEMA = {"type": "object", "additionalProperties": True}


class AgentError(RuntimeError):
    pass


class AgentManifestError(AgentError):
    pass


def _string_list(value: Any, *, field: str, path: Path) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise AgentManifestError(f"{field} 必须是非空字符串数组：{path}")
    return tuple(item.strip() for item in value)


@dataclass(frozen=True, slots=True)
class AgentCapabilities:
    exposure: Literal["internal", "tool"] = "internal"
    allowed_callers: tuple[str, ...] = ()
    plugin_tools: tuple[str, ...] = ()
    plugin_permissions: tuple[str, ...] = ("read", "write", "delete", "external")
    max_tool_iterations: int = 0
    shared_skills: tuple[str, ...] = ()
    user_skills: tuple[str, ...] = ()
    global_expand: tuple[str, ...] = ()
    shared_expand: tuple[str, ...] = ()
    user_expand: tuple[str, ...] = ()
    knowledge_scopes: tuple[str, ...] = ()
    knowledge_body_access: str = "none"
    inherit_main_history: bool = False
    inherit_current_request: bool = False


@dataclass(frozen=True, slots=True)
class AgentDefinition:
    name: str
    version: str
    description: str
    enabled: bool
    instruction_file: str
    instruction: str
    executor: str
    model_profile: str
    timeout: float
    execution: str
    write_policy: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    capabilities: AgentCapabilities
    source: Literal["builtin", "user"]
    directory: Path
    manifest_path: Path
    config_path: Path | None
    trigger_file: str = ""
    trigger_content: str = ""
    trigger_registration: str = ""


def _object_schema(value: Any, *, field: str, path: Path) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("type") != "object":
        raise AgentManifestError(f"{field} 必须是 object JSON Schema：{path}")
    return value


def _load_package_schemas(directory: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load optional strict I/O schemas without expanding the compact manifest."""

    path = directory / "schema.json"
    if not path.is_file():
        return dict(_LOOSE_OBJECT_SCHEMA), dict(_LOOSE_OBJECT_SCHEMA)
    raw = _agent_json(path, label="子代理输入输出 Schema")
    allowed = {"input_schema", "output_schema"}
    missing = sorted(allowed - set(raw))
    unknown = sorted(set(raw) - allowed)
    if missing:
        raise AgentManifestError(f"子代理 Schema 缺少字段 {', '.join(missing)}：{path}")
    if unknown:
        raise AgentManifestError(f"子代理 Schema 包含未知字段 {', '.join(unknown)}：{path}")
    return (
        _object_schema(raw["input_schema"], field="input_schema", path=path),
        _object_schema(raw["output_schema"], field="output_schema", path=path),
    )


def _agent_json(path: Path, *, label: str) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text("utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AgentManifestError(f"{label}不可读：{path}（{exc}）") from exc
    if not isinstance(raw, dict):
        raise AgentManifestError(f"{label}必须是 JSON 对象：{path}")
    return raw


def _allow_list(container: Any, key: str, *, field: str, path: Path) -> tuple[str, ...]:
    if container is None:
        return ()
    if not isinstance(container, dict):
        raise AgentManifestError(f"{field} 必须是对象：{path}")
    value = container.get(key, [])
    return _string_list(value, field=f"{field}.{key}", path=path)


def _plugin_permissions(container: Any, *, path: Path) -> tuple[str, ...]:
    if container is None:
        return tuple(sorted(_PLUGIN_PERMISSIONS))
    if not isinstance(container, list) or any(
        not isinstance(item, str) or item not in _PLUGIN_PERMISSIONS
        for item in container
    ):
        raise AgentManifestError(
            "tools.plugins.permissions 必须是 read、write、delete、external 的数组："
            f"{path}"
        )
    if len(set(container)) != len(container):
        raise AgentManifestError(
            f"tools.plugins.permissions 不得包含重复权限：{path}"
        )
    return tuple(dict.fromkeys(container))


def _load_max_tool_iterations(tools: dict[str, Any], *, path: Path) -> int:
    value = tools.get("max_iterations", 0)
    if type(value) is not int or value < 0:
        raise AgentManifestError(f"tools.max_iterations 必须是非负整数：{path}")
    return value


def _load_legacy_capabilities(path: Path | None, *, legacy: bool) -> AgentCapabilities:
    if path is None:
        return AgentCapabilities()
    raw = _agent_json(path, label="子代理能力配置")
    if raw.get("schema_version") != 1:
        raise AgentManifestError(f"agent-config schema_version 必须为 1：{path}")
    exposure_raw = raw.get("exposure") or {}
    if not isinstance(exposure_raw, dict):
        raise AgentManifestError(f"exposure 必须是对象：{path}")
    exposure = str(exposure_raw.get("mode") or "internal").strip()
    if exposure not in _EXPOSURES:
        raise AgentManifestError(f"exposure.mode 必须是 {_EXPOSURES} 之一：{path}")
    callers = _string_list(
        exposure_raw.get("allowed_callers", []),
        field="exposure.allowed_callers",
        path=path,
    )
    tools_raw = raw.get("tools") or {}
    if not isinstance(tools_raw, dict):
        raise AgentManifestError(f"tools 必须是对象：{path}")
    plugins_raw = tools_raw.get("plugins") or {}
    plugin_tools = _allow_list(plugins_raw, "allow", field="tools.plugins", path=path)
    plugin_permissions = _plugin_permissions(plugins_raw.get("permissions"), path=path)
    max_iterations = _load_max_tool_iterations(tools_raw, path=path)
    prompt_raw = raw.get("prompt_sources") or {}
    if not isinstance(prompt_raw, dict):
        raise AgentManifestError(f"prompt_sources 必须是对象：{path}")
    skills = prompt_raw.get("skills") or {}
    expand = prompt_raw.get("expand") or {}
    knowledge = raw.get("knowledge") or {}
    if not isinstance(knowledge, dict):
        raise AgentManifestError(f"knowledge 必须是对象：{path}")
    scopes = _string_list(knowledge.get("scopes", []), field="knowledge.scopes", path=path)
    invalid_scopes = sorted(set(scopes) - {"global", "shared", "user"})
    if invalid_scopes:
        raise AgentManifestError(f"knowledge.scopes 包含未知范围：{', '.join(invalid_scopes)}")
    context = raw.get("context") or {}
    if not isinstance(context, dict):
        raise AgentManifestError(f"context 必须是对象：{path}")
    inherit_history = context.get("inherit_main_history", False)
    inherit_request = context.get("inherit_current_request", False)
    if not isinstance(inherit_history, bool) or not isinstance(inherit_request, bool):
        raise AgentManifestError(f"context 继承开关必须是布尔值：{path}")
    _allow_list(skills, "user", field="prompt_sources.skills", path=path)
    return AgentCapabilities(
        exposure="internal" if exposure == "internal" else "tool",
        allowed_callers=callers,
        plugin_tools=plugin_tools,
        plugin_permissions=plugin_permissions,
        max_tool_iterations=max_iterations,
        shared_skills=_allow_list(skills, "shared", field="prompt_sources.skills", path=path),
        # Legacy user-skill declarations were never injected; retain that boundary.
        user_skills=(),
        global_expand=_allow_list(expand, "global", field="prompt_sources.expand", path=path),
        shared_expand=_allow_list(expand, "shared", field="prompt_sources.expand", path=path),
        user_expand=_allow_list(expand, "user", field="prompt_sources.expand", path=path),
        knowledge_scopes=scopes,
        knowledge_body_access="none",
        inherit_main_history=inherit_history,
        inherit_current_request=inherit_request,
    )


def _load_capabilities(path: Path) -> AgentCapabilities:
    raw = _agent_json(path, label="子代理能力配置")
    if raw.get("schema_version") != 1:
        raise AgentManifestError(f"agent-config schema_version 必须为 1：{path}")
    internal_mode = raw.get("internal_mode", True)
    global_knowledge = raw.get("global_knowledge", False)
    shared_knowledge = raw.get("shared_knowledge", False)
    user_knowledge = raw.get("user_knowledge", False)
    inherit_main_history = raw.get("inherit_main_history", False)
    boolean_fields = {
        "internal_mode": internal_mode,
        "global_knowledge": global_knowledge,
        "shared_knowledge": shared_knowledge,
        "user_knowledge": user_knowledge,
        "inherit_main_history": inherit_main_history,
    }
    invalid_booleans = [name for name, value in boolean_fields.items() if not isinstance(value, bool)]
    if invalid_booleans:
        raise AgentManifestError(
            f"{', '.join(invalid_booleans)} 必须是布尔值：{path}"
        )
    callers = _string_list(
        raw.get("allowed_callers", []),
        field="allowed_callers",
        path=path,
    )
    tools_raw = raw.get("tools") or {}
    if not isinstance(tools_raw, dict):
        raise AgentManifestError(f"tools 必须是对象：{path}")
    plugin_tools = _allow_list(
        tools_raw.get("plugins"),
        "allow",
        field="tools.plugins",
        path=path,
    )
    shared_skills = _allow_list(
        tools_raw.get("shared_skills"),
        "allow",
        field="tools.shared_skills",
        path=path,
    )
    plugin_permissions = _plugin_permissions(
        (tools_raw.get("plugins") or {}).get("permissions")
        if isinstance(tools_raw.get("plugins") or {}, dict) else None,
        path=path,
    )
    user_skills = _allow_list(
        tools_raw.get("user_skills"),
        "allow",
        field="tools.user_skills",
        path=path,
    )
    max_iterations = _load_max_tool_iterations(tools_raw, path=path)
    scopes = tuple(
        scope
        for scope, enabled in (
            ("global", global_knowledge),
            ("shared", shared_knowledge),
            ("user", user_knowledge),
        )
        if enabled
    )
    return AgentCapabilities(
        exposure="internal" if internal_mode else "tool",
        allowed_callers=callers,
        plugin_tools=plugin_tools,
        plugin_permissions=plugin_permissions,
        max_tool_iterations=max_iterations,
        shared_skills=shared_skills,
        user_skills=user_skills,
        global_expand=(),
        shared_expand=(),
        user_expand=(),
        knowledge_scopes=scopes,
        knowledge_body_access="none",
        inherit_main_history=inherit_main_history,
        inherit_current_request=inherit_main_history,
    )


def _same_directory_file(value: Any, *, field: str, path: Path) -> str:
    name = str(value or "").strip()
    if not name or Path(name).name != name:
        raise AgentManifestError(f"{field} 必须是清单同目录文件名：{path}")
    return name


def _read_required_package_text(path: Path, *, label: str) -> str:
    try:
        content = path.read_text("utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise AgentManifestError(f"{label}不可读：{path}（{exc}）") from exc
    if not content:
        raise AgentManifestError(f"{label}为空：{path}")
    return content


def _trigger_registration(content: str, *, path: Path) -> str:
    lines = content.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if line.strip() == "# 注册信息":
            start = index + 1
            break
    if start is None:
        raise AgentManifestError(f"trigger.md 缺少 '# 注册信息'：{path}")
    selected: list[str] = []
    for line in lines[start:]:
        if line.startswith("# "):
            break
        selected.append(line)
    registration = "\n".join(selected).strip()
    if not registration:
        raise AgentManifestError(f"trigger.md 注册信息为空：{path}")
    return registration


def _validate_executor(
    directory: Path,
    executor: str,
    *,
    source: Literal["builtin", "user"],
    manifest_path: Path,
) -> None:
    if executor == "builtin:llm":
        return
    file_name, separator, function_name = executor.partition(":")
    if (
        not separator
        or not file_name
        or not function_name
        or Path(file_name).name != file_name
    ):
        raise AgentManifestError(f"executor 必须是同目录 file.py:function：{manifest_path}")
    executor_path = (directory / file_name).resolve()
    try:
        executor_path.relative_to(directory.resolve())
    except ValueError as exc:
        raise AgentManifestError(f"executor 不得跳出子代理目录：{manifest_path}") from exc
    if not executor_path.is_file():
        raise AgentManifestError(f"executor 文件不存在：{executor_path}")


def _load_compact_manifest(
    path: Path,
    *,
    source: Literal["builtin", "user"],
    root: Path,
) -> AgentDefinition:
    raw = _agent_json(path, label="子代理清单")
    missing = sorted(_COMPACT_MANIFEST_FIELDS - set(raw))
    unknown = sorted(set(raw) - _COMPACT_MANIFEST_FIELDS)
    if missing:
        raise AgentManifestError(f"子代理清单缺少字段 {', '.join(missing)}：{path}")
    if unknown:
        raise AgentManifestError(f"精简子代理清单包含未知字段 {', '.join(unknown)}：{path}")
    name = str(raw["name"]).strip()
    if not _NAME_RE.fullmatch(name):
        raise AgentManifestError(f"子代理名称无效：{name!r}（{path}）")
    if name != path.parent.name:
        raise AgentManifestError(f"子代理名称必须与目录名一致：{name!r} != {path.parent.name!r}")
    version = str(raw["version"]).strip()
    description = str(raw["description"]).strip()
    if not version or not description:
        raise AgentManifestError(f"version 和 description 必须是非空字符串：{path}")
    trigger_file = _same_directory_file(raw["trigger"], field="trigger", path=path)
    trigger_path = path.parent / trigger_file
    trigger_content = _read_required_package_text(trigger_path, label="子代理 trigger")
    registration = _trigger_registration(trigger_content, path=trigger_path)
    instruction_path = path.parent / "AGENT.md"
    instruction = _read_required_package_text(instruction_path, label="子代理指令")
    config_path = path.parent / "agent-config.json"
    if not config_path.is_file():
        raise AgentManifestError(f"子代理能力配置不存在：{config_path}")
    executor_path = path.parent / "executor.py"
    executor = "executor.py:execute" if executor_path.is_file() else "builtin:llm"
    _validate_executor(path.parent, executor, source=source, manifest_path=path)
    execution = "sync"
    write_policy = "derived_cache"
    model_profile = "default"
    input_schema, output_schema = _load_package_schemas(path.parent)
    return AgentDefinition(
        name=name,
        version=version,
        description=description,
        enabled=True,
        instruction_file="AGENT.md",
        instruction=instruction,
        executor=executor,
        model_profile=model_profile,
        timeout=600.0,
        execution=execution,
        write_policy=write_policy,
        input_schema=input_schema,
        output_schema=output_schema,
        capabilities=_load_capabilities(config_path),
        source=source,
        directory=path.parent,
        manifest_path=path,
        config_path=config_path,
        trigger_file=trigger_file,
        trigger_content=trigger_content,
        trigger_registration=registration,
    )


def _load_legacy_manifest(path: Path, *, source: Literal["builtin", "user"], root: Path) -> AgentDefinition:
    raw = _agent_json(path, label="子代理清单")
    schema_version = raw.get("schema_version")
    if schema_version not in {AGENT_SCHEMA_VERSION, _LEGACY_SCHEMA_VERSION}:
        raise AgentManifestError(f"不支持的子代理 schema_version={schema_version!r}：{path}")
    legacy = schema_version == _LEGACY_SCHEMA_VERSION
    required = (
        "name",
        "version",
        "description",
        "enabled",
        "instruction",
        "model_profile",
        "timeout",
        "execution",
        "write_policy",
        "input_schema",
        "output_schema",
    )
    missing = [name for name in required if name not in raw]
    if missing:
        raise AgentManifestError(f"子代理清单缺少字段 {', '.join(missing)}：{path}")
    name = str(raw["name"]).strip()
    if not _NAME_RE.fullmatch(name):
        raise AgentManifestError(f"子代理名称无效：{name!r}（{path}）")
    if name != path.parent.name:
        raise AgentManifestError(f"子代理名称必须与目录名一致：{name!r} != {path.parent.name!r}")
    if not isinstance(raw["enabled"], bool):
        raise AgentManifestError(f"enabled 必须是布尔值：{path}")
    instruction_file = str(raw["instruction"]).strip()
    if not instruction_file or Path(instruction_file).name != instruction_file:
        raise AgentManifestError(f"instruction 必须是清单同目录文件名：{path}")
    instruction_path = path.parent / instruction_file
    try:
        instruction = instruction_path.read_text("utf-8-sig").strip()
    except OSError as exc:
        raise AgentManifestError(f"子代理指令不可读：{instruction_path}（{exc}）") from exc
    if not instruction:
        raise AgentManifestError(f"子代理指令为空：{instruction_path}")
    execution = str(raw["execution"]).strip()
    if execution not in _EXECUTIONS:
        raise AgentManifestError(f"execution 必须是 {_EXECUTIONS} 之一：{path}")
    write_policy = str(raw["write_policy"]).strip()
    if write_policy not in _WRITE_POLICIES:
        raise AgentManifestError(f"write_policy 必须是 {_WRITE_POLICIES} 之一：{path}")
    try:
        timeout = float(raw["timeout"])
    except (TypeError, ValueError) as exc:
        raise AgentManifestError(f"timeout 必须是正数：{path}") from exc
    if timeout <= 0:
        raise AgentManifestError(f"timeout 必须是正数：{path}")
    executor = str(raw.get("executor") or "builtin:llm").strip()
    config_file = str(raw.get("config") or "agent-config.json").strip()
    config_path: Path | None = None
    if not legacy:
        if Path(config_file).name != config_file:
            raise AgentManifestError(f"config 必须是清单同目录文件名：{path}")
        config_path = path.parent / config_file
        if not config_path.is_file():
            raise AgentManifestError(f"子代理能力配置不存在：{config_path}")
    if source == "user" and legacy:
        raise AgentManifestError(f"用户子代理只支持 schema_version=2：{path}")
    _validate_executor(path.parent, executor, source=source, manifest_path=path)
    capabilities = _load_legacy_capabilities(config_path, legacy=legacy)
    return AgentDefinition(
        name=name,
        version=str(raw["version"]).strip(),
        description=str(raw["description"]).strip(),
        enabled=raw["enabled"],
        instruction_file=instruction_file,
        instruction=instruction,
        executor=executor,
        model_profile=str(raw["model_profile"]).strip() or "default",
        timeout=timeout,
        execution=execution,
        write_policy=write_policy,
        input_schema=_object_schema(raw["input_schema"], field="input_schema", path=path),
        output_schema=_object_schema(raw["output_schema"], field="output_schema", path=path),
        capabilities=capabilities,
        source=source,
        directory=path.parent,
        manifest_path=path,
        config_path=config_path,
    )


def _load_manifest(
    path: Path,
    *,
    source: Literal["builtin", "user"],
    root: Path,
) -> AgentDefinition:
    raw = _agent_json(path, label="子代理清单")
    if raw.get("schema_version") is None:
        return _load_compact_manifest(path, source=source, root=root)
    return _load_legacy_manifest(path, source=source, root=root)


Reason = Literal[
    "missing_manifest", "unreadable", "not_object", "unknown_field",
    "missing_field", "bad_type", "bad_enum", "bad_suffix", "path_escape",
    "file_missing", "kind_mismatch", "read_failed", "budget_exceeded",
]


@dataclass(frozen=True, slots=True)
class ModuleError:
    reason: Reason
    field: str | None
    detail: str

    def __str__(self) -> str:
        return self.detail


class ModuleSpecError(ValueError):
    def __init__(self, error: ModuleError) -> None:
        self.error = error
        super().__init__(f"{error.reason}:{error.field or '-'}:{error.detail}")


ModuleKind = Literal["sense", "expand"]


@dataclass(frozen=True, slots=True)
class ModuleSpec:
    kind: ModuleKind
    key: str
    scope: str
    name: str
    explain: str
    health: str
    recent_update: str | None
    module_dir: Path
    update_script: Path
    input_open: bool
    input_file: Path | None
    control_open: bool
    control_script: Path | None
    control_entry: Path | None
    ui_workspace: Path | None = None
    ui_action_entry: Path | None = None


def module_path(root: Path, relative: Any, *, file: bool = True) -> Path:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ValueError("模块路径必须是非空的相对 POSIX 路径")
    parts = relative.split("/")
    if (
        PurePosixPath(relative).is_absolute()
        or PureWindowsPath(relative).drive
        or any(part in {"", ".", ".."} or ":" in part or "\x00" in part for part in parts)
    ):
        raise ValueError("模块路径不能包含绝对路径或路径穿越")
    current = root
    for part in parts:
        current /= part
        if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
            raise ValueError("模块路径不能经过符号链接或目录联接")
    current.resolve().relative_to(root.resolve())
    if file and not current.is_file():
        raise ValueError(f"模块文件不存在：{relative}")
    return current


_MANIFEST = "module.yaml"


_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


_FIELDS = {
    "kind",
    "name",
    "explain",
    "recent_update",
    "health",
    "update_script",
    "input_open",
    "input_file",
    "control_open",
    "control_script",
    "control_entry",
    "ui",
}


_REQUIRED = {
    "kind",
    "name",
    "explain",
    "health",
    "update_script",
    "input_open",
    "control_open",
}


class _UniqueKeyLoader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # pyright: ignore[reportGeneralTypeIssues]
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        self.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise yaml.constructor.ConstructorError(
                    "while constructing a module manifest",
                    node.start_mark,
                    "mapping keys must be unique strings",
                    key_node.start_mark,
                )
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def _fail(reason: Reason, detail: str, field: str | None = None) -> NoReturn:
    raise ModuleSpecError(ModuleError(reason, field, detail))


def _module_file(
    module_dir: Path,
    field: str,
    value: Any,
    suffix: str,
    *,
    required: bool,
) -> Path | None:
    if value is None and not required:
        return None
    if value is None:
        _fail("missing_field", f"module.yaml 缺少字段：{field}", field)
    if not isinstance(value, str) or not value.strip():
        _fail("bad_type", f"{field} 必须是模块目录内的 {suffix} 文件名", field)
    name = value.strip()
    if (
        PurePosixPath(name).name != name
        or PureWindowsPath(name).name != name
        or "\x00" in name or ":" in name
    ):
        _fail("path_escape", f"{field} 不得包含目录或绝对路径", field)
    if Path(name).suffix.casefold() != suffix:
        _fail("bad_suffix", f"{field} 必须是 {suffix} 文件名", field)
    path = module_dir / name
    try:
        resolved = path.resolve()
        resolved.relative_to(module_dir.resolve())
    except (OSError, ValueError):
        _fail("path_escape", f"{field} 不得跳出模块目录", field)
    current = module_dir
    for part in Path(name).parts:
        current /= part
        if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
            _fail("path_escape", f"{field} 不能经过符号链接或目录联接", field)
    if required and not resolved.is_file():
        _fail("file_missing", f"{field} 指向的文件不存在：{name}", field)
    return resolved


def read_manifest(
    module_dir: Path,
    *,
    kind_hint: ModuleKind,
    scope: str,
) -> ModuleSpec:
    path = module_dir / _MANIFEST
    if not path.is_file():
        _fail("missing_manifest", "module.yaml 缺失")
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        _fail("path_escape", "module.yaml 不能是符号链接或目录联接")
    try:
        raw = yaml.load(path.read_text("utf-8-sig"), Loader=_UniqueKeyLoader)
    except (OSError, UnicodeError, yaml.YAMLError):
        _fail("unreadable", "module.yaml 不可读或 YAML 无效")
    if not isinstance(raw, dict):
        _fail("not_object", "module.yaml 根节点必须是映射")

    if "kind" not in raw:
        _fail("missing_field", "module.yaml 缺少字段：kind", "kind")
    if not isinstance(raw["kind"], str):
        _fail("bad_type", "kind 必须是字符串", "kind")
    if raw["kind"] not in {"sense", "expand"}:
        _fail("bad_enum", "kind 必须是 sense 或 expand", "kind")
    if raw["kind"] != kind_hint:
        _fail("kind_mismatch", f"kind 必须与模块类型一致：{kind_hint}", "kind")
    unknown = sorted(set(raw) - _FIELDS)
    if unknown:
        _fail("unknown_field", "module.yaml 包含未知字段：" + ", ".join(unknown))
    missing = sorted(_REQUIRED - set(raw))
    if missing:
        _fail("missing_field", "module.yaml 缺少字段：" + ", ".join(missing), missing[0])

    for field in ("name", "explain", "update_script"):
        if not isinstance(raw[field], str) or not raw[field].strip():
            _fail("bad_type", f"{field} 必须是非空字符串", field)
    for field in ("input_open", "control_open"):
        if type(raw[field]) is not bool:
            _fail("bad_type", f"{field} 必须是布尔值", field)
    health = raw["health"]
    if not isinstance(health, str):
        _fail("bad_type", "health 必须是字符串", "health")
    if health not in {"正常", "异常"}:
        _fail("bad_enum", "health 必须是“正常”或“异常”", "health")
    recent_update = raw.get("recent_update")
    if recent_update is not None:
        if not isinstance(recent_update, str):
            _fail("bad_type", "recent_update 必须是字符串或 null", "recent_update")
        try:
            datetime.strptime(recent_update, _TIME_FORMAT)
        except ValueError:
            _fail(
                "bad_type",
                f"recent_update 必须符合 {_TIME_FORMAT}",
                "recent_update",
            )

    input_open = raw["input_open"]
    control_open = raw["control_open"]
    if kind_hint == "sense" and control_open:
        _fail("bad_enum", "sense 模块的 control_open 必须为 false", "control_open")
    if kind_hint == "expand" and not (input_open or control_open):
        _fail("bad_enum", "expand 模块必须开启 input_open 或 control_open")

    update_script = _module_file(
        module_dir, "update_script", raw["update_script"], ".py", required=True
    )
    input_file = _module_file(
        module_dir,
        "input_file",
        raw.get("input_file"),
        ".md",
        required=input_open,
    )
    control_script = _module_file(
        module_dir,
        "control_script",
        raw.get("control_script"),
        ".py",
        required=control_open,
    )
    control_entry = _module_file(
        module_dir,
        "control_entry",
        raw.get("control_entry"),
        ".md",
        required=control_open,
    )
    ui = raw.get("ui")
    workspace = action_entry = None
    if ui is not None:
        if not isinstance(ui, dict) or set(ui) - {"workspace", "action_entry"} or "workspace" not in ui:
            _fail("bad_type", "ui 必须声明 workspace，可选 action_entry", "ui")
        try:
            workspace = module_path(module_dir, ui["workspace"], file=False)
            if workspace.suffix != ".json":
                raise ValueError("ui.workspace 必须是 JSON 文件")
            if "action_entry" in ui:
                action_entry = module_path(module_dir, ui["action_entry"])
                if action_entry.suffix != ".py":
                    raise ValueError("ui.action_entry 必须是 Python 文件")
        except (ValueError, OSError) as exc:
            _fail("path_escape", str(exc), "ui")
    return ModuleSpec(
        kind=kind_hint,
        key=f"sense:{module_dir.name}" if kind_hint == "sense" else f"{scope}:{module_dir.name}",
        scope=scope,
        name=raw["name"].strip(),
        explain=raw["explain"].strip(),
        health=health,
        recent_update=recent_update,
        module_dir=module_dir,
        update_script=update_script,
        input_open=input_open,
        input_file=input_file,
        control_open=control_open,
        control_script=control_script,
        control_entry=control_entry,
        ui_workspace=workspace,
        ui_action_entry=action_entry,
    )


class TransportError(RuntimeError):
    pass


class TransportRegistrationError(TransportError):
    pass


MessageTrigger = Literal["direct", "mention", "prefix"]


DEFAULT_MESSAGE_TOOLS = frozenset({"history_search"})


@dataclass(frozen=True, slots=True)
class TransportPolicy:
    allowed_tools: frozenset[str] | None = DEFAULT_MESSAGE_TOOLS
    capabilities: frozenset[str] = frozenset({"receive_text", "send_text"})
    bound_user: str | None = None
    allowed_chat_ids: frozenset[str] = frozenset()
    allowed_sender_ids: frozenset[str] = frozenset()
    trigger: MessageTrigger = "direct"  # mention/prefix are reserved, not implemented.

    @classmethod
    def from_dict(cls, value: dict | None) -> "TransportPolicy":
        raw = value or {}
        allowed = raw.get("allowed_tools", list(DEFAULT_MESSAGE_TOOLS))
        if allowed is None:
            normalized = None
        elif isinstance(allowed, list) and all(isinstance(item, str) for item in allowed):
            normalized = frozenset(item.strip() for item in allowed if item.strip())
        else:
            raise TransportRegistrationError("allowed_tools 必须是字符串数组或 null")
        capabilities = raw.get("capabilities", ["receive_text", "send_text"])
        if not isinstance(capabilities, list) or not all(
            isinstance(item, str) for item in capabilities
        ):
            raise TransportRegistrationError("capabilities 必须是字符串数组")
        allowlists: dict[str, frozenset[str]] = {}
        for field_name in ("allowed_chat_ids", "allowed_sender_ids"):
            values = raw.get(field_name, [])
            if values is None:
                values = []
            if not isinstance(values, list) or not all(
                isinstance(item, str) and item.strip() for item in values
            ):
                raise TransportRegistrationError(f"{field_name} 必须是非空字符串组成的数组")
            allowlists[field_name] = frozenset(item.strip() for item in values)
        return cls(
            allowed_tools=normalized,
            capabilities=frozenset(item.strip() for item in capabilities if item.strip()),
            bound_user=(str(raw.get("bound_user") or "").strip() or None),
            allowed_chat_ids=allowlists["allowed_chat_ids"],
            allowed_sender_ids=allowlists["allowed_sender_ids"],
        )


_CONFIG_FIELDS = frozenset(
    {
        "schema_version",
        "machine_id",
        "platform",
        "display_name",
        "bound_user",
        "modules",
        "capabilities",
        "allowed_tools",
        "allowed_chat_ids",
        "allowed_sender_ids",
        "message_buffer",
        "files_dir",
        "ui",
    }
)


_MODULE_FIELDS = frozenset({"input", "output", "detect"})


_CAPABILITIES = frozenset(
    {"receive_text", "send_text", "receive_file", "send_file"}
)


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class MessagePluginError(RuntimeError):
    """A folder plugin or its file queue violates the plugin contract."""


@dataclass(frozen=True, slots=True)
class MessagePluginConfig:
    root: Path
    directory: Path
    machine_id: str
    platform: str
    display_name: str
    bound_user: str
    modules: dict[str, str]
    capabilities: frozenset[str]
    allowed_tools: frozenset[str] | None
    message_buffer: str
    files_dir: str
    raw: dict[str, Any]

    @classmethod
    def load(cls, root: Path, directory: Path) -> "MessagePluginConfig":
        config_path = directory / "message.json"
        try:
            value = json.loads(config_path.read_text("utf-8"))
        except FileNotFoundError:
            raise MessagePluginError(f"缺少静态配置：{config_path}") from None
        except (OSError, json.JSONDecodeError) as exc:
            raise MessagePluginError(f"静态配置不可读：{config_path}（{exc}）") from exc
        if not isinstance(value, dict):
            raise MessagePluginError("message.json 根节点必须是对象")
        unknown = sorted(set(value) - _CONFIG_FIELDS)
        if unknown:
            raise MessagePluginError(
                "message.json 包含未知字段：" + ", ".join(unknown)
            )
        if value.get("schema_version") != 1:
            raise MessagePluginError("message.json schema_version 必须为 1")

        machine_id = _required_id(value.get("machine_id"), "machine_id")
        platform = _required_id(value.get("platform"), "platform").lower()
        display_name = _required_text(value.get("display_name"), "display_name")
        bound_user = _required_text(value.get("bound_user"), "bound_user")
        try:
            transport_policy = TransportPolicy.from_dict(value)
        except TransportRegistrationError as exc:
            raise MessagePluginError(str(exc)) from exc

        modules = value.get("modules")
        if not isinstance(modules, dict) or set(modules) != _MODULE_FIELDS:
            raise MessagePluginError(
                "modules 必须且只能包含 input、output、detect"
            )
        normalized_modules = {
            name: _relative_path(modules.get(name), f"modules.{name}")
            for name in sorted(_MODULE_FIELDS)
        }

        capabilities = value.get("capabilities")
        if not isinstance(capabilities, list) or not capabilities or not all(
            isinstance(item, str) and item.strip() for item in capabilities
        ):
            raise MessagePluginError("capabilities 必须是非空字符串数组")
        normalized_capabilities = frozenset(item.strip() for item in capabilities)
        unsupported = normalized_capabilities - _CAPABILITIES
        if unsupported:
            raise MessagePluginError(
                "capabilities 包含未知能力：" + ", ".join(sorted(unsupported))
            )
        required_capabilities = {"receive_text", "send_text"}
        if not required_capabilities.issubset(normalized_capabilities):
            raise MessagePluginError("capabilities 必须包含 receive_text 和 send_text")

        allowed_tools = transport_policy.allowed_tools

        message_buffer = _relative_path(
            value.get("message_buffer"), "message_buffer"
        )
        files_dir = _relative_path(value.get("files_dir"), "files_dir")
        resolved_directory = directory.resolve()
        for relative in (*normalized_modules.values(), message_buffer, files_dir):
            _resolve_within(resolved_directory, relative)
        for name, relative in normalized_modules.items():
            module_path = _resolve_within(resolved_directory, relative)
            if module_path.suffix.casefold() != ".py" or not module_path.is_file():
                raise MessagePluginError(f"modules.{name} 文件不存在或不是 Python：{relative}")

        return cls(
            root=root.resolve(),
            directory=resolved_directory,
            machine_id=machine_id,
            platform=platform,
            display_name=display_name,
            bound_user=bound_user,
            modules=normalized_modules,
            capabilities=normalized_capabilities,
            allowed_tools=allowed_tools,
            message_buffer=message_buffer,
            files_dir=files_dir,
            raw=dict(value),
        )

    @property
    def buffer_path(self) -> Path:
        return _resolve_within(self.directory, self.message_buffer)

    @property
    def files_path(self) -> Path:
        return _resolve_within(self.directory, self.files_dir)

    def module_path(self, name: str) -> Path:
        return _resolve_within(self.directory, self.modules[name])

    def policy(self) -> TransportPolicy:
        return TransportPolicy.from_dict(self.raw)


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MessagePluginError(f"{field} 必须是非空字符串")
    return value.strip()


def _required_id(value: Any, field: str) -> str:
    text = _required_text(value, field)
    if not _ID_RE.fullmatch(text):
        raise MessagePluginError(f"{field} 格式无效：{text!r}")
    return text


def _relative_path(value: Any, field: str) -> str:
    text = _required_text(value, field).replace("\\", "/")
    candidate = Path(text)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise MessagePluginError(f"{field} 必须是插件目录内的相对路径")
    return candidate.as_posix().rstrip("/")


def _resolve_within(directory: Path, relative: str) -> Path:
    target = (directory / relative).resolve()
    try:
        target.relative_to(directory.resolve())
    except ValueError:
        raise MessagePluginError(f"路径越出插件目录：{relative}") from None
    return target


@dataclass(frozen=True)
class MessageWorkspaceSpec:
    module_dir: Path
    ui_workspace: Path | None = None
    ui_action_entry: Path | None = None
    kind: Literal["message"] = "message"
    input_open: bool = False
    control_entry: Path | None = None
    control_script: Path | None = None

    @classmethod
    def load(cls, root: Path, directory: Path) -> "MessageWorkspaceSpec":
        config = MessagePluginConfig.load(root, directory)
        ui = config.raw.get("ui", {})
        if not isinstance(ui, dict) or set(ui) - {"workspace", "action_entry"}:
            raise InvalidRequestError("message.json ui 只支持 workspace 和 action_entry")
        return cls(
            module_dir=directory,
            ui_workspace=module_path(directory, ui["workspace"]) if "workspace" in ui else None,
            ui_action_entry=module_path(directory, ui["action_entry"]) if "action_entry" in ui else None,
        )


PanelKind = Literal["expand", "sense", "message"]


_PANEL_MAX_BYTES = 256 * 1024


_MAX_CONTAINERS = 24


_MAX_FIELDS = 64


_MAX_CONTROLS = 24


_MAX_TEXT = 20_000


_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")


_COMMAND_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")


_INPUT_TYPES = {"string", "number", "boolean", "enum", "text"}


_STATUS_TYPES = {"text", "badge", "keyvalue", "markdown"}


_WIDTHS = {"quarter", "third", "half", "full"}


_HEIGHTS = {"h1", "h2"}


def _text(value: Any, field: str, *, required: bool = True, maximum: int = 500) -> str:
    if not isinstance(value, str):
        raise InvalidRequestError(f"{field} 必须是字符串")
    normalized = value.strip()
    if required and not normalized:
        raise InvalidRequestError(f"{field} 不能为空")
    if len(normalized) > maximum:
        raise InvalidRequestError(f"{field} 超过最大长度 {maximum}")
    return normalized


def _safe_panel_path(module_root: Path, value: Any, field: str) -> tuple[str, Path]:
    normalized = _text(value, field, maximum=500).replace("\\", "/")
    pure = PurePosixPath(normalized)
    if (
        pure.is_absolute()
        or Path(normalized).is_absolute()
        or ".." in pure.parts
        or "\x00" in normalized
        or not pure.parts
        or ":" in pure.parts[0]
    ):
        raise InvalidRequestError(f"{field} 必须是模块目录内的相对路径")
    root = module_root.resolve()
    candidate = root.joinpath(*pure.parts)
    current = root
    for part in pure.parts:
        current = current / part
        if current.exists() and (
            current.is_symlink() or getattr(current, "is_junction", lambda: False)()
        ):
            raise InvalidRequestError(f"{field} 不允许经过符号链接或目录联接")
    try:
        candidate.resolve().relative_to(root)
    except ValueError:
        raise InvalidRequestError(f"{field} 越出模块目录") from None
    return pure.as_posix(), candidate


def _read_panel_bytes(path: Path) -> bytes | None:
    if not path.exists():
        return None
    if not path.is_file() or path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise InvalidRequestError(f"面板文件不是安全的普通文件：{path.name}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise InvalidRequestError(f"面板文件读取失败：{path.name}") from exc


def _decode_panel_json(path: Path, data: bytes | None, *, maximum: int) -> dict[str, Any]:
    if data is None:
        return {}
    if len(data) > maximum:
        raise InvalidRequestError(f"面板文件超过 {maximum // 1024} KB：{path.name}")
    try:
        value = json.loads(data.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise InvalidRequestError(f"面板 JSON 无法解析：{path.name}") from exc
    if not isinstance(value, dict):
        raise InvalidRequestError(f"面板 JSON 顶层必须是对象：{path.name}")
    return value


def _read_json_object(path: Path, *, maximum: int, missing: dict[str, Any] | None = None) -> dict[str, Any]:
    data = _read_panel_bytes(path)
    if data is None:
        return dict(missing or {})
    return _decode_panel_json(path, data, maximum=maximum)


def _normalize_options(value: Any, field: str) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value or len(value) > 100:
        raise InvalidRequestError(f"{field} 必须是 1～100 项数组")
    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if isinstance(item, str):
            option_value = _text(item, f"{field}.{index}", maximum=240)
            label = option_value
        elif isinstance(item, dict):
            option_value = _text(item.get("value"), f"{field}.{index}.value", maximum=240)
            label = _text(item.get("label", option_value), f"{field}.{index}.label", maximum=240)
        else:
            raise InvalidRequestError(f"{field}.{index} 必须是字符串或选项对象")
        if option_value in seen:
            raise InvalidRequestError(f"{field} 不能包含重复值：{option_value}")
        seen.add(option_value)
        options.append({"value": option_value, "label": label})
    return options


def _validate_value(field: dict[str, Any], value: Any, path: str) -> Any:
    field_type = field["type"]
    if field_type in {"string", "text"}:
        if not isinstance(value, str):
            raise InvalidRequestError(f"{path} 必须是字符串")
        maximum = int(field.get("max_length") or _MAX_TEXT)
        if len(value) > maximum:
            raise InvalidRequestError(f"{path} 超过最大长度 {maximum}")
        if field.get("required") and not value.strip():
            raise InvalidRequestError(f"{path} 不能为空")
        return value
    if field_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidRequestError(f"{path} 必须是数字")
        if field.get("min") is not None and value < field["min"]:
            raise InvalidRequestError(f"{path} 不能小于 {field['min']}")
        if field.get("max") is not None and value > field["max"]:
            raise InvalidRequestError(f"{path} 不能大于 {field['max']}")
        return value
    if field_type == "boolean":
        if not isinstance(value, bool):
            raise InvalidRequestError(f"{path} 必须是布尔值")
        return value
    if field_type == "enum":
        if not isinstance(value, str):
            raise InvalidRequestError(f"{path} 必须是字符串枚举")
        allowed = {item["value"] for item in field["options"]}
        if value not in allowed:
            raise InvalidRequestError(f"{path} 不在允许的枚举选项内")
        return value
    raise InvalidRequestError(f"{path} 使用了不支持的字段类型")


def _normalize_field(raw: Any, path: str, *, status: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise InvalidRequestError(f"{path} 必须是对象")
    key = _text(raw.get("key"), f"{path}.key", maximum=64)
    if not _KEY_RE.fullmatch(key):
        raise InvalidRequestError(f"{path}.key 格式无效")
    field_type = _text(raw.get("type"), f"{path}.type", maximum=40)
    allowed = _STATUS_TYPES if status else _INPUT_TYPES
    if field_type not in allowed:
        raise InvalidRequestError(f"{path}.type 不受支持：{field_type}")
    field: dict[str, Any] = {
        "key": key,
        "label": _text(raw.get("label", key), f"{path}.label", maximum=160),
        "type": field_type,
    }
    for name in ("placeholder", "description"):
        if raw.get(name) is not None:
            field[name] = _text(raw[name], f"{path}.{name}", required=False, maximum=500)
    if bool(raw.get("masked")):
        if not status and field_type not in {"string", "text"}:
            raise InvalidRequestError(f"{path}.masked 只允许用于 string 或 text 字段")
        field["masked"] = True
    if bool(raw.get("required")):
        field["required"] = True
    if raw.get("max_length") is not None:
        maximum = raw["max_length"]
        if isinstance(maximum, bool) or not isinstance(maximum, int) or not 1 <= maximum <= _MAX_TEXT:
            raise InvalidRequestError(f"{path}.max_length 必须是 1～{_MAX_TEXT} 的整数")
        field["max_length"] = maximum
    if field_type == "number":
        for name in ("min", "max"):
            if raw.get(name) is not None:
                number = raw[name]
                if isinstance(number, bool) or not isinstance(number, (int, float)):
                    raise InvalidRequestError(f"{path}.{name} 必须是数字")
                field[name] = number
        if field.get("min") is not None and field.get("max") is not None and field["min"] > field["max"]:
            raise InvalidRequestError(f"{path}.min 不能大于 max")
    if field_type == "enum":
        field["options"] = _normalize_options(raw.get("options"), f"{path}.options")
    if raw.get("default") is not None and not status:
        field["default"] = _validate_value(field, raw["default"], f"{path}.default")
    return field


def _normalize_container(raw: Any, index: int, panel_kind: PanelKind) -> dict[str, Any]:
    path = f"containers.{index}"
    if not isinstance(raw, dict):
        raise InvalidRequestError(f"{path} 必须是对象")
    kind = _text(raw.get("kind"), f"{path}.kind", maximum=40)
    if kind not in {"status", "config", "action"}:
        raise InvalidRequestError(f"{path}.kind 只允许 status、config 或 action")
    width = str(raw.get("width") or "full")
    height = str(raw.get("height") or "h1")
    if width not in _WIDTHS or height not in _HEIGHTS:
        raise InvalidRequestError(f"{path} 使用了无效宽高档位")
    container: dict[str, Any] = {
        "kind": kind,
        "title": _text(raw.get("title", "用户配置"), f"{path}.title", maximum=200),
        "width": width,
        "height": height,
    }
    if kind in {"status", "config"}:
        location_key = "source" if kind == "status" else "values"
        container[location_key] = _text(raw.get(location_key), f"{path}.{location_key}", maximum=500).replace("\\", "/")
        fields = raw.get("fields", [])
        if not isinstance(fields, list) or len(fields) > _MAX_FIELDS:
            raise InvalidRequestError(f"{path}.fields 最多 {_MAX_FIELDS} 项")
        container["fields"] = [
            _normalize_field(field, f"{path}.fields.{field_index}", status=kind == "status")
            for field_index, field in enumerate(fields)
        ]
        keys = [field["key"] for field in container["fields"]]
        if len(set(keys)) != len(keys):
            raise InvalidRequestError(f"{path}.fields 不能包含重复 key")
        if kind == "config":
            presets = raw.get("presets", [])
            if not isinstance(presets, list) or len(presets) > 20:
                raise InvalidRequestError(f"{path}.presets 最多 20 项")
            field_map = {field["key"]: field for field in container["fields"]}
            normalized_presets = []
            for preset_index, preset in enumerate(presets):
                preset_path = f"{path}.presets.{preset_index}"
                if not isinstance(preset, dict) or not isinstance(preset.get("values"), dict):
                    raise InvalidRequestError(f"{preset_path} 必须包含 values 对象")
                unknown = set(preset["values"]) - set(field_map)
                if unknown:
                    raise InvalidRequestError(f"{preset_path} 包含未声明字段：{sorted(unknown)[0]}")
                normalized_presets.append({
                    "name": _text(preset.get("name"), f"{preset_path}.name", maximum=120),
                    "values": {
                        key: _validate_value(field_map[key], value, f"{preset_path}.values.{key}")
                        for key, value in preset["values"].items()
                    },
                })
            container["presets"] = normalized_presets
        return container

    controls = raw.get("controls", [])
    if not isinstance(controls, list) or len(controls) > _MAX_CONTROLS:
        raise InvalidRequestError(f"{path}.controls 最多 {_MAX_CONTROLS} 项")
    normalized_controls = []
    for control_index, control in enumerate(controls):
        control_path = f"{path}.controls.{control_index}"
        if not isinstance(control, dict):
            raise InvalidRequestError(f"{control_path} 必须是对象")
        control_type = _text(control.get("type"), f"{control_path}.type", maximum=40)
        if control_type not in ({"button", "send", "copy"} if panel_kind == "expand" else {"button"}):
            raise InvalidRequestError(f"{control_path}.type 不受支持")
        command = _text(control.get("command"), f"{control_path}.command", maximum=128)
        if not _COMMAND_RE.fullmatch(command):
            raise InvalidRequestError(f"{control_path}.command 格式无效")
        if panel_kind == "sense" and command != "refresh":
            raise InvalidRequestError("感知面板 action 只允许 refresh")
        normalized: dict[str, Any] = {
            "type": control_type,
            "label": _text(control.get("label", command), f"{control_path}.label", maximum=120),
            "command": command,
        }
        if "confirm" in control:
            normalized["confirm"] = _text(control["confirm"], f"{control_path}.confirm", maximum=240)
        inputs = control.get("inputs", [])
        if control_type == "send":
            if not isinstance(inputs, list) or not inputs or len(inputs) > 20:
                raise InvalidRequestError(f"{control_path}.inputs 必须是 1～20 项数组")
            normalized["inputs"] = [
                _normalize_field(item, f"{control_path}.inputs.{input_index}")
                for input_index, item in enumerate(inputs)
            ]
            input_keys = [field["key"] for field in normalized["inputs"]]
            if len(set(input_keys)) != len(input_keys):
                raise InvalidRequestError(f"{control_path}.inputs 不能包含重复 key")
        normalized_controls.append(normalized)
    container["controls"] = normalized_controls
    return container


def load_module_panel(module_root: Path, panel_kind: PanelKind) -> tuple[dict[str, Any] | None, str]:
    """Return a normalized declaration; parse errors stay local to the module."""

    panel_path = module_root / "module" / "panel.json"
    if not panel_path.exists():
        return None, ""
    try:
        _, safe_path = _safe_panel_path(module_root, "module/panel.json", "panel.json")
        raw = _read_json_object(safe_path, maximum=_PANEL_MAX_BYTES)
        if raw.get("schema_version") not in {1, "1"}:
            raise InvalidRequestError("panel.json.schema_version 只支持 1")
        containers = raw.get("containers")
        if not isinstance(containers, list) or len(containers) > _MAX_CONTAINERS:
            raise InvalidRequestError(f"panel.json.containers 必须是 0～{_MAX_CONTAINERS} 项数组")
        panel = {
            "schema_version": 1,
            "title": _text(raw.get("title", "用户配置"), "panel.json.title", maximum=240),
            "containers": [
                _normalize_container(container, index, panel_kind)
                for index, container in enumerate(containers)
            ],
        }
        if "status_action" in raw:
            command = _text(raw["status_action"], "panel.json.status_action", maximum=128)
            if panel_kind != "expand" or not _COMMAND_RE.fullmatch(command):
                raise InvalidRequestError("panel.json.status_action 必须是合法的拓展状态动作")
            panel["status_action"] = command
        config_keys: set[str] = set()
        action_commands: set[str] = set()
        for container in panel["containers"]:
            if container["kind"] == "config":
                _safe_panel_path(module_root, container["values"], "config.values")
                for field in container["fields"]:
                    if field["key"] in config_keys:
                        raise InvalidRequestError(f"配置字段 key 跨容器重复：{field['key']}")
                    config_keys.add(field["key"])
            elif container["kind"] == "status":
                _safe_panel_path(module_root, container["source"], "status.source")
            else:
                for control in container["controls"]:
                    if control["command"] in action_commands:
                        raise InvalidRequestError(f"action command 重复：{control['command']}")
                    action_commands.add(control["command"])
        return panel, ""
    except InvalidRequestError as exc:
        return None, str(exc)


PERMISSIONS = frozenset({
    "module.status.read", "module.config.read", "module.config.write",
    "module.action.invoke",
})


ASSET_SUFFIXES = frozenset({
    ".html", ".js", ".mjs", ".css", ".json", ".svg", ".png", ".jpg",
    ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".map",
})


_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


MAX_ASSET_BYTES = 32 * 1024 * 1024


MAX_ASSET_FILES = 2048


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_object(path: Path, maximum: int = 128 * 1024) -> dict[str, Any]:
    if path.stat().st_size > maximum:
        raise InvalidRequestError(f"{path.name} 文件过大")
    try:
        value = json.loads(path.read_text("utf-8-sig"))
    except (ValueError, UnicodeError) as exc:
        raise InvalidRequestError(f"{path.name} 不是有效 JSON") from exc
    if not isinstance(value, dict):
        raise InvalidRequestError(f"{path.name} 必须是对象")
    return value


def asset_files(root: Path) -> dict[str, Path]:
    directory = module_path(root, "ui/dist", file=False)
    result: dict[str, Path] = {}
    total = 0
    for path in directory.rglob("*"):
        relative = path.relative_to(root).as_posix()
        safe = module_path(root, relative, file=False)
        if safe.is_dir():
            continue
        if any(part.startswith(".") for part in path.relative_to(directory).parts):
            raise InvalidRequestError("UI 静态包不能包含隐藏文件")
        if safe.suffix.lower() not in ASSET_SUFFIXES:
            raise InvalidRequestError(f"UI 静态包包含不支持的文件：{path.name}")
        total += safe.stat().st_size
        if total > MAX_ASSET_BYTES or len(result) >= MAX_ASSET_FILES:
            raise InvalidRequestError("UI 静态包超过 32 MiB 或 2048 文件")
        result[path.relative_to(directory).as_posix()] = safe
    return result


def _id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise InvalidRequestError(f"{field} 必须是 1～80 位字母、数字、下划线或短横线")
    return value


def _label(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 160:
        raise InvalidRequestError("页面和动作 label 必须是 1～160 字符")
    return value.strip()


def _no_references(value: Any) -> None:
    if isinstance(value, dict):
        if {"$ref", "$dynamicRef"} & value.keys():
            raise InvalidRequestError("动作 schema 不支持外部或动态引用")
        for item in value.values():
            _no_references(item)
    elif isinstance(value, list):
        for item in value:
            _no_references(item)


def workspace_declaration(spec: ModuleSpec | MessageWorkspaceSpec) -> dict[str, Any]:
    root = spec.module_dir
    panel, panel_error = load_module_panel(root, spec.kind)
    pages: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    assets: dict[str, Path] = {}
    raw: dict[str, Any] = {}
    if spec.ui_workspace is not None:
        path = module_path(root, spec.ui_workspace.relative_to(root).as_posix())
        raw = read_object(path)
        if raw.get("schema_version") != 1 or set(raw) - {"schema_version", "default_page", "pages", "actions"}:
            raise InvalidRequestError("workspace.json schema_version 必须为 1，且不能包含未知字段")
        if not isinstance(raw.get("pages"), list) or not 1 <= len(raw["pages"]) <= 32:
            raise InvalidRequestError("workspace.pages 必须包含 1～32 个页面")
        for page in raw["pages"]:
            if not isinstance(page, dict):
                raise InvalidRequestError("workspace.pages 每项必须是对象")
            page_id = _id(page.get("id"), "page.id")
            if any(item["id"] == page_id for item in pages):
                raise InvalidRequestError("页面 ID 重复")
            mode = page.get("type")
            allowed = {"id", "label", "type"}
            current = {"id": page_id, "label": _label(page.get("label")), "type": mode}
            if mode == "builtin":
                allowed.add("view")
                if page.get("view") not in {"overview", "collection", "injection", "docs", "logs"}:
                    raise InvalidRequestError("未知 builtin view")
                current["view"] = page["view"]
            elif mode == "panel":
                if panel is None and not panel_error:
                    raise InvalidRequestError("panel 页面需要 module/panel.json")
            elif mode == "markdown":
                allowed.add("source")
                source = page.get("source")
                path = module_path(root, source)
                if path.suffix.lower() != ".md" or path.stat().st_size > 512 * 1024:
                    raise InvalidRequestError("markdown 页面必须是模块内不超过 512 KiB 的 .md 文件")
                current["source"] = source
            elif mode == "web":
                allowed |= {"entry", "permissions"}
                entry = page.get("entry")
                path = module_path(root, entry)
                if not isinstance(entry, str) or not entry.startswith("ui/dist/") or path.suffix.lower() != ".html":
                    raise InvalidRequestError("web.entry 必须是 ui/dist 内的 HTML 文件")
                permissions = page.get("permissions", [])
                if not isinstance(permissions, list) or any(not isinstance(p, str) or p not in PERMISSIONS for p in permissions):
                    raise InvalidRequestError("页面请求了未知权限")
                current.update(entry=entry, permissions=sorted(set(permissions)))
            elif mode == "embed":
                allowed.add("action")
                current["action"] = _id(page.get("action"), "page.action")
            else:
                raise InvalidRequestError("页面 type 只支持 builtin、panel、markdown、web、embed")
            if set(page) - allowed:
                raise InvalidRequestError(f"页面 {page_id} 包含未知字段")
            pages.append(current)
        declared_actions = raw.get("actions", [])
        if not isinstance(declared_actions, list) or len(declared_actions) > 64:
            raise InvalidRequestError("workspace.actions 必须是最多 64 项的数组")
        for action in declared_actions:
            if not isinstance(action, dict) or set(action) - {"id", "label", "input_schema", "permission", "handler"}:
                raise InvalidRequestError("动作声明包含未知字段")
            action_id = _id(action.get("id"), "action.id")
            if any(item["id"] == action_id for item in actions):
                raise InvalidRequestError("动作 ID 重复")
            handler = _id(action.get("handler"), "action.handler")
            if action.get("permission", "module.action.invoke") != "module.action.invoke":
                raise InvalidRequestError("动作 permission 必须是 module.action.invoke")
            schema = action.get("input_schema", {"type": "object", "additionalProperties": False})
            if not isinstance(schema, dict) or schema.get("type") != "object":
                raise InvalidRequestError("动作输入 schema 必须是 object")
            _no_references(schema)
            schema = {**schema, "additionalProperties": False}
            try:
                Draft202012Validator.check_schema(schema)
            except SchemaError as exc:
                raise InvalidRequestError(f"动作 {action_id} schema 无效") from exc
            if spec.kind in {"sense", "message"} and handler != "refresh" and spec.ui_action_entry is None:
                raise InvalidRequestError("自定义 UI 动作需要 ui.action_entry")
            actions.append({
                "id": action_id, "label": _label(action.get("label")),
                "input_schema": schema, "handler": handler,
                "permission": "module.action.invoke",
            })
        declared_ids = {action["id"] for action in actions}
        for page in pages:
            if page["type"] == "embed" and page["action"] not in declared_ids:
                raise InvalidRequestError(f"embed 页面 {page['id']} 引用了未声明的动作 {page['action']}")
        if any(page["type"] == "web" for page in pages):
            assets = asset_files(root)
    defaults = [{"id": "overview", "label": "总览", "type": "builtin", "view": "overview"}]
    if spec.input_open:
        defaults.extend([
            {"id": "collection", "label": "采集数据", "type": "builtin", "view": "collection"},
            {"id": "injection", "label": "注入数据", "type": "builtin", "view": "injection"},
        ])
    if panel is not None or panel_error:
        defaults.append({"id": "panel", "label": "通用配置", "type": "panel"})
    if spec.control_entry is not None or (root / "README.md").is_file():
        defaults.append({"id": "docs", "label": "文档", "type": "builtin", "view": "docs"})
    if (root / "_runtime.json").is_file():
        defaults.append({"id": "logs", "label": "运行记录", "type": "builtin", "view": "logs"})
    for page in defaults:
        if not any(item["id"] == page["id"] for item in pages):
            pages.append(page)
    default = raw.get("default_page", pages[0]["id"])
    if not any(page["id"] == default for page in pages):
        raise InvalidRequestError("default_page 指向不存在的页面")
    asset_hashes = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in assets.items()}
    authorization = {
        "pages": [{k: p[k] for k in ("id", "permissions") if k in p} for p in pages if p["type"] == "web"],
        "actions": actions,
        "entry": str(spec.ui_action_entry or spec.control_script or ""),
    }
    return {
        "pages": pages, "actions": actions, "default_page": default,
        "ui_revision": fingerprint({"declaration": raw, "assets": asset_hashes, "panel": panel}),
        "authorization_revision": fingerprint(authorization),
        "requested_permissions": sorted({p for page in pages for p in page.get("permissions", [])}),
    }


def _skill_title(path: Path) -> str:
    text = path.read_text("utf-8-sig").strip()
    for heading in scan_markdown_structure(text).headings:
        if heading.level == 1:
            return heading.text
    raise InvalidRequestError("SKILL.md 缺少一级标题")


def validate_component(directory: Path, kind: str, scope: str, *, user: str) -> None:
    name = directory.name
    if kind == "skill":
        _skill_title(directory / "SKILL.md")
    elif kind == "agent":
        _load_manifest(directory / "agent.json", source="user", root=directory)
    elif kind == "tool":
        path = directory / "plugin.yaml"
        raw = yaml.load(path.read_text("utf-8-sig"), Loader=_UniqueKeyLoader)
        if not isinstance(raw, dict):
            raise InvalidRequestError("plugin.yaml 必须是映射")
        _validate_plugin_tool(raw, path, _skill_title(directory / "SKILL.md"))
        if raw.get("origin") != "user":
            raise InvalidRequestError("市场工具须声明 origin: user")
        module_path(directory, raw["entrypoint"].split(":", 1)[0])
    elif kind in {"sense", "expand"}:
        spec = read_manifest(directory, kind_hint=kind, scope=scope)
        _, panel_error = load_module_panel(directory, kind)
        if panel_error:
            raise InvalidRequestError("module/panel.json 未通过运行时校验")
        workspace_declaration(spec)
    elif kind == "message_route":
        path = directory / "message.json"
        raw = object_from(path.read_bytes(), "manifest_mismatch")
        if raw.get("bound_user") != "{user}":
            raise InvalidRequestError("公开消息路由的 bound_user 必须为 {user}")
        raw["bound_user"] = user
        path.write_text(dumps(raw), encoding="utf-8")
        config = MessagePluginConfig.load(directory, directory)
        if config.platform != name:
            raise InvalidRequestError("平台与组件名称不一致")
        workspace_declaration(MessageWorkspaceSpec.load(directory, directory))
        signatures = {"input": {"start", "stop"}, "output": {"send"}, "detect": {"check"}}
        for role, required in signatures.items():
            tree = ast.parse(config.module_path(role).read_text("utf-8-sig"))
            names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
            if not required <= names:
                raise InvalidRequestError(f"modules.{role} 缺少运行时入口函数")
        if config.files_path.exists():
            raise InvalidRequestError("消息路由不能携带附件运行数据")
    elif not any(path.suffix.casefold() in {".md", ".txt"} for path in directory.rglob("*") if path.is_file()):
        raise InvalidRequestError("知识库组件须包含 Markdown 或文本")
