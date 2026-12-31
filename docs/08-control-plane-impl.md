# 08 · 控制面实现文档（v1）

> 对应 [05-target-architecture.md](05-target-architecture.md) §4/§5/§6/§7
> 与 [06-implementation-plan.md](06-implementation-plan.md) Phase A/B/C 中
> 控制面侧的任务。**新建服务 `control_plane`，端口 8003**。
> 整理日期：2026-12-21。
>
> **多系统注**（见 [10](10-multi-system.md)）：本文成文于单系统时期；
> 多系统落地后的差异以 10 为准——`internal/` 已更名 `systems/`、
> `tools.py` 拆为 `tools/` 包、`bind_sessions` 更名 `oauth_tickets`、
> 内部系统 webhook 拆为 `/webhooks/systems/{system}`、OAuth/api 地址
> 统一由 `OAUTH_SYSTEMS_JSON` 提供。本文相关条目按此理解。
>
> **front/back 拆分注**（见 [13](13-gateway-back-split.md)）：身份映射 A 的引用、
> 绑定、会话、用量、入站路由、outbox、对账已迁至 **gateway-back（:8004）**；
> panel 删除 `inbound.py`/`consumers.py`/`reconcile.py`/`sessions.py`/`usage.py`/
> `outbox.py`/`gateway_client.py`/`agent_client.py`。panel 保留：身份映射 B 与 OAuth、
> approvals、pending_actions、lifecycle（本地部分 + 调 back）、系统适配器、MCP/jobs 面；
> 调 back 经 `back_client.py`（`K_PANEL_TO_BACK`），接动作经 `/webhooks/back`
> （`K_BACK_TO_PANEL`）。本文相关条目按此理解。

---

## 1. 职责边界

业务层 + agent 的前端：用户与 session 映射、OAuth/vault、入站路由
（无状态转发）、HITL 审批、内部系统通信、事件消费与渲染决策、审计。
**内嵌 MCP server（工具面）**：session_id 实时解析（05 §7）。
不碰 open_id（open_id↔agent_user 映射留在 gateway，05 §4.2）。

## 2. 包布局

```
control_plane/
  app.py            # FastAPI 入口：API + /mcp 同进程挂载
  config.py         # Settings（§8）
  db.py             # 复用 agent_core/db.py 的 tx/锁机制，新 schema（§3）
  hub.py            # 容器：装配下列组件（仿 agent_core/core.py 模式）
  identity/
    service.py      # 迁自 agent_core/identity/service.py（agent_users、map B）
    bind_oauth.py   # 迁自 agent_core/identity/bind_oauth.py（bind_sessions）
    vault.py        # 迁自 agent_core/identity/vault.py（vault_tokens、加解密）
  sessions.py       # 新增：agent_user ↔ session_id 映射（§4.1）
  inbound.py        # 新增：gateway 事件 → 快速路径校验 → POST agent（§4.2）
  consumers.py      # 新增：agent 事件消费（幂等、渲染决策，§4.3）
  internal_events.py # 迁自 agent_core/webhooks.py 的 internal 路由部分（uid 映射）
  approvals/
    service.py      # 迁自 agent_core/handlers/approvals.py（issue_card、on_action、expire/recover）
  mcp_server/
    server.py       # streamable HTTP MCP endpoint（/mcp）
    resolve.py      # session_id → agent_user 解析 + 实时授权校验（§5.2）
    tools.py        # 9 个业务工具（迁自 agent_core/tools/builtin.py，§5.3）
  internal/
    client.py       # 迁自 agent_core/clients/internal.py（OAuthClient、InternalClient）
  outbox.py         # 迁自 agent_core/outbox.py：改投递目标为 gateway API
  agent_client.py   # 新增：agent 命令面 API 客户端（§4.2）
  audit.py          # 迁自 agent_core/audit.py（业务动作层面）
```

## 3. 数据库 schema（control_plane.db）

从 agent_core.db **直接搬表**（同一开发库文件切换，不做双写，06 §6）：

| 表 | 来源 | 说明 |
|---|---|---|
| `agent_users`、`identity_map_b`、`vault_tokens`、`bind_sessions` | 原样迁移 | identity/vault/OAuth |
| `pending_actions`、`notices` | 原样迁移 | HITL 与限流通知 |
| `audit_log` | 原样迁移 | 哈希链保留 |
| `inbox` | 迁移改列 | 事件消费幂等（source 增 `"agent"`）；增 `run_id`/`session_id` 归因列（agent 事件持久化信封归属，消费者与重启恢复都用事件真实值，多 session 时不错归因） |
| `outbox` | 迁移改向 | 投递目标从 gateway 不变，但 payload 生产方变为 consumers/approvals |

