#!/usr/bin/env bash
# Debian/Ubuntu 能力市场发行安装；--stage 只在指定目录演练，不调用 systemctl。
set -euo pipefail
umask 022

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
app=/opt/kemo-capability-market
market=/srv/kemo-capability-market
cred=/etc/kemo-market-admin.yaml
units=/etc/systemd/system
admin_user=kemo-market
public_user=kemo-market-ro
services=(kemo-market-public kemo-market-admin kemo-market-submit)
base=
stage=

while (($#)); do
    case "$1" in
        --base-url) base="${2:?--base-url 缺少值}"; shift 2 ;;
        --stage) stage="${2:?--stage 缺少值}"; shift 2 ;;
        -h|--help)
            echo "用法：$0 --base-url https://站点根域名 [--stage /安全的隔离目录]"
            exit 0 ;;
        *) echo "未知参数：$1" >&2; exit 1 ;;
    esac
done
if [[ -z "$base" ]]; then
    echo "请用 --base-url 提供公网 HTTPS 根地址" >&2
    exit 1
fi

if [[ -n "$stage" ]]; then
    stage=$(realpath -m -- "$stage")
    if [[ "$stage" == / ]]; then
        echo "--stage 不允许使用根目录" >&2
        exit 1
    fi
    app="$stage$app"
    market="$stage$market"
    cred="$stage$cred"
    units="$stage$units"
    python=python3
else
    if [[ $EUID -ne 0 ]]; then
        echo "需要 root；隔离演练请用 --stage" >&2
        exit 1
    fi
    if systemctl is-active --quiet kemo-market.service; then
        echo "旧网关服务正在使用 8099。请先安排切换窗口；脚本不会停止或迁移旧服务。" >&2
        exit 1
    fi
    for service in "${services[@]}"; do
        if systemctl is-active --quiet "$service"; then
            echo "能力市场服务仍在运行：$service。请在维护窗口先停止三个能力市场服务，再升级代码。" >&2
            exit 1
        fi
    done
    for user in "$admin_user" "$public_user"; do
        if ! id -u "$user" >/dev/null 2>&1; then
            useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$user"
        fi
    done
    python="$app/.venv/bin/python"
fi

install -d -m 0755 "$app" "$units"
if [[ -z "$stage" ]]; then
    if [[ ! -x "$python" ]]; then
        python3 -m venv "$app/.venv"
    fi
    "$python" -m pip --require-virtualenv install -r "$source_dir/requirements.txt"
    install -d -m 0755 -o "$admin_user" -g "$admin_user" "$market"
else
    install -d -m 0755 "$market"
fi
python3 "$source_dir/deploy/pack.py" --install-code "$app"

install -d -m 0755 "$(dirname -- "$cred")"
python3 - "$cred" <<'PY'
import os
import secrets
import sys

path = sys.argv[1]
try:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    if os.path.islink(path) or not os.path.isfile(path):
        raise SystemExit("凭据路径必须是普通文件")
    os.chmod(path, 0o600)
    print("保留已有凭据 YAML")
else:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"token: {secrets.token_urlsafe(32)}\nsession_secret: {secrets.token_urlsafe(48)}\n")
        handle.flush()
        os.fsync(handle.fileno())
    print("已生成独立的管理令牌及会话密钥")
PY

export PYTHONDONTWRITEBYTECODE=1
cd "$app"
if [[ -n "$stage" ]]; then
    "$python" -m kemo_plugin_market init --root "$market" --base-url "$base"
else
    runuser -u "$admin_user" -- "$python" -m kemo_plugin_market init --root "$market" --base-url "$base"
fi

for service in "${services[@]}"; do
    install -m 0644 "$source_dir/deploy/$service.service" "$units/$service.service"
done

if [[ -n "$stage" ]]; then
    echo "隔离布局已生成：$stage；未创建账号或启动服务。"
    exit 0
fi

systemctl daemon-reload
systemctl enable "${services[@]}"
systemctl restart "${services[@]}"
for _ in $(seq 1 20); do
    if curl -fsS --max-time 2 -o /dev/null http://127.0.0.1:8099/kemo-index.json \
        && curl -fsS --max-time 2 -o /dev/null http://127.0.0.1:8100/admin/api/session \
        && curl -fsS --max-time 2 -o /dev/null http://127.0.0.1:8101/submit/api/config; then
        echo "三服务已就绪。接入 TLS 与备份恢复流程见 deploy/README.md。"
        exit 0
    fi
    sleep .5
done
echo "未确认三服务全部就绪。请运行 systemctl status ${services[*]}。" >&2
exit 1
