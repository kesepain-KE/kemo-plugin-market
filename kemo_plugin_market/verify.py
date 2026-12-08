"""端到端校验：索引可拉、结构合法、包可下、摘要一致。

CLI 的管理端共用这一份实现，避免两个入口对"通过"的定义发生漂移。
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .schema import MAX_INDEX_BYTES, CatalogEntry, EntryError, validate_document

PACKAGE_LIMIT_BYTES = 64 * 1024 * 1024


class VerifyError(ValueError):
    """校验目标地址本身不合法。"""


@dataclass
class VerifyResult:
    index_url: str
    index_bytes: int = 0
    entries: list[CatalogEntry] = field(default_factory=list)
    failures: int = 0
    lines: list[str] = field(default_factory=list)
    ok: bool = False

    @property
    def entry_count(self) -> int:
        return len(self.entries)


def normalize_url(url: str) -> tuple[str, str]:
    """校验并规范化目标地址，返回 (站点根, 索引地址)。"""
    value = (url or "").strip().rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise VerifyError("--url 必须是 http(s) 地址")
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise VerifyError("--url 不能包含查询参数、fragment 或凭据")
    index_url = value if parsed.path.endswith(".json") else f"{value}/index.json"
    return value, index_url


def fetch(url: str, *, limit: int, timeout: float = 30.0) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "kemo-plugin-market-verify"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}")
        content = bytearray()
        while chunk := response.read(64 * 1024):
            content.extend(chunk)
            if len(content) > limit:
                raise RuntimeError(f"响应超过 {limit} 字节")
        return bytes(content)


def verify_source(url: str, *, timeout: float = 30.0) -> VerifyResult:
    """对一个已发布的源做完整校验，返回可直接打印的步骤文本。"""
    _, index_url = normalize_url(url)
    result = VerifyResult(index_url=index_url)

    try:
        raw = fetch(index_url, limit=MAX_INDEX_BYTES, timeout=timeout)
    except (urllib.error.URLError, RuntimeError, OSError) as exc:
        result.lines.append(f"[1] 索引不可达：{exc}")
        result.failures = 1
        result.lines.append("失败：索引不可达")
        return result

    result.index_bytes = len(raw)
    result.lines.append(f"[1] 索引可达 {len(raw)} 字节  {index_url}")

    try:
        document = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        result.lines.append(f"[2] 索引不是合法 JSON：{exc}")
        result.failures = 1
        result.lines.append("失败：索引不是合法 JSON")
        return result

    try:
        entries = validate_document(document)
    except EntryError as exc:
        result.lines.append(f"[2] 索引校验失败：{exc}")
        result.failures = 1
        result.lines.append("失败：索引校验失败")
        return result

    result.entries = entries
    result.lines.append(f"[2] 结构合法，条目数 {len(entries)}")

    failures = 0
    for entry in entries:
        try:
            blob = fetch(entry.url, limit=PACKAGE_LIMIT_BYTES, timeout=timeout)
        except (urllib.error.URLError, RuntimeError, OSError) as exc:
            result.lines.append(f"[3] {entry.id} 包下载失败：{exc}")
            failures += 1
            continue
        digest = hashlib.sha256(blob).hexdigest()
        if digest != entry.sha256:
            result.lines.append(
                f"[3] {entry.id} 摘要不一致：索引 {entry.sha256} 实际 {digest}"
            )
            failures += 1
            continue
        if blob[:2] != b"PK":
            result.lines.append(f"[3] {entry.id} 下载内容不是 ZIP")
            failures += 1
            continue
        result.lines.append(f"[3] {entry.id} v{entry.version} {len(blob)} 字节 摘要一致")

    result.failures = failures
    if failures:
        result.lines.append(f"失败：{failures} 个条目未通过校验")
    else:
        result.lines.append(f"通过：{len(entries)} 个条目全部可用")
        result.ok = True
    return result