新增表：

```sql
-- agent_user ↔ session 映射（v1 每用户单 session；schema 允许将来多 session）
CREATE TABLE user_sessions(
  agent_user_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL UNIQUE,
  created_at REAL NOT NULL, updated_at REAL NOT NULL);

-- 对账游标：每 session 记录已消费到的 agent 事件 seq（回放兜底用）
CREATE TABLE reconcile_cursors(
  session_id TEXT PRIMARY KEY, last_run_id TEXT, last_seq INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL);

-- 成本台账：agent 终态事件附带的 usage 按 event_id 记账（回放幂等，05 §12.4）
CREATE TABLE usage_records(
  event_id TEXT PRIMARY KEY,
  agent_user_id TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  day TEXT NOT NULL,
  model TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  llm_calls INTEGER NOT NULL DEFAULT 0,
  tool_calls INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL);
CREATE INDEX idx_usage_user_day ON usage_records(agent_user_id, day);
```

不再有：runs、session_messages、message_records（归 agent）。

## 4. 入站与出站流程

### 4.1 session 解析（sessions.py）

- `ensure_session(agent_user_id) -> session_id`：查 `user_sessions`，
  无则 `new_id("sess")` 生成并落库（agent 首见自动创建，无需创建接口）；
- 用户停用/解绑 → 调 `DELETE /sessions/{session_id}`；409（有活跃 run）
  → 退避重试任务，删成后置 status（合规要求，05 §3.1）。

### 4.2 入站路由（inbound.py）：gateway 事件 → agent

接收 `POST /webhooks/gateway`（HMAC `K_GATEWAY_TO_HUB`），事件：
`message.received` / `action.invoked` / `binding.removed`（信封与模型
复用 common/models.py，不变）。

`message.received` 处理链（05 §4.2/§5.4 快速路径）：

1. `identity.status(uid)` != active → 限流回"账号不可用"（notices 表），
   终止；
2. vault 状态校验：无 active token → 发 reauth 引导卡（notices 限流，
   复用现有 notify_reauth 逻辑改走 outbox），终止；
3. 配额快速路径（05 §12.4，§4.4）：当日 token 累计 ≥ `daily_token_quota`
   （>0 时）→ 限流回"今日用量已达上限"（notices 表），**不起 run**，终止；
4. `ensure_session(uid)` → `agent_client.post_message(session_id, {source:
   "user", text, context, idempotency_key: event_id})`；
5. 响应处理：`202` → 完成；`429` → 经 outbox 确定性回复"系统繁忙，
   请稍后再试"；`409` → 退避重试（≤3 次）；连接失败重试耗尽 →
   outbox 回复"服务暂时不可用"（不静默丢）。

`action.invoked` → `approvals/service.on_action`（HITL 路径，§6）。
`binding.removed` → 审计 + 若该用户已无其他绑定则走 §4.1 删 session。

**无状态**：控制面不排队、不维护 busy 台账；入站即转发。

### 4.3 事件消费（consumers.py）：agent 事件 → 用户

接收 `POST /webhooks/agent`（HMAC `K_AGENT_TO_HUB`），走 inbox 幂等
（source="agent"）。渲染决策：

| agent 事件 | 控制面动作 |
|---|---|
| `run.queued` | 忽略（v1 不提示排队位置） |
| `run.started` | 更新占位（可选：outbox 发"正在处理…"） |
| `run.heartbeat` | 忽略（仅活性/观测用；对账不依赖它，见下） |
| `message.completed` | outbox 发渠道消息（带原 context 回复）；若该 run 已发确认卡片（`pending_actions.origin='run:<id>'`）则丢弃，卡片即交付物 |
| `run.authorization_lost` | → reauth 卡（`notify_reauth` 限流）；授权丢失专用事件（07 §4.1） |
| `run.failed` | 按 error 渲染兜底文案（`authorization_lost` 已走专用事件，此为旧发射器兜底） |
| `run.succeeded` / `run.cancelled` / `run.interrupted` | 收尾占位/忽略 |

