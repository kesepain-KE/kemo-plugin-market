"""端到端校验公网能力索引、不可变包体及 Agent 清单。"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import time
from urllib.parse import urlsplit

from .agent_contract import INDEX_MAX, INDEX_NAME, ZIP_MAX, inspect_package, parse_web_url, public_filename, read_index
from .agent_contract.wire import StoreError, now


def _public(ip):
    value = ipaddress.ip_address(ip)
    if isinstance(value, ipaddress.IPv6Address):
        if value.ipv4_mapped:
            return _public(value.ipv4_mapped)
        if value.sixtofour or value.teredo or value in ipaddress.ip_network("64:ff9b::/96"):
            return False
    return value.is_global and not (value.is_multicast or value.is_reserved)


def _fetch(url, *, limit, deadline, local):
    parts = urlsplit(url) if local else parse_web_url(url, https=True)
    secure = not local
    port = (parts.port or 80) if local else 443
    host = parts.hostname
    peers = (host,) if local else tuple(dict.fromkeys(
        item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ))
    if not peers or not local and not all(_public(ip) for ip in peers):
        raise StoreError("source_unavailable", "验证目标只能连接公网地址；隔离测试请显式使用 --local")
    timeout = min(8, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError
    conn = (http.client.HTTPSConnection if secure else http.client.HTTPConnection)(host, port, timeout=timeout)

    def open_socket(_host_port, timeout, source_address):
        for peer in peers:
            remaining = min(timeout, deadline - time.monotonic())
            if remaining <= 0:
                raise TimeoutError
            try:
                return socket.create_connection((peer, port), remaining, source_address)
            except OSError:
                continue
        raise ConnectionError

    conn._create_connection = open_socket
    try:
        conn.request("GET", parts.path, headers={"Accept-Encoding": "identity", "Connection": "close",
                                               "User-Agent": "kemo-market-publisher-verify"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise StoreError("source_unavailable", f"HTTP {response.status}（不跟随重定向）")
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise StoreError("source_unavailable", "响应未返回原始内容")
            size = response.getheader("Content-Length")
            if size is not None and (not size.isdecimal() or len(size) > 10 or int(size) > limit):
                raise StoreError("source_unavailable", "下载内容超过大小限制")
            result = bytearray()
            while time.monotonic() < deadline:
                chunk = response.read1(min(65536, limit - len(result) + 1))
                if not chunk:
                    return bytes(result)
                result.extend(chunk)
                if len(result) > limit:
                    raise StoreError("source_unavailable", "下载内容超过大小限制")
            raise TimeoutError
    finally:
        conn.close()


def verify_capability(url, *, local=False, timeout=120) -> dict:
    if local:
        try:
            parts = urlsplit(url)
            if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1"} or parts.username is not None
                    or parts.query or parts.fragment or parts.path not in {"", "/", f"/{INDEX_NAME}"}):
                raise ValueError
            parts.port
        except ValueError:
            raise StoreError("invalid_source_url", "--local 仅允许 HTTP 回环地址")
    else:
        parts = parse_web_url(url, https=True)
    if parts.path not in {"", "/", f"/{INDEX_NAME}"}:
        raise StoreError("invalid_source_url", f"请使用站点根地址或 /{INDEX_NAME}")
    base = f"{parts.scheme}://{parts.netloc}"
    index = f"{base}/{INDEX_NAME}"
    deadline = time.monotonic() + timeout
    result = {"ok": False, "at": now(), "url": index, "entries": 0, "index_bytes": 0, "failures": 0, "lines": []}
    lines = result["lines"]
    try:
        raw = _fetch(index, limit=INDEX_MAX, deadline=deadline, local=local)
        result["index_bytes"] = len(raw)
        entries = read_index(raw)
    except (OSError, ValueError, http.client.HTTPException, StoreError) as exc:
        reason = str(exc) if isinstance(exc, StoreError) else "连接、证书、协议或超时错误"
        lines.append(f"索引失败 {index}：{reason}")
        result["failures"] = 1
        return result

    result["entries"] = len(entries)
    lines.append(f"索引通过 {index}：{len(raw)} 字节，{len(entries)} 个条目")
    for entry in entries:
        name = public_filename(entry["id"], entry["version"])
        target = f"{base}/packages/{name}" if local else entry["package_url"]
        try:
            if urlsplit(entry["package_url"]).path != f"/packages/{name}":
                raise StoreError("index_invalid", "包 URL 不符合不可变文件名")
            blob = _fetch(target, limit=ZIP_MAX, deadline=deadline, local=local)
            package = inspect_package(blob, entry=entry)
            lines.append(f"包通过 {entry['id']} {entry['version']}：{len(blob)} 字节，SHA-256 {package.checksum}")
        except (OSError, ValueError, http.client.HTTPException, StoreError) as exc:
            reason = str(exc) if isinstance(exc, StoreError) else "连接、证书、协议或超时错误"
            lines.append(f"包失败 {target}：{reason}")
            result["failures"] += 1
            if time.monotonic() >= deadline:
                lines.append("已达到总验证时限；其余条目未验证")
                break
    result["ok"] = result["failures"] == 0
    return result
