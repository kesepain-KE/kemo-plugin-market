"""能力市场发布台命令行；网关合同需显式 --mode legacy。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .admin import serve_admin
from .agent_contract import INDEX_NAME, read_index
from .agent_contract.wire import StoreError
from .builder import BuildError, build, write
from .capability import Market
from .config import ConfigError
from .fs import LockTimeout, plain_stat
from .intake import SETTINGS, settings, write_settings
from .manifest import PackageError
from .public_verify import verify_capability
from .publication import StateError
from .publisher_http import credentials, serve_publisher, serve_submit
from .server import DEFAULT_INDEX_NAME, serve
from .verify import VerifyError, verify_source

DEFAULT_ROOT = Path("/srv/kemo-capability-market")
LEGACY_ROOT = Path("/srv/kemo-plugin-market")


def _root(args, *, public=False):
    if args.root:
        return Path(args.root).absolute()
    if getattr(args, "mode", "agent") == "legacy":
        return LEGACY_ROOT
    return DEFAULT_ROOT / "public" if public else DEFAULT_ROOT


def _cmd_init(args):
    root = _root(args)
    root.mkdir(parents=True, exist_ok=True)
    plain_stat(root, directory=True)
    if (root / "market-state.json").exists():
        raise StoreError("legacy_state", "请选择独立内容根，不迁移旧网关市场")
    if not (root / SETTINGS).exists():
        write_settings(root, settings({"base_url": args.base_url}))
    market = Market(root)
    market.prepare()
    if not market.index.exists():
        market.build()
    print(f"内容根就绪：{root}（保留已有配置、状态和索引）")
    return 0


def _cmd_build(args):
    root = _root(args)
    if args.mode == "legacy":
        result = build(root, persist_state=not (args.check or args.dry_run))
        if args.dry_run:
            sys.stdout.write(result.payload)
            return 0
        print(f"条目数 {len(result.entries)}，索引 {result.size} 字节")
        for entry in result.entries:
            extra = f" {entry.category} {entry.url}" if args.verbose else ""
            print(f"  {entry.id} {entry.version} {entry.sha256} {entry.name}{extra}")
        for warning in result.warnings:
            print(f"  提示：{warning}")
        if not args.check:
            target = write(root, result, name=args.name or DEFAULT_INDEX_NAME)
            print(f"已写入 {target}")
        else:
            print("校验通过（未写入文件）")
        return 0

    if args.name not in {None, INDEX_NAME}:
        raise StoreError("invalid_index_name", f"能力市场索引固定为 {INDEX_NAME}")
    market = Market(root)
    if args.check or args.dry_run:
        raw = market.check()
        if args.dry_run:
            sys.stdout.write(raw.decode())
        else:
            print(f"校验通过：{len(read_index(raw))} 个条目，{len(raw)} 字节（未写入文件）")
        return 0
    market.prepare()
    result = market.build()
    data = result["index"]
    print(f"已发布 {market.index}：{data['entries']} 个条目，{data['size']} 字节，revision={result['revision']}")
    return 0


def _cmd_serve(args):
    legacy = args.mode == "legacy"
    serve(_root(args, public=True), bind=args.bind, port=args.port, quiet=args.quiet, capability=not legacy,
          index_name=args.name or (DEFAULT_INDEX_NAME if legacy else INDEX_NAME))
    return 0


def _cmd_verify(args):
    if args.mode == "legacy":
        if args.local:
            raise StoreError("invalid_request", "--local 只适用于能力市场隔离验收")
        result = verify_source(args.url)
        ok, lines = result.ok, result.lines
    else:
        result = verify_capability(args.url, local=args.local)
        ok, lines = result["ok"], result["lines"]
    for line in lines:
        print(line, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _cmd_admin(args):
    root = _root(args)
    if args.bind not in {"127.0.0.1", "0.0.0.0"}:
        raise StoreError("invalid_bind", "管理服务只允许监听 127.0.0.1 或 0.0.0.0")
    if args.mode == "legacy":
        token, secret = credentials(args.credentials)
        serve_admin(root, bind=args.bind, port=args.port, quiet=args.quiet, token=token, session_secret=secret)
    else:
        serve_publisher(root, bind=args.bind, port=args.port, quiet=args.quiet, credentials_path=args.credentials)
    return 0


def _cmd_submit(args):
    serve_submit(_root(args), bind=args.bind, port=args.port, quiet=args.quiet, trust_proxy=args.trust_proxy)
    return 0


def _legacy(parser):
    parser.add_argument("--mode", choices=("agent", "legacy"), default="agent", help="legacy 使用旧网关插件合同")


def _listener(parser, port):
    parser.add_argument("--root", type=Path, help="内容根；serve 传入 public 目录")
    parser.add_argument("--bind", default="127.0.0.1", help="监听地址")
    parser.add_argument("--port", type=int, default=port, help=f"监听端口（默认 {port}）")
    parser.add_argument("--quiet", action="store_true", help="不记录 HTTP 访问日志")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kemo-plugin-market", description="Kemo Agent 能力市场发布台")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="初始化独立能力市场内容根")
    init.add_argument("--root", type=Path)
    init.add_argument("--base-url", required=True, help="公网 HTTPS 站点根地址")
    init.set_defaults(handler=_cmd_init)

    build_cli = commands.add_parser("build", help="校验并原子重建索引")
    _legacy(build_cli)
    build_cli.add_argument("--root", type=Path)
    build_cli.add_argument("--name", "--index-name", help="索引文件名")
    read_only = build_cli.add_mutually_exclusive_group()
    read_only.add_argument("--check", action="store_true", help="只校验，不写盘")
    read_only.add_argument("--dry-run", action="store_true", help="打印索引，不写盘")
    build_cli.add_argument("--verbose", "-v", action="store_true", help="旧网关模式输出完整 URL")
    build_cli.set_defaults(handler=_cmd_build)

    public = commands.add_parser("serve", help="启动静态索引服务")
    _legacy(public)
    _listener(public, 8099)
    public.add_argument("--name", "--index-name", help="索引文件名")
    public.set_defaults(handler=_cmd_serve)

    verify = commands.add_parser("verify", help="校验已发布的索引、下载、摘要与清单")
    _legacy(verify)
    verify.add_argument("--url", required=True, help="索引 URL 或站点根 URL")
    verify.add_argument("--local", action="store_true", help="只用于 HTTP 回环端到端验收")
    verify.set_defaults(handler=_cmd_verify)

    admin = commands.add_parser("admin", help="启动本地管理服务")
    _legacy(admin)
    _listener(admin, 8100)
    admin.add_argument("--credentials", type=Path, help="管理凭据 YAML 文件")
    admin.set_defaults(handler=_cmd_admin)

    submit = commands.add_parser("submit", help="启动独立投稿服务")
    _listener(submit, 8101)
    submit.add_argument("--trust-proxy", action="store_true", help="仅在可信回环反代覆盖 X-Real-IP 时启用")
    submit.set_defaults(handler=_cmd_submit)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (StoreError, ConfigError, PackageError, StateError, BuildError, VerifyError,
            LockTimeout, OSError, RuntimeError, ValueError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