**对账**（05 §5.5）：`reconcile.py` 每 `RECONCILE_INTERVAL` 巡检一次——扫描
`user_sessions`，对每个 session 查最近一个 run（`GET /sessions/{id}`），处于终态的
run 主动 `GET /runs/{id}/events?after_seq=游标` 拉补齐，并走**正常 inbox 路径**路由
（inbox 按 `(source,event_id)` 幂等去重，webhook/回放重叠不会双发）；游标存
`reconcile_cursors`，部分回放从断点续传。心跳仅作活性/观测，**不作为对账依据**——
扫描式巡检可覆盖控制面重启导致的整段丢失。限制（v1）：每 session 只巡检**最近一个**
run，更早 run 丢失的事件不在对账范围内。

任何 agent 事件 payload 带 `usage` 时（仅终态事件携带，07 §4.1），先记
`usage_records` 台账（§4.4）再做渲染分支；webhook 与对账回放重叠时由
event_id 主键保证不重复记账。

### 4.4 成本台账与配额（usage.py，05 §12.4）

分工：**agent 报用量，控制面管预算**（预算是用户维度概念，agent 无用户）。

- `UsageService.record(event_id, uid, session_id, run_id, usage)`：终态事件的
  `usage` 落 `usage_records`，主键 event_id（`INSERT OR REPLACE`），回放
  幂等；`day` 取记账时刻的本地日期。**归因用事件信封的 run_id/session_id**
  （inbox 已持久化这两列，webhook 与对账回放同路径），不按用户反查——
  将来一个用户多 session 时不会错归因；
- `day_tokens(uid)`：按 `(agent_user_id, day)` 聚合 input+output；
- 配额：`daily_token_quota`（默认 0=不限）>0 时，`exceeded(uid)` 为
  当日累计 ≥ 配额；入站快速路径（§4.2 步骤 3）据此确定性拒绝，
  提示语走 notices 限流（kind="quota"），**不向 agent 发消息、不起 run**。

v1 只计 token，不做成本价格换算、不做模型路由（05 §12.4 可选演进）。
已知限制：`run.interrupted`（重启清扫）不带 usage，该 run 已消耗的
token 不入账。

演进方向（未实现）：**配额细化**。当前 `daily_token_quota` 是全局单
值；按用户差异化限额可加 `quota_overrides(agent_user_id, daily_quota)`
表，`exceeded()` 先查用户级、无则回落全局默认。台账侧无需改动——
`usage_records` 已按用户/日留明细，任意维度（周/月、按模型、按
session）的聚合口径都可直接查；按成本限额则在聚合上乘单价即可。

## 5. MCP server（工具面）

### 5.1 传输与鉴权

`app.py` 挂载 `/mcp`（streamable HTTP，与 API 同进程）。每次请求：

1. 校验 `Authorization: Bearer ${K_AGENT_MCP}`（不符 → 401，审计）；
2. 要求 `X-Session-Id` + `X-Run-Id` header（缺任一 → 400）——两者必须
   成对出现（05 §7.2）；
3. 进入解析流程。

### 5.2 session 解析（resolve.py，05 §7.1）

```
X-Session-Id → user_sessions 反查 agent_user_id
            → identity.status == active？
            → vault 有 active token？（实时查库，不缓存授权状态）
            → 返回 ResolvedUser{agent_user_id, token}
```

- session→user 映射可在 **run 内缓存**（key = X-Run-Id，TTL = run
  生命周期）；**授权校验绝不缓存**——吊销即时生效（05 §7.3）；
- 任一步失败 → 返回结构化 `{"error": "authorization_lost"}`（agent 侧
  走确定性路径，不喂模型）。

### 5.3 工具清单（tools/ 包）

现有 9 个业务工具原样迁移（实现从 `agent_core/tools/builtin.py` +
`handlers/approvals.py` 改造，ToolContext 换成 ResolvedUser）；
多系统后按系统拆为 `tools/oa.py`、`tools/hr.py`（10 §8.1），并新增
HR 工具 `get_employee_info`、`search_employees`（10 §8）：

| 工具 | 风险级 | 实现来源 |
|---|---|---|
| `search_docs` / `get_doc` | read | InternalClient 文档接口（权限过滤在内部系统侧，天然 per-user） |
| `list_pending_approvals` / `get_approval` / `list_my_approvals` | read | InternalClient 审批接口 |
| `propose_approval_decision` | propose | InternalClient.get_approval 校验审批人 → 建 pending_action → outbox 发卡（issue_card 迁移） |
| `submit_approval` / `update_approval` / `withdraw_approval` | write | InternalClient 审批写接口 |

工具 description 原文迁移（含"调用前须向用户复述确认"等业务规则，
05 §3.2：业务约束随工具走控制面）。`tools/list` 按解析用户返回（v1 所有
active 用户看到同一集合，过滤逻辑留扩展点）。

