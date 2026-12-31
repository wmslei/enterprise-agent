# Enterprise Agent

企业级 Agent：每个员工一个 Agent，以员工本人身份调用内部系统。
架构设计见 [docs/architecture.md](docs/architecture.md)。

## 模块

| 目录 | 说明 |
|------|------|
| `mock_internal/` | 模拟内部系统（OA / HR 两套）：用户与 OAuth 认证、审批、文档库与 RAG |
| `control_plane/` | 控制面（业务层，:8003）：多系统身份绑定、凭证 vault、入站路由、agent 事件消费、审批卡、出站投递 |
| `agent_core/` | Agent 执行面（:8000）：session、run 队列、tool loop（身份/vault 已迁至控制面） |
| `gateway/` | 网关模块：外部身份映射、绑定流程、渠道选择；`adapters/simple_chat/` 为简单聊天 adapter，`adapters/feishu/` 为飞书渠道（长连接，配置 `FEISHU_APP_ID`/`FEISHU_APP_SECRET` 启用，见 docs/11） |
| `clients/cli/`、`clients/web/` | 命令行与 Web 聊天客户端（连 simple_chat adapter） |
| `common/` | 共享契约（webhook 事件、操作 API 数据结构） |

> 实现状态：目标架构（控制面化）与多内部系统支持（OA + HR，见
> [docs/10-multi-system.md](docs/10-multi-system.md)）均已落地——四服务与
> CLI/Web 客户端均可用，端到端验收在 `tests/e2e/`；实施规划与阶段验收见
> [docs/06-implementation-plan.md](docs/06-implementation-plan.md)，模块实现细节见
> docs/07–10。

## 文档

- [架构设计](docs/architecture.md)：总体架构与设计原则
- [docs/00-contracts.md](docs/00-contracts.md)：模块间契约（webhook、操作 API、OAuth 绑定）
- [docs/01-mock-internal.md](docs/01-mock-internal.md)：模拟内部系统（认证、审批、文档检索、事件推送）
- [docs/02-gateway.md](docs/02-gateway.md)：网关模块（映射 A、绑定流程、渠道选择、simple_chat adapter）
- [docs/03-agent-core.md](docs/03-agent-core.md)：Agent 核心（身份与 vault、session 与 run、工具、Pending Action、确定性工作流、审计）
- [docs/04-clients.md](docs/04-clients.md)：CLI 与 Web 客户端（重连补发、确认卡片渲染、纯文本安全、验收清单）
- [docs/05-target-architecture.md](docs/05-target-architecture.md)：目标架构（控制面化演进：纯服务端 Agent、前端契约、MCP 配置与 session_id 实时解析）
- [docs/06-implementation-plan.md](docs/06-implementation-plan.md)：实现规划（v1 范围切片、模块拓扑、阶段任务与验收标准）
- [docs/07-agent-impl.md](docs/07-agent-impl.md)：Agent 实现（v1）——schema、DB run 队列、事件 emitter、MCP host
- [docs/08-control-plane-impl.md](docs/08-control-plane-impl.md)：控制面实现（v1）——搬表、入站路由、事件消费、MCP server、HITL
- [docs/09-gateway-impl.md](docs/09-gateway-impl.md)：Gateway 改造（v1）——纯渠道网关、hub_outbox、绑定流切换
- [docs/10-multi-system.md](docs/10-multi-system.md)：多内部系统支持（工号锚点、按系统绑定/授权、工具与 webhook 拆分、配置注册）
- [docs/11-feishu-channel.md](docs/11-feishu-channel.md)：飞书渠道（长连接接入、卡片与回调、群聊 @bot 规则、平台侧配置）

## 环境要求

- Python 3.12（由 [uv](https://docs.astral.sh/uv/) 管理）
- Node.js 20+（Web 前端）

## 快速开始

```bash
uv sync                      # 按 uv.lock 安装 Python 依赖
cp .env.example .env         # 配置 LLM（见下）

# 模拟内部系统（已实现）
uv run python -m mock_internal.seed                                  # 重置并载入演示数据
uv run uvicorn mock_internal.app:app_factory --factory --port 8001   # 管理页 http://localhost:8001/admin（admin / ChangeMe123!）

# 控制面（业务层：身份绑定、vault、事件路由；默认 LLM 无关）
uv run uvicorn control_plane.app:app_factory --factory --port 8003

# gateway-back（业务路由层：绑定状态机/会话/配额/出入站，docs/13）
uv run uvicorn gateway_back.app:app_factory --factory --port 8004

# Agent 执行面（默认 LLM_PROVIDER=mock 可无 key 演示；配置 .env 中 LLM_PROVIDER=openai_compat + key 后使用真实模型）
uv run uvicorn agent_core.app:app_factory --factory --port 8000

# 网关模块 front（simple_chat 渠道；客户端通过它收发消息）
uv run uvicorn gateway.app:app_factory --factory --port 8002

uv run pytest                # 运行测试
```

## Web 客户端（clients/web）

```bash
cd clients/web
npm install
npm run dev                  # 开发模式，/chat 代理到 localhost:8002（含 WebSocket）
```

浏览器打开 http://localhost:5173 ：注册/登录（用户名密码即 chat 账号），发消息即可对话。
未绑定时先发一条消息，会收到绑定内部账号的引导卡片。

生产/演示部署（同源，无 CORS）：

```bash
cd clients/web && npm run build
CHAT_STATIC_DIR=$PWD/clients/web/dist uv run uvicorn gateway.app:app_factory --factory --port 8002
# 访问 http://localhost:8002/
```

前端测试：`npm run test`（vitest，覆盖 ws/store 纯逻辑：重连补发、去重、卡片更新、16KB 拦截等）。

## CLI 客户端（clients/cli）

```bash
uv run python -m clients.cli --server http://localhost:8002
```

首次使用交互式登录/注册（密码不回显），token 保存在 `~/.enterprise-agent/cli.json`（权限 0600）。
每行输入即一条消息；本地命令以 `:` 开头：`:quit` 退出、`:history [n]` 拉历史、
`:y` / `:n` / `:a <序号>` 操作最近一张确认卡片（danger 按钮需二次确认）。
服务端命令（`/unbind`、`/stop`）原样作为普通消息发送。`--logout` 清除本地 token。

## 配置

通过环境变量配置，不要把 key 提交到仓库。完整变量及注释见
[.env.example](.env.example)；关键项：

```
LLM_BASE_URL=   # OpenAI 兼容接口地址（agent_core）
LLM_API_KEY=
LLM_MODEL=
OAUTH_SYSTEMS_JSON=   # 内部系统注册（必填，缺失/畸形启动即失败；本地演示用 mock 默认值即可）
DEFAULT_BIND_SYSTEM=  # /oauth/bind 未带 system 参数时的默认系统（默认 hr）
```
