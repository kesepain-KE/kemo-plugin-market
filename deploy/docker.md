# Docker 部署

本目录提供独立 Docker 镜像与 Compose 配置，适合已有 Docker 的 Ubuntu 服务器。默认只启动公网只读服务；管理端与投稿端通过 profile 按需启动。

## 1. 准备目录与配置

把发布台源码或发行 ZIP 解压到服务器，例如：

```bash
mkdir -p /home/kesepain/apps/kemo-plugin-market
# 将 market_publisher/ 下的内容放入该目录
cd /home/kesepain/apps/kemo-plugin-market
cp deploy/.env.example .env
mkdir -p secrets
cp deploy/secrets/admin.yaml.example secrets/admin.yaml
chmod 600 .env secrets/admin.yaml
```

编辑 `.env`，把 `MARKET_BASE_URL` 改成用户 Kemo 可访问的 HTTPS 站点根地址。管理凭据至少包含：

```yaml
token: 随机管理令牌
session_secret: 至少三十二字节的独立随机密钥
```

不要把 `.env` 或 `secrets/` 提交到 Git。容器以 UID/GID `10001` 运行，`secrets/admin.yaml` 的属主也应为 `10001:10001`，权限保持 `0600`，否则管理端会因无法读取凭据而拒绝启动。可由管理员执行 `sudo chown 10001:10001 secrets/admin.yaml`。

## 2. 构建并启动

```bash
docker compose -f deploy/compose.yaml --env-file .env build
docker compose -f deploy/compose.yaml --env-file .env up -d
docker compose -f deploy/compose.yaml --env-file .env ps
curl -fsS http://127.0.0.1:8099/kemo-index.json
```

`init` 是一次性任务，负责创建内容根结构并生成初始索引。Compose 数据卷 `kemo-market-publisher-data` 保存状态、投稿、包体与公网索引，重建容器不会删除数据。

默认公网只读服务显式绑定 `0.0.0.0:8099`，可由局域网或 WireGuard 直接访问；公网可达性取决于路由器端口转发。当前 Compose 使用 `network_mode: host`，由应用自身控制绑定；这样可避开服务器 1Panel 对“宿主回环 DNAT 到容器 IP”流量的 raw 防火墙丢弃规则。host 网络会削弱容器网络隔离。管理端与投稿端默认不启动；本部署配置显式绑定 `0.0.0.0:8100` 和 `0.0.0.0:8101`，仅应在可信局域网或受保护的反代后使用：

```bash
# 管理端：全接口 8100，使用强管理令牌，不要直接暴露到公网
docker compose -f deploy/compose.yaml --env-file .env --profile admin up -d

# 投稿端：全接口 8101，公网开放前需配置 HTTPS 反代与防滥用措施
docker compose -f deploy/compose.yaml --env-file .env --profile submit up -d
```

## 3. 安全边界

当前 Compose 使用同一镜像、同一 UID 和同一数据卷，依靠进程路由与只读根文件系统隔离，**不等同于 systemd 部署的三个独立账号权限隔离**。公网服务代码只放行索引和当前索引引用的 ZIP，不提供管理或投稿路由。

所有服务均启用：

- `read_only: true`
- `cap_drop: ALL`
- `no-new-privileges:true`
- 非 root 用户 `10001`
- 仅 `/tmp` 可写 tmpfs
- Compose 中的三个服务均显式绑定 `0.0.0.0`；命令行默认值仍为回环，公网暴露由部署者负责

需要更强隔离时，沿用 systemd 部署，或将 public 改为独立只读卷/账号。

## 4. 备份与恢复

备份整个命名卷，以及 `.env` 和 `secrets/admin.yaml`：

```bash
docker run --rm \
  -v kemo-market-publisher-data:/data:ro \
  -v "$PWD/backups:/backup" \
  alpine:3.20 tar czf /backup/market-data-$(date +%Y%m%d-%H%M%S).tar.gz -C /data .
```

凭据备份需单独加密，不要与公开源码一起分发。恢复到空卷时先停止服务，将备份解压到卷中，再执行 `docker compose -f deploy/compose.yaml --env-file .env up -d`。

## 5. 升级

```bash
git pull
docker compose -f deploy/compose.yaml --env-file .env build
docker compose -f deploy/compose.yaml --env-file .env up -d
```

镜像构建不触碰命名卷。生产升级仍需维护窗口；不要在公网请求或审核写入高峰期切换容器。

## 6. 验证

本地回环：

```bash
docker compose -f deploy/compose.yaml --env-file .env exec public python -m kemo_plugin_market verify --local --url http://127.0.0.1:8099/kemo-index.json
```

公网反向代理只放行 `/kemo-index.json` 与 `/packages/*.zip`，不要重定向、目录列表或 SPA 兜底。投稿默认关闭；确认防滥用措施后再启用 `/submit/`。管理端不要接入公网。
