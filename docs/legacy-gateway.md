# 旧网关插件市场兼容说明

本文对应 `kemo-adapter-api` 的高级插件市场，不是 Kemo Agent 能力市场的默认用法。旧模式必须显式传入 `--mode legacy`，并使用独立内容根。

## 适用合同

- 包清单：ZIP 根目录的 `plugin.yaml`
- 公网索引：`index.json`，顶层为 `plugins[]`
- 条目字段：`id`、`name`、`version`、`url`、`sha256`、`summary`、`author`、`category`、`capabilities`、`compatibility`

网关 HTTP 客户端不跟随重定向，任何 3xx 都会被视为源不可用。索引未知字段、大写摘要、非法版本或重复条目都会导致整个源校验失败。反向代理不得把 404 渲染为 HTML 200，也不要添加目录索引或 SPA 兜底。

## 初始化与打包

```bash
git clone https://github.com/kesepain-KE/kemo-plugin-market.git
cd kemo-plugin-market
python -m pip install -r requirements.txt

mkdir -p /srv/kemo-plugin-market/packages
cp examples/market.yaml /srv/kemo-plugin-market/market.yaml
```

编辑 `market.yaml`，把 `base_url` 改成实际站点根地址。`packages_dir` 默认是 `packages`，`overrides` 可按插件 ID 补充市场展示元数据。

插件包应直接包含 `plugin.yaml`，不要再套一层目录。若本机有对应版本的网关源码，可使用其 CLI 检查与打包：

```bash
python -m gateway.plugins check <插件目录>
python -m gateway.plugins pack <插件目录> <输出文件>.zip
cp <输出文件>.zip /srv/kemo-plugin-market/packages/
```

## 生成索引

```bash
python -m kemo_plugin_market build --mode legacy --root /srv/kemo-plugin-market
```

首次构建会创建 `market-state.json`，并把已有合法 ZIP 登记为上架。之后手工复制的新 ZIP 不会自动进入索引；应通过管理端上传，或显式登记发布状态。

- `--dry-run`：打印索引，不写盘。
- `--check`：只校验，不写盘。

索引限制为 2 MiB、500 个条目，单包与展开大小遵循当前静态服务的安全限制。

## 启动与反向代理

```bash
python -m kemo_plugin_market serve --mode legacy --root /srv/kemo-plugin-market --port 8099
```

服务只监听 `127.0.0.1`。旧站点继续使用自己的 systemd 与反向代理，不要混用能力市场的三进程安装器。反代至少保留：

```nginx
proxy_intercept_errors off;
proxy_buffering off;
# 不要 try_files 兜底，不要目录索引
```

在网关管理界面添加插件源：

```text
https://你的域名/index.json
```

私网或本机测试地址需要在网关来源配置中显式允许私网。旧网关来源没有自定义请求头、查询参数或 URL 凭据入口；私有市场只能依靠网络隔离、来源白名单或不可猜测路径，不能把 SHA-256 当作访问控制。

## 管理服务

```bash
python -m kemo_plugin_market admin --mode legacy --root /srv/kemo-plugin-market --credentials ./admin.yaml
```

打开 `http://127.0.0.1:8100/admin/`。管理服务提供包列表、上传预览与确认、配置、索引构建、线上验证和日志。所有写操作要求会话、CSRF 与当前 revision，令牌不得进入 URL 或日志。

下架只改变状态并保留 ZIP，必须成功重建索引后才会从公网消失。已发布包必须先下架并确认索引不再引用，之后才允许删除 ZIP。管理服务不会执行包内 Python，也不会安装依赖。

## 验证

```bash
python -m kemo_plugin_market verify --mode legacy --url https://你的域名
```

验证依次检查索引可达、结构合法、ZIP 可下载和摘要一致。

## 与能力市场的区别

| 项目 | 旧网关模式 | Agent 能力市场 |
|---|---|---|
| 启动参数 | `--mode legacy` | 默认 Agent 模式 |
| 包清单 | `plugin.yaml` | `kemo-package.json` |
| 索引 | `index.json` / `plugins[]` | `kemo-index.json` / `packages[]` |
| 组件 | 单插件包 | `components/*.zip`，支持八类组件 |
| 安装执行者 | 旧网关 | 用户自己的 Kemo Agent |

两种模式可以并存，但必须使用不同内容根、状态文件与部署配置。
