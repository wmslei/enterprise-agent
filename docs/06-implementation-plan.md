# 06 · 实现规划：v1 范围与阶段任务

> 本文把 [05-target-architecture.md](05-target-architecture.md)（下称 **05**，
> 定模块间契约）落成可执行的实现切片与任务排序。模块**内部**实现文档
> 随阶段按需产出（编号自 07 起，时机 = 对应阶段开工前）。
> 整理日期：2026-12-21。

---

## 1. v1 目标与非目标

**目标**：按 05 的模块划分实现最小闭环——

- 场景：simple_chat 简单聊天（connection 现有 adapter），用户消息 →
  agent run → 工具调用（RAG、审批）→ 回复；
- 必备能力：**RAG**（mock_internal docs 检索）+ **审批 HITL**（决策卡，
  05 §4.1 路径）；
- 契约全量按 05 落地：命令面（§5.1）、事件面（§5.2/§5.5）、
  工具面与控制面 MCP（§6/§7）；agent run 队列（§4.3）。

**非目标**（v2+）：

| 项 | 说明 |
|---|---|
| 飞书等真实渠道 | connection 只保留 simple_chat adapter，渠道适配层留扩展点 |
| 第三方 MCP | 05 §6.5 v1 不适用；注册表硬编码控制面 MCP 一个 |
| SSE 流式输出 | 05 §8 升级路径已留，P4 做 |
| 治理四件套落地 | 05 §12 保持设计态，P5 做 |
| 多租户 / 多 agent / 可视化编排 | 不在本项目范围 |

## 2. v1 模块拓扑

| 模块 | 包 | 端口 | v1 职责（不变量引 05 对应节） |
|---|---|---|---|
| agent | `agent_core`（演化） | 8000 | session store、run 队列、run loop、builtin GENERAL 工具、MCP host、事件 webhook 推送；**无用户概念、不持用户凭证**（§3） |
| 控制面 | `control_plane`（**新建**） | 8003 | agent_user↔session 映射、OAuth/vault、入站路由（无状态转发）、HITL、审计、**内嵌 MCP server**（session_id 实时解析，§7）；不碰 open_id（§4.2） |
| connection | `connection`（改造） | 8002 | simple_chat 渠道网关、open_id↔agent_user 映射、绑定引导（限流）；OAuth 迁出（§4.2） |
| 模拟内部系统 | `mock_internal`（保留） | 8001 | 认证、审批、文档检索（RAG 底座）、事件推送——v1 接口基本不动，工具语义包装在控制面 MCP 侧 |
| 客户端 | `clients/`（保留） | — | cli/web 调试入口 |
| 公共契约 | `common`（扩充） | — | 事件信封、命令面 API schema、签名（`common/signing.py` 复用） |

`control_plane` 建议包结构：

```
control_plane/
  api/            # 对 connection 的入站 webhook、/oauth/bind、confirm
  mcp_server/     # §7 session_id 解析 + tools/list 过滤 + 工具代理
  vault/          # 用户凭证保管（迁自 agent_core/identity/vault.py）
  identity/       # bind_oauth、agent_user 管理（迁自 agent_core/identity/）
  approvals/      # pending_actions、决策卡（迁自 agent_core/handlers/approvals.py）
  consumers/      # agent 事件消费（幂等去重、渲染决策）
  internal/       # 内部系统 client（迁自 agent_core/clients/）
```

## 3. 阶段任务与验收标准

对应 05 §10 的 P1–P3；P4/P5 归 v2。每阶段保持现有测试可跑、服务可
独立启动；A/B 阶段允许新旧路径并存（灰度开关）。

### Phase A：骨架拆分（= P1）

- 新建 `control_plane` 服务骨架：配置、健康检查、HMAC 验签（复用
  `common/signing.py`）；
- **迁移**（移动代码 + 改接线，不重写逻辑）：
  `agent_core/identity/`（bind_oauth、vault、service）→ `control_plane/identity|vault`；
  `agent_core/handlers/approvals.py` → `control_plane/approvals`；
  `agent_core/clients/`（internal client）→ `control_plane/internal`；
- agent 删除 identity/、handlers/ 业务部分；session 只存 session_id，
  用户映射移控制面（§3.1）；
