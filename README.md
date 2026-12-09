# kemo-plugin-market

<p align="center">
  <strong>简体中文</strong> · <a href="README.en.md">English</a>
</p>

<p align="center">
  <strong>面向 Kemo 生态的能力市场发布与分发基础设施。</strong>
</p>

<p align="center">
  接收、校验并审核能力包，生成不可变的公网索引，<br>
  让知识库、技能、工具、子智能体与超级工作流被稳定发现、审阅和安装。
</p>

<p align="center">
  <a href="version.json"><img src="https://img.shields.io/badge/version-1.2.1-00a98f" alt="version 1.2.1"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%2B-3776ab" alt="python"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-green.svg" alt="license"></a>
  <a href="deploy/README.md"><img src="https://img.shields.io/badge/guide-deployment-0ea5e9" alt="部署说明"></a>
</p>

> 只想先跑起来？[跳到快速开始](#快速开始)

---

## 能力被发布，也应当被审慎接住

Kemo 的能力可以来自不同地方：一份长期维护的知识库、一个 skills 工作流、一组插件工具，或由多种组件组合而成的超级工作流。

真正困难的不是把文件传上去，而是让整个过程保持可信：

- 这个包是什么，包含哪些组件？
- 它会安装到哪里，需要哪些权限？
- 当前版本是否已经审核，能否被覆盖？
- 公网索引和下载内容是否一致？
- 下架之后，用户还能不能拿到旧包？

`kemo-plugin-market` 就是 Kemo 生态中负责这件事的发布台。它把投稿、静态校验、人工审核、版本发布和公网分发连成一条清晰链路，同时把安装留给用户自己的 Kemo Agent。

它不是另一个智能体，也不接管 Kemo 的运行时。它是能力进入生态之前的一道发布关口。

---

## 它在 Kemo 生态中的位置

```text
维护者 / 第三方提交者
        │
        ▼
投稿与管理服务 ──► 私有审核状态 ──► 不可变能力包
        │                                  │
        └──────────────────────► 原子构建公网索引
                                           │
                                           ▼
                                  公网只读索引与 ZIP
                                           │
                                           │ HTTPS
                                           ▼
                                  用户的 Kemo Agent
                                           │
                                  预览 · 问卷 · 确认
                                           │
                                           ▼
                                    用户自己的安装目录
```

三个进程各守一段边界：

| 进程 | 职责 | 不做什么 |
|---|---|---|
| 管理服务 | 登录、上传预览、审核、发布、下架、诊断 | 不暴露公网，不执行包代码 |
| 投稿服务 | 接收第三方投稿并返回脱敏回执 | 不读取审核状态，不返回他人投稿 |
| 公网服务 | 只读分发 `kemo-index.json` 与索引引用的 ZIP | 不重定向、不列目录、不提供管理接口 |

Kemo 主框架只通过 HTTP 读取索引，不 import 发布台代码，也不启动发布台进程。

---

## 它可以做什么

| 能力 | 说明 |
|---|---|
| 八类能力包 | 知识库、子智能体、工具、技能、感知、拓展、消息路由与超级工作流 |
| 静态合同校验 | 校验 ZIP 路径、组件清单、安装目标、问卷、权限、网络域与兼容范围 |
| 人工审核 | 投稿与审核状态分离，审核通过不等于立即发布 |
| 不可变版本 | 同一能力版本不可覆盖，历史版本与原始包体保留 |
| 原子索引发布 | 先构建并校验，再切换公网索引；失败不破坏上一份可用索引 |
| 公网只读分发 | 只服务当前索引引用的包，未被引用的包不能通过公网路由下载 |
| 端到端验证 | 检查索引可读、条目合法、ZIP 可下载、摘要与包内清单一致 |
| 三进程部署 | 管理、投稿与公网服务分离，提供 systemd、Nginx 与备份恢复示例 |

发布台不安装依赖、不运行组件 Python、不执行安装钩子，也不对包行为作安全背书。SHA-256 保证分发字节一致，不证明作者身份或代码无害。

---

## 快速开始

需要 Python 3.10+。先在隔离目录体验，不要直接使用生产内容根。

### 安装依赖并初始化

```bash
python -m pip install -r requirements.txt
python -m kemo_plugin_market init --root ./market --base-url https://market.example.com
```

`base_url` 是用户 Kemo 能访问的 HTTPS 站点根地址。本地开发可先使用占位域名，正式发布前改为真实地址。

### 启动三个服务

分别打开三个终端：

```bash
# 公网只读服务，默认 127.0.0.1:8099
python -m kemo_plugin_market serve --root ./market/public

# 管理服务，默认 127.0.0.1:8100
python -m kemo_plugin_market admin --root ./market --credentials ./admin.yaml

# 投稿服务，默认 127.0.0.1:8101
python -m kemo_plugin_market submit --root ./market
```

管理凭据使用 YAML：

```yaml
token: 替换为足够随机的管理令牌
session_secret: 替换为至少三十二字节的独立会话密钥
```

凭据权限设为 `0600`，不要提交到仓库、写进 URL 或输出到日志。生产环境由 systemd `LoadCredential` 提供，见[部署说明](deploy/README.md)。

### 生成并发布样例

```bash
python examples/build_sample.py field-notes-1.0.0.zip
```

打开 `http://127.0.0.1:8100/admin/`，上传样例 ZIP，完成审核后再明确发布。也可以把同一 ZIP 提交到 `http://127.0.0.1:8101/submit/`，体验第三方投稿流程。

### 验证分发结果

保持公网服务运行：

```bash
python -m kemo_plugin_market verify --local --url http://127.0.0.1:8099/kemo-index.json
```

`--local` 只用于隔离验收。公网必须使用真实 HTTPS 地址，且不能带 `--local`。

---

## 管理台

管理台围绕真实的发布过程组织：

- **概览**：待审核队列、最近活动与索引健康；
- **投稿审核**：查看包摘要、组件、权限、网络域、问卷预览与提交者信息；
- **能力包**：按包查看历史版本、发布状态与下架操作；
- **索引与诊断**：构建、验证、日志与存储检查；
- **设置**：发布地址、投稿限流与基础配置。

审核详情使用独立页面。所有写操作要求登录会话、CSRF 和当前状态 revision；已发布版本不能原地编辑或覆盖。

---

## 合同与消费方

当前默认面向 Kemo Agent 2.1 的能力市场合同：

- 公网索引：`kemo-index.json`，顶层包含 `schema_version` 与 `packages[]`；
- 包清单：ZIP 中的 `kemo-package.json`；
- 组件包：`components/*.zip`；
- 标签：索引和包内清单的 `tags` 去重后须一致；「其他」可与已有能力类型组合；
- 只读方法：带「其他」标签的单组件知识库或技能包可用 `method.document` 指向组件内的 UTF-8 `.md` 或 `.txt`（最多 64 KiB）。公网索引只发布元数据，工具声明不授予执行权限。含方法的索引须配套支持该字段的 Agent 2.2.0；
- 普通问卷与密钥问卷分开声明；
- 密钥只能写入包专属的 `private/` 数据目录。

[合同快照](kemo_plugin_market/contract-snapshot.yaml) 记录了消费端源文件的 SHA-256。快照建立时这些 Agent 文件尚未被 Git 跟踪，因此 `source_commit` 为空；不能把发布台仓库 HEAD 当成消费方来源提交。

本仓库 CI 使用本地样例与黄金索引。提供匹配的 Agent 工作树后，可额外执行消费端联调：

```bash
KEMO_AGENT_SOURCE=/path/to/kemo-agent python -m pytest tests/test_agent_integration.py
```

---

## 旧网关兼容模式

原有的 `plugin.yaml`、`plugins[]` 与 `index.json` 仍受支持，但必须显式使用 `--mode legacy`。旧模式面向 `kemo-adapter-api` 的高级插件市场，不与 Agent 能力市场共用内容根或发布状态。

完整命令、索引格式与部署边界见[旧网关兼容说明](docs/legacy-gateway.md)。

---

## 项目结构

```text
kemo_plugin_market/
├── agent_contract/     Agent 能力包、组件与索引的静态合同
├── capability.py       审核状态、不可变包与原子发布
├── intake.py           投稿、预览、回执与限流配置
├── publisher_http.py   管理服务与投稿服务
├── public_verify.py    公网索引、下载与包体验证
├── server.py           公网只读服务
deploy/
├── install.sh          安装与覆盖升级
├── kemo-market-*.service 三进程 systemd 单元
├── nginx-location.conf 反向代理示例
└── pack.py             发行包构建
examples/
└── build_sample.py     样例能力包生成器
tests/                  合同、审核、发布、部署与消费端联调测试
```

测试不依赖真实服务或真实用户。开发方式：

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

---

## Kemo 生态

`kemo-plugin-market` 不是一座孤岛。它与几个独立维护的项目协作，各自守住清晰的边界：

- [kemo-agent](https://github.com/kesepain-KE/kemo-agent)

  面向新一代个人智能基础设施的本地多用户 Agent Runtime。它消费能力市场索引，负责向用户展示、收集问卷并完成本地安装。

- [kemo-adapter-api](https://github.com/kesepain-KE/kemo-adapter-api)

  Kemo 统一模型网关。旧网关插件市场模式仍可作为它的高级插件源。

- [kemo-graph](https://github.com/kesepain-KE/kemo-graph)

  面向 Kemo 生态的本地图谱与检索基础设施。其知识库能力可以通过能力包进入用户工作空间。

- [kemo-agent-app](https://github.com/kesepain-KE/kemo-agent-app)

  kemo-agent 的 Android 生态客户端，通过桥接通道使用对话、任务、文件与运行状态。

它们可以分别独立使用，也可以在同一套个人智能基础设施中各司其职。

---

## 当前状态与边界

当前版本 **1.2.1**。正常覆盖升级已实现代码暂存校验、整体替换、旧代码备份和失败回滚；生产升级仍需维护窗口。

发布台静态校验能力包结构，不是恶意代码沙箱。第三方投稿不代表官方背书，安装前仍应审阅权限与来源。

生产部署、备份恢复、投稿开放与凭据管理见[部署说明](deploy/README.md)；已有 Docker 的 Ubuntu 服务器可使用 [Docker Compose 部署](deploy/docker.md)。

---

## 主要维护者

[@kesepain](https://github.com/kesepain-KE)

---

## 参与贡献

欢迎提交问题、使用反馈、文档改进与功能建议。提交 Pull Request 前请说明变更目的、影响范围与验证方式。

---

## 开源协议

本项目基于 [Apache License 2.0](LICENSE) 开源。