## 6. HITL 审批（approvals/）

流程与现状同构，发卡方换控制面（05 §4.1）：

1. MCP `propose_approval_decision` → 建 pending_action（token_hash、
   params_hash 等字段原样）→ outbox 向 gateway 发确认卡
   （`ConfirmRequest`，message_records 语义由 pending_actions.card_msg_id
   承担）；
2. 用户点卡 → gateway `action.invoked` → `on_action`：校验
   token/params_hash/时限 → 调 InternalClient 执行（**不经 agent**）→
   outbox 更新卡片为 `ActionResult`；
3. maintenance 循环：expire_due / recover_executing 原样迁移。

## 7. 内部系统事件与 OAuth

- `POST /webhooks/systems/{system}`（原 `/webhooks/internal`，按系统
  独立 HMAC 密钥，10 §8.3）：
  `approval.created/changed`（map B 反查 uid → 更新卡片/通知申请人）、
  `user.disabled/enabled`（迁自 agent_core/webhooks.py `_route` 的
  internal 分支 + dispatch 的 on_disabled/on_enabled：停用 → 标记
  disabled + supersede 卡片 + §4.1 删 session；启用 → 恢复 + 强制 reauth）；
- OAuth 浏览器流：`GET /oauth/bind?state=`、`/oauth/callback`、
  `/oauth/reauth?ticket=` 迁自 agent_core；callback 完成 exchange_code →
  vault 落库 → **调 gateway 的 confirm 接口激活渠道绑定**（现有
  `BindingConfirmRequest` 形态，05 §4.2）。

## 8. 配置（config.py）

| 项 | 默认 | 说明 |
|---|---|---|
| `db_path` | data/control_plane.db | |
| `agent_api_url` | http://localhost:8000 | 命令面 |
| `k_to_agent` | dev-only | 调 agent API 的 Bearer（控制面持有） |
| `k_agent_to_hub` | dev-only | 验 agent 事件 webhook HMAC |
| `k_gateway_to_hub` | dev-only | 验 gateway 入站 webhook HMAC |
| ~~`k_internal_to_hub`~~ | — | 已按系统拆分：`OAUTH_SYSTEMS_JSON` 各系统的 `webhook_secret`（10 §3） |
| `k_agent_mcp` | dev-only | MCP server 验 agent 服务凭证 |
| `k_agent_jobs` | dev-only | job router 验 agent 服务凭证（须与 jobs_servers.json 的 token 一致） |
| `gateway_api_url` | 8002 | |
| ~~`internal_api_url` / `oauth_*` 单数项~~ | — | 已并入 `OAUTH_SYSTEMS_JSON`（api_url/public_url/client 凭证/webhook_secret，10 §3） |
| `vault_key` | 迁移 | vault 加解密密钥保留在 hub 级 |
| `pending_ttl`、`notice_interval`、`run 无关 maintenance 间隔` | 迁移 | |
| `daily_token_quota` | 0（不限） | 按用户日 token 配额，超限快速路径拒绝（§4.4，05 §12.4） |

密钥规则（05 §5.3）：每对服务、每个方向独立密钥；`agent_client` 与
`outbox` 分别持各自的密钥。

## 9. mock_internal 集成（接口零改动）

- REST 接口（/oauth/*、/api/*、审批、文档检索）全部不动；
- 仅配置变更：内部系统事件 webhook 目标从 agent_core 改指
  `control_plane /webhooks/systems/{system}`（mock_internal 的推送地址
  配置/seed）；
- RAG：`docs/api.py` 检索接口即 v1 知识层底座，`search_docs` 工具经
  用户 token 调用，权限过滤沿用现状。

## 10. 测试要点（新增 tests/control_plane）

- 解析：三件套缺失/错凭证 401/400；session→user 缓存仅 run 内；授权
  吊销后下一次工具调用立即可见；
- 入站：快速路径分支（disabled / 无 token / 配额超限）；429/409/网络失败重试；
  幂等键 = event_id 重放；
- 事件消费：inbox 去重；回放补齐；渲染决策逐事件断言；
- 成本台账与配额（§4.4）：终态事件 usage 记账、event_id 回放幂等、
  当日累计 ≥ 配额时零转发 + 限流提示、边界（< 配额放行）；
- HITL：token 校验、params_hash 防篡改、过期/重复点击；
- 搬表迁移脚本：旧 agent_core.db → control_plane.db 一次性迁移 +
  校验行数。