- agent 事件 webhook emitter（outbox + 重试 + 幂等 event_id）落地；
  控制面 `consumers/` 开始消费事件；
- connection 的 OAuth 回调、绑定激活改指向控制面（confirm 接口形态同
  现有 confirm_binding）。

**验收**：agent_core 不再持任何用户凭证；简单聊天链路（新路径）端到端
可用；现有单测/契约测试中涉 identity 的改指控制面后全绿。

### Phase B：工具面 + run 队列（= P2）

- `control_plane/mcp_server/`：验 agent 服务凭证 → session_id →
  agent_user → **实时**授权校验 → vault 凭证调内部系统（§7.1）；
  run 内 session→user 缓存（§7.3）；tools/list 按解析用户过滤；
- 审批工具（propose_approval_decision 等）、RAG 检索工具 MCP 化；
- agent：MCP host + 配置注册表（硬编码控制面 MCP，`auth: session`，
  §6.1）；删除内置业务工具，只留 GENERAL；
- agent run 队列（§4.3）：DB 持久化、认领式出队、per-session 深度 3、
  队满 429 queue_full、`run.queued` 事件。

**验收**：agent 内置工具只剩通用能力；聊天 + RAG + 审批三场景端到端
通过；队列并发测试（同 session 单 run、排队、深度上限、429）。

### Phase C：契约固化（= P3）

- 消息端点定稿 `POST /sessions/{session_id}/messages`（幂等键、409/429
  语义，§5.1）；
- 事件类型按 §5.2 定稿（含心跳 ≥30s、`run.authorization_lost` 可无前置
  run.started）；回放对账 `GET /runs/{run_id}/events?after_seq=N` 落地；
- 控制面成为唯一事件消费方；connection 退化为纯渠道网关；
- 授权失效双时点（§5.4）：控制面收消息即校验（快速路径）+ run 内实时
  解析兜底；reauth 引导卡。

**验收**：渠道消息全链路经控制面；契约测试覆盖回放/心跳/幂等/重连
补发；模拟 webhook 丢失的对账演练通过。

### Phase D：收尾

- e2e 场景按新拓扑重写（`tests/e2e/`）；
- README 快速开始、`architecture.md` 增补目标架构落地状态；
- 各模块实现文档补齐（见 §4）。

## 4. 文档产出节奏

| 文档 | 内容 | 状态 |
|---|---|---|
| 本文（06） | v1 切片 + 阶段任务 + 验收 | ✅ |
| [07-agent-impl.md](07-agent-impl.md) | agent 内部设计：schema、DB 队列、事件 emitter、MCP host | ✅（按 v1 切片一次出齐） |
| [08-control-plane-impl.md](08-control-plane-impl.md) | 控制面内部设计：搬表、入站路由、事件消费、MCP server、HITL | ✅ |
| [09-connection-impl.md](09-connection-impl.md) | connection 改造：hub_outbox、绑定流对端切换、兜底 | ✅ |
| 契约变更 | connection/契约的小改动直接更新 02/00 对应章节，不另开文档 | 随做随写 |

## 5. 测试与灰度策略

- 每阶段现有测试必须可跑；涉迁移的测试随代码移动同步改指向；
- `tests/contracts/` 增加控制面服务 fixture 与新契约（消息端点、事件
  信封、签名双向密钥）；
- 灰度：Phase A/B 用环境变量开关切换新旧路径（旧 = agent_core 直连
  vault；新 = 控制面），默认新路径，出问题可回退；
- 服务启动顺序：mock_internal → 控制面 → agent → connection。

## 6. 风险与约束

| 风险 | 缓解 |
|---|---|
| 控制面集中持有全部用户凭证（爆炸半径） | v1 仅内网部署 + 审计日志（§12 设计态先行）；不对外暴露 |
| 工具面信任模型依赖"agent 是唯一 MCP 客户端"（§7.2） | 控制面 MCP 从 Phase B 第一天就验 agent 服务凭证，不留裸 session_id 窗口 |
| 拆服务后本地开发成本上升 | 提供单命令启动脚本（现有 uv 工作流扩展），端口固定如上表 |
| 迁移期新旧数据（vault/映射表）双写或停机 | 直接搬表（同一 DB 文件/实例），Phase A 内完成切换，不做双写 |