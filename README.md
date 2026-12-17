# Enterprise Agent

企业级 Agent：每个员工一个 Agent，以员工本人身份调用内部系统。
架构设计见 [enterprise-agent-architecture.md](enterprise-agent-architecture.md)。

## 模块

| 目录 | 说明 |
|------|------|
| `mock_internal/` | 模拟内部系统：用户与 OAuth 认证、审批、文档库与 RAG |
| `agent_core/` | Agent 核心：身份服务、凭证 vault、session、run 队列、tool loop |
| `gateway/` | 连接模块：统一 adapter、外部身份映射、绑定流程 |
| `clients/cli/`、`clients/web/` | 命令行与 Web 聊天客户端（同一 adapter） |
| `common/` | 共享契约（统一消息协议等） |

> 各模块按实施计划（架构文档 §10）逐步补充，当前处于起步阶段。

## 环境要求

- Python 3.12（由 [uv](https://docs.astral.sh/uv/) 管理）
- Node.js 20+（Web 前端）

## 快速开始

```bash
uv sync                      # 按 uv.lock 安装 Python 依赖
cp .env.example .env         # 配置 LLM（见下）
```

## 配置

通过环境变量配置，不要把 key 提交到仓库：

```
LLM_BASE_URL=   # OpenAI 兼容接口地址
LLM_API_KEY=
LLM_MODEL=
EMBED_MODEL=
```
