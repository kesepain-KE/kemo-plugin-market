# 能力市场发布台：部署、备份和正式包接入

## 在新内容根部署

在 Debian/Ubuntu 准备 Python 3.10+、python3-venv、curl 和 systemd。确定实际主机、HTTPS 站点根地址、备份盘，以及是否开放投稿后，再手工执行：

    sudo ./deploy/install.sh --base-url https://market.example.com

用真实域名替换示例。脚本装代码到 /opt/kemo-capability-market，依赖放在同目录的 .venv。已有 YAML 凭据、内容根和包体不会被覆盖。若旧网关服务仍占用 8099，脚本会停止安装，不停旧服务或迁移数据。新旧市场应使用独立内容根。

| 单元 | 回环 | 允许访问 |
| --- | --- | --- |
| kemo-market-public | 127.0.0.1:8099 | 独立只读用户，只读 public/；不读配置、审核状态、私有包 |
| kemo-market-admin | 127.0.0.1:8100 | 管理用户，读写市场内容根 |
| kemo-market-submit | 127.0.0.1:8101 | 与 admin 同 UID；systemd 将写入收窄到锁、暂存和投稿目录，遮蔽审核状态、管理日志、已审包和空间外的管理预览 |

投稿与管理没有独立 UID。投稿 API 只读取凭随机 ID 授权的单条脱敏回执，不读 state.json。对于不走 systemd 的手工运行，不能视为获得同样的系统级隔离。

将 nginx-location.conf 放入专用 TLS server 块。默认不开启公网投稿；若需要启用，解除 /submit/ 段注释，请确认 Nginx 覆盖 X-Real-IP 并保持该 location 不记录请求路径。使用 Agent 可直接读取的 HTTPS 地址，不允许反代 3xx 或 SPA 兜底。管理端不接入公网，使用：

    ssh -L 8100:127.0.0.1:8100 <服务器>
    # 浏览器打开 http://127.0.0.1:8100/admin/

生产凭据 /etc/kemo-market-admin.yaml 为 0600，由 systemd LoadCredential 传给 admin。凭据 YAML 有 token 和 session_secret 两个值（会话密钥至少 32 字节）；保留旧配置时不要把真实值提交或发到聊天里。首版不做发布方签名或自动恶意代码扫描。

上线后验收：

    python -m kemo_plugin_market verify --url https://market.example.com/kemo-index.json

该命令不跟随重定向，检查公网 HTTPS、索引、每个 ZIP 的摘要和包内清单。本地隔离实验可显式使用 --local 加 HTTP 回环；它不改变 Agent 的公网/SSRF 规则。

## 覆盖升级

备份内容根，在维护窗口先停止三个能力市场服务，再按上面的命令运行新版安装器。安装器发现任一能力市场服务仍在运行时会退出，不会替你停止服务。隔离演练可使用 `bash deploy/install.sh --stage <目录> --base-url <HTTPS 根地址>`，不会操作 systemd。

安装器复用现有 `.venv`，在应用目录下暂存并校验新版文件，再整体替换 `kemo_plugin_market/`，不把已下线模块或静态资源带入新版。旧代码与依赖清单保存在安装输出指明的 `.code-backup-*` 目录，不自动清理。替换失败时尝试恢复旧代码；如果进程被强制终止，先确认安装进程已结束并检查备份，再在停机状态移走残留的 `.code-install.lock` 标记后恢复或重试。备份只包含代码和旧依赖清单，回退时无需移动 `.venv`、凭据、内容根或包体。

## 备份与恢复

停 admin 与 submit，等待当前写入结束后再备份。静态进程可继续读最后一份成功索引。备份以下项目到权限受限的独立卷：

- 内容根 market.yaml、private/state.json、private/submissions/、packages/、public/ 与 private/logs/。
- /etc/kemo-market-admin.yaml，单独加密保存；不要和源码或公开视频一起分发。
- 已使用的发布台代码版本。private/staging/ 是短期预览和构建区，不备份；预览可重新上传。

备份期间不要同时替换 public/ 的下属目录。恢复到新的空内容根，先按原权限恢复文件，检查 schema 为 2，使用同代码版本运行 build --check。让独立静态服务读取恢复后的 public/，运行 verify 比对所有索引和 ZIP；确认后再切换生产内容根、重启三服务。旧根保留到验收，不覆盖或删除原始数据。恢复不能用旧网关 schema 替换能力市场状态。

当上架或下架触发的构建失败时，保留最后的公网索引和包。管理台会显示期望状态与实际公开状态；修复摘要、存在性或文件系统问题后重建。不要仅凭 state.json 中的 published 字样判断公网已更新。公网包如未被当前索引引用则不可下载，磁盘仍保留不可变副本。手工垃圾清理不属于发布流程。

## 正式 Kemo 发行包

导出后在消费方发版流程手工审核和同步：

    python deploy/pack.py --check
    python deploy/pack.py --output kemo-market-publisher-1.2.1.zip

ZIP 唯一顶层目录为 market_publisher/，含发布台源码、静态资源、安装示例、样例生成器、示例索引、依赖声明及 Apache-2.0 许可；不包含实际凭据、线上索引、投稿、ZIP 包体或运行数据。

Kemo 侧后续只需把审核后的 market_publisher/ 源码纳入 deploy/pack.py 的发行白名单；排除 data/、.venv/、缓存、真实配置、凭据与运行产物。若手工提供发行目录下的 data/，在部署策略与更新器中保护该路径，不能随代码回滚或覆盖。更推荐实际数据留在独立内容根。此交付没有改 Kemo 的打包脚本，主进程不会启动发布台，也不增加 Web worker。补齐消费方白名单前，本 ZIP 就是独立交付物。
