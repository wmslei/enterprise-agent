# 13 · gateway 拆分：gateway-back 业务路由层（进行中）

> 日期：2026-07-18 ｜ 状态：方案（待实现）｜ 关联：`05`（目标架构）、`08`（控制面）、`02`（gateway）、`08a`/`08b`（多系统）、`12`（Subagent/Jobs）、`10`（agent_core ↔ panel 契约）
>
> 本文取代 `05`/`08` 中「panel 承担消息路由 + 身份/配额/会话」的部分职责，并细化 `02` 的 gateway 内部结构。**panel 退化为纯业务层**（身份映射 / 授权 / pending_actions / approvals / 系统适配器），**gateway 拆成 front（归一化网关）+ back（业务路由层）**，`agent_core` 成为唯一持有 `agent_user_id` 的执行/编排核心。

---

## 1. 背景与动机

当前消息路径是 `channel → gateway → panel → agent_core`，panel 既是业务层（授权、审批、系统适配），又承担了大量**平台层**职责：

| 职责 | 现状位置 | 归属是否合理 |
|---|---|---|
| 消息归一化、渠道适配 | gateway-front | ✅ |
| open_id ↔ agent_user 绑定 | gateway `channel_bindings` | ✅ |
| 会话解析（user_id → session_id） | panel `sessions.py` + `user_sessions` 表 | ❌ 平台层 |
| 身份门禁（agent_users.status） | panel `identity/` 包（检查在 `inbound.py`） | ❌ 平台层 |
| 配额（usage_records / quota） | panel `usage.py` | ❌ 平台层 |
| 出站渲染 + 发送（outbox / consumers） | panel `consumers.py` + gateway `hub_outbox` | ❌ 一半在 panel |
| 审批卡片发送 | panel `outbox` → gateway `POST /messages` | ⚠️ 应统一走 back（§5.5） |
| 业务绑定（agent_user ↔ 内部系统用户）、授权、pending_actions、approvals | panel | ✅ |

问题：panel 混杂平台层职责，导致「panel 是纯业务层」的目标无法达成；出站消息要绕 panel；身份/配额/会话这些与业务无关的逻辑被锁在 panel 里，难以复用和测试。

**目标**：把平台层职责从 panel 抽到新的 **gateway-back**，panel 只留业务。

---

## 2. 目标架构

```
                 ┌────────────────────────────────────────────────────┐
                 │                    gateway                          │
  channel ─────▶ │  front：渠道适配 + 消息/action 归一化 → 立即 ack     │
                 │        → 一律转发 back（front 无业务、不持状态）      │
                 └───────────────┬────────────────────────────────────┘
                                 │ inbound / action.invoked
                                 ▼
                 ┌───────────────────────────┐
                 │        gateway-back       │
                 │  身份门禁 / 配额 / 会话     │
                 │  agent_users · usage      │──action webhook──▶ panel
                 │  user_sessions · outbox   │◀─REST(发卡/绑定)── panel
                 │  绑定编排 · 卡片发送/更新   │
                 └──────┬───────────────▲────┘
      post_message      │               │ agent 事件
   (session_id +        ▼               │ (emitter 重定向)
    agent_user_id)  ┌───────────┐       │
                 ┌──▶ agent_core ───────┘
                 │   持有 agent_user_id
                 │   mcp/jobs 时经 header 透传
                 └──────┬──────────────────────────────────┘
                        │ tool 调用（header: X-Agent-User-Id）
                        ▼
                 ┌───────────────────────────┐
                 │          panel            │
                 │  身份映射 · 授权(OAuth)    │
                 │  pending_actions · approvals│
                 │  系统适配器 · Resolver     │
                 └───────────────────────────┘
```

**四条不变式**：

1. **`agent_user_id` 只由 gateway-back 产生和持有**；`agent_core` 只透传、不解读；`panel` 只在收到 `X-Agent-User-Id` 时用它定位用户。
2. **gateway-back → panel 只走 webhook 推送**（action 回调），不开同步 REST 接口；panel → back 方向的 REST（发卡/更新卡片/绑定确认）均由 panel 主动发起。
3. **`agent_core` 不依赖 panel 就能完成会话编排**（session/run/事件流）；panel 只在 tool 执行时被调用。
4. **卡片发送统一走 gateway-back 的 outbox**；`pending_actions` 仍留 panel，创建后由 panel 调 gateway-back 发卡。

---

## 3. 职责划分

| 能力 | 归属 | 说明 |
|---|---|---|
| 渠道适配、归一化、ack | gateway-front | 现有 `gateway/adapters`、`normalize` |
| open_id ↔ agent_user 绑定存储 | **gateway-back** | `channel_bindings` 从 front 移入 |
| 身份门禁（agent_users.status） | **gateway-back** | 从 panel `identity/` + `inbound.py` 移入 |
| 配额（usage_records / quota） | **gateway-back** | 从 panel `usage.py` + `usage_records` 移入 |
| 会话解析（user_id → session_id） | **gateway-back** | 从 panel `sessions.py` 移入；`user_sessions` 表移入 |
| 绑定编排（emp_no → find_or_create agent_user → 绑 open_id） | **gateway-back** | 新增 `find_or_create_by_emp_no` + `bind` |
| 出站渲染 + 发送（outbox） | **gateway-back** | `consumers.py` 渲染逻辑移入；`outbox` 表移入 |
| 卡片发送 / 更新 | **gateway-back** | panel 调 gateway-back；dedup 在 gateway-back |
| agent 事件消费（emitter 目标） | **gateway-back** | `agent_core` emitter 从 panel 重定向到 gateway-back |
| 事件对账（reconcile） | **gateway-back** | `reconcile.py` 移入：巡检终态 run、重放丢失事件（P1 随 emitter 迁，会话目录 P3 升级全量） |
| 身份映射（agent_user ↔ 内部系统用户） | panel | `identity_map_b`，不动 |
| 授权（OAuth state、callback、vault_tokens） | panel | 不动；callback 改为调 gateway-back |
| pending_actions / approvals | panel | 不动 |
| 系统适配器、Resolver、tool 实现 | panel | 不动；Resolver 改读 header |
| 会话/运行编排、事件流、预算 | agent_core | 不动；新增持有 `agent_user_id` |

---

## 4. 数据归属迁移

| 表 | 现库 | 目标库 | 迁移动作 |
|---|---|---|---|
| `agent_users` | panel | gateway-back | 移入（含 status 门禁） |
| `user_sessions` | panel | gateway-back | 移入（会话解析） |
| `usage_records` | panel | gateway-back | 移入（配额） |
| `outbox` | panel | gateway-back | 移入（出站） |
| `message_records` | panel | gateway-back | 移入 |
| `notices` | panel | gateway-back | 移入 |
| `reconcile_cursors` | panel | gateway-back | 移入（outbox 对账游标随 outbox） |
| `identity_map_b` | panel | panel | **不动**（业务绑定） |
| `vault_tokens` / `oauth_tickets` | panel | panel | 不动（授权；`oauth_tickets` 即 OAuth state 票据表） |
| `pending_actions` | panel | panel | 不动（无独立 pending_approvals 表，审批数据在 pending_actions 内） |
| `audit_log` | panel | panel | 不动（业务审计） |
| `inbox` | panel | panel | **不动但输入收窄**：emitter 重定向后不再收 agent 事件，只收 system webhook（approval.created/changed 等）与 back 推来的 action webhook（见 §5.3/§5.6） |
| `channel_bindings` / `binding_states` / `bind_throttle` | gateway-front | **gateway-back** | 移入（front 退化为纯入口） |
| `conversations` / `inbound_dedupe` / `message_refs` / `message_deliveries` / `outbound_log` / `hub_outbox` / `chat_*` | gateway | gateway | 不动（gateway 自有；`inbound_dedupe` 留 front 做渠道重投去重；`hub_outbox` 改造为 front→back 持久队列，表结构与重试机制不变、投递目标改 back，§5.1） |

> 迁移方式：**不回填历史数据**——切换时清空全部历史数据重建（含 agent_users/user_sessions/usage_records 及 agent_core 的 sessions/runs/jobs），无需双写或回填脚本。停写窗口内一次切换。

---

## 5. 接口契约

### 5.1 gateway-front → gateway-back（内部）

front 归一化后转发，ack 渠道。两种消息：

```jsonc
// 入站消息
{ "type": "inbound.message",
  "channel": "feishu", "channel_user_id": "<open_id>",
  "conversation_id": "conv_xxx",                // gateway conversations 表内部 id（回复定位用）
  "conversation_ref": { "chat_id": "...", "chat_type": "p2p|group" },
  "text": "...", "message_id": "...", "idempotency_key": "...",
  "metadata": { } }

// 审批 action 回调（front 归一化后同样转 back，见 5.6）
{ "type": "action.invoked", "channel": "...", "channel_user_id": "...",
  "action_token": "...", "action_id": "...", "message_ref": "...", "metadata": { } }
```

> 现有 gateway→panel webhook（`/webhooks/gateway`）承载的 `CONNECTION_EVENTS`（`message.received` / `action.invoked` / `binding.removed`，common/models.py:66）随拆分调整：前两者改走上述 front→back 内部通道，不再经 panel；`binding.removed` 由 back 自产自用（解绑编排在 back）：会话清理（`remaining_bindings=0` 时删 `user_sessions`）随 `sessions.py` 移入 back；解绑审计改记 back 自己的日志，**不再推 panel webhook**（panel `audit_log` 少此类记录，已接受）。

> **front → back 投递可靠性**：front 不做直发，**复用现有 `hub_outbox` 持久队列**（`gateway/hub_client.py` 的入队/按用户串行/退避重试/死信机制原样保留），仅把投递目标从 panel `/webhooks/gateway` 改为 back 的等价接收端点；死信通知改经 back 下发。back 宕机时入站消息不丢，语义与现 front→panel 一致。

**反方向（back → front，出站）**：back 的 outbox 消费后经 front 现有发送接口下发（复用现有 `SendMessageRequest` / `UpdateMessageRequest` + 同步 `DeliveryResult`，含 `SendContext.conversation_id` 路由），front 做渠道适配与实际投递；投递链（`hub_outbox`/`message_deliveries`/`outbound_log`）与重试归 front，back 只看同步返回的 delivered/failed 更新 outbox 状态——与决策 #3「两层 outbox 不合并」一致。front 面向 panel 的旧 webhook 入口在 P3/P4 移除。

> **front 现有 HTTP 端点的归宿**（gateway/api.py）：`POST /messages`、`PUT /messages/{message_ref}` **保留**，改由 back 调用（上段）；`POST /bindings/confirm`、`POST /bindings/unbind`（api.py:37,45）**随绑定状态机迁 back 而退役**，由 back 的 `/bindings/confirm`/`/bindings/ensure`（§5.5）取代；`/unbind` 命令本就由 back 内部处理（§5.1 binding.removed）。feishu 适配器走 WS 长连接（lark_oapi ws client），无 HTTP 入站端点；simple_chat 的 `/chat/*`（register/login/logout/history/ws）留在 front。

### 5.2 gateway-back → agent_core（投递消息）

`POST /sessions/{session_id}/messages`，**新增 `agent_user_id` 字段**：

```jsonc
// AgentMessageIn（common/models.py 增加可选字段，向后兼容；现有字段见 models.py:230）
{ "source": "user",
  "text": "...",                        // 纯文本，max 16KB
  "context": { },
  "idempotency_key": "...",
  "agent_user_id": "au_xxx" }           // ← 新增可选字段
```

鉴权：`Authorization: Bearer ${K_TO_AGENT}`（不变）。

> **实现要点**：`agent_user_id` 必须落进 `runs.context_json`（随 `AgentMessageIn.context` 持久化），而非独立列。job 完成的 delivery run 复用 origin run 的 context（`jobs/manager.py::_deliver`），subagent run 继承父 run context——存进 context 后整条链自动继承，tool loop 从 context 取 `X-Agent-User-Id` 附 header，emitter 事件同样携带。

> **回复定位链（context 往返）必须保留**：back 入站时把 `conversation_id`/`reply_to`(=message_id)/`scope` 放进 `AgentMessageIn.context`（同现 `inbound.py:18` 的做法）→ agent_core 存 `runs.context_json` → `message.completed`/`run.authorization_lost` payload 带回 `context`（`queue.py:309`）→ back 渲染时以 `context` 作 `SendContext`（`mode="reply"`）→ front 按 `conversation_id` 查 `conversations` 表优先投递该会话，其余绑定作 fallback。缺了这条链，所有回复退化为 push（推全部绑定、首个成功即停），可能发错渠道/群。主动推送（引导/配额/通知/OA 审批卡片）无 context，维持 push 语义；panel 发卡片时如已知会话可透传 context（`issue_card` 已支持）。

> **back 对 agent_core 的其他调用**（现 panel `agent_client.py` 中的非投递调用，随迁 back）：
> - `GET /sessions/{id}` + `GET /runs/{id}/events?after_seq=N`——**事件对账**（现 `reconcile.py`）：巡检终态 run、重放 webhook 丢失的事件，游标 `reconcile_cursors`（§4 已随 outbox 迁）。P1 时 back 用事件流自建的会话目录（收到过事件/进过 outbox 的 session；零事件会话无需对账），P3 随 `user_sessions` 迁完升级为全量目录。
> - `DELETE /sessions/{id}`——会话重置（现 `sessions.py:58`），随 `sessions.py` P3 移入。
> - `GET /runs/{id}`（`agent_client.py:43`）当前无调用方，直接删除。

### 5.3 agent_core → gateway-back（事件消费）

`agent_core` 的 emitter 目标从 `panel /webhooks/agent` **重定向到 gateway-back** 的等价端点（同一份 HMAC 签名 `K_AGENT_TO_HUB`，事件体不变）。gateway-back 消费：

| 事件 | gateway-back 动作 |
|---|---|
| `message.completed` | 渲染（`consumers.py` 逻辑）→ outbox；**若该 `run_id` 已发过审批卡片则丢弃文本**（dedup，见 §7） |
| `run.failed` / `run.cancelled` | 渲染错误提示 → outbox |
| 终态事件（`run.succeeded`/`run.failed`/`run.cancelled`）payload 的 `usage` 字段 | 记 `usage_records`（配额）——usage 不是独立事件类型，随终态事件携带（现 `consumers.py` 即如此记账） |
| `run.authorization_required` / `run.authorization_lost` | 渲染绑定/重新授权提示 → outbox；链接来自 panel 透传的 opaque gate payload |

> `agent_core` 不关心 emitter 目标是 panel 还是 gateway-back，只改配置 `AGENT_WEBHOOK`（back 需用同一 `K_AGENT_TO_HUB` 密钥验签）。重定向后 panel `inbox` 不再有 agent 事件输入，仅保留 system/action webhook 消费（§4）。

### 5.4 agent_core → panel（tool 调用，header 透传）

`agent_core` 在 run 上下文持有 `agent_user_id`，调 panel MCP/Jobs 时附 header（**两组独立密钥**，非 `K_TO_AGENT`）：

```
MCP  请求：Authorization: Bearer ${K_AGENT_MCP}    ← agent 侧 token 在 mcp_servers.json
Jobs 请求：Authorization: Bearer ${K_AGENT_JOBS}   ← agent 侧 token 在 jobs_servers.json
X-Session-Id:    ses_xxx
X-Run-Id:        run_xxx
X-Agent-User-Id: au_xxx        ← 新增（来自 5.2 的 agent_user_id）
```

panel `mcp_server/resolve.py` 与 `jobs/router.py::_resolve` 改为：**有 `X-Agent-User-Id` 就直接用**（仍做 vault 门禁），无则回落 `sessions.by_session`（过渡期，见 §10 P3 移除）。

### 5.5 panel → gateway-back（REST，均为 panel 主动发起）

| 调用 | 端点（建议） | 用途 |
|---|---|---|
| 发卡片 | `POST /messages`（outbox 入队） | `pending_action` 创建后发卡；带 `run_id` 供 dedup |
| 发通知 | `POST /messages` 带 `notice: {kind, force?}` | reauth/bind 等限频通知；back 按 `(to, kind)` 用 notices 表节流，窗口内返回 `queued=false` 静默吞掉；`force` 绕过（如用户刚恢复启用）。front 不感知该字段 |
| 清除通知节流 | `POST /notices/clear` `{agent_user_id, kind}` | OAuth 流程失败时调用，避免用户被 notice_interval 锁死在静默期 |
| 更新卡片 | `POST /messages/update` | 审批后刷新卡片状态 |
| 绑定确认（case b） | `POST /bindings/confirm` `{agent_user_id, state}` | panel 已知 agent_user_id |
| 绑定查找/创建（case a） | `POST /bindings/ensure` `{emp_no, state}` → `{agent_user_id}` | panel 只有工号 |
| 生命周期停用/恢复 | `POST /lifecycle/status` `{agent_user_id, status, reason}` | OA `user.disabled/enabled` 仍从 panel system webhook 进入（§5.5a） |
| 配额查询（**临时**，P1–P2） | `GET /usage?agent_user_id=` | panel 入站配额检查过渡用，P3 移除（§10） |
| 身份状态查询（**临时**，P2） | `GET /identity/status?agent_user_id=` | panel 入站门禁过渡用，P3 移除（§10） |

鉴权：复用 `K_TO_AGENT` 或新 `K_HUB_TO_GW`（建议复用，减少密钥）。

### 5.5a 用户生命周期事件（OA user.disabled/enabled）的拆分归宿

现状：OA → panel `/webhooks/systems/oa` → `lifecycle.on_disabled/on_enabled`，一次横切 6 处：`agent_users.status`、`vault.revoke_all`、`pending_actions` 作废、在途审批卡片作废（`outbox.update`）、`sessions.delete`、`inbox` 清理 / 恢复时 `notify_reauth`。拆分后各处分属 panel 与 back，编排方式定为 **panel 仍是 OA 事件入口，本地部分先做，再调 back**：

```
OA → panel system webhook（不变）
panel 本地：vault.revoke_all（撤销授权，panel 业务）、pending_actions.finish（本地表）
panel → back：POST /lifecycle/status {agent_user_id, status, reason}
back：agent_users.status 更新、在途卡片作废（outbox，经 front 更新渠道卡片）、
      inbox 清理、sessions.delete（P3 前由 back 调 agent_core DELETE）、
      恢复（enabled）时按 identity_map_b 各系统发 reauth 提示（notices 节流已随迁）
```

> 时序：`agent_users` P2 迁走前该编排仍全在 panel；P2 起 panel 改调 back REST；`sessions.delete` P3 前由 back 代调 agent_core（§5.2）。

### 5.6 gateway-back → panel（action webhook）

审批 action 路径：channel 回调 → front 归一化 → 转 back → **back 推 panel webhook**（保持现有 `K_GATEWAY_TO_HUB` 签名，webhook-only、不开同步接口）：

```jsonc
POST {PANEL_URL}/webhooks/gateway
// payload 须符合现有 ActionInvoked Strict 模型（common/models.py:59）：
{ "type": "action.invoked",
  "data": { "agent_user_id": "au_xxx",       // ← 必填；back 由自己的 channel_bindings 解析填入
            "action_token": "...", "action_id": "...",
            "context": { "conversation_id": "...", "message_ref": "...", "scope": "direct|group" } } }
```

panel 校验 `action_token` → 执行审批 → 调 gateway-back 更新卡片（5.5）。panel 侧执行只依赖 `action_token` 定位 `pending_actions`；`agent_user_id` 字段由 back 用自己的 `channel_bindings` 解析填入（满足模型校验 + panel 审计用）。

### 5.7 方向原则汇总

```
front ──inbound/action──▶ back ──post_message──▶ agent_core ──tool(header)──▶ panel
                            │  ▲                                            │
                            │  └──────────events(emitter)───────────────────┤
                            ├──action webhook──▶ panel                      │
                            ◀─────REST(发卡/更新卡片/confirm/ensure)────── panel
```

- ✅ `front → back`（一律转发）、`back → agent_core`（投递 + 对账 GET/DELETE）、`agent_core → panel`（tool）、`agent_core → back`（事件）、`panel → back`（REST）、`back → panel`（仅 action webhook 推送）
- ❌ `front` 不做任何业务调用；`back → panel` 不开同步 REST；P3 完成后 `panel` 不再主动调 `agent_core`（post_message/对账/删除全部随迁 back；OAuth 外部回调属第三方→panel）

---

## 6. 绑定 / 授权流程

平台侧（管理员配置一次）不变。业务侧绑定按你确认的 a/b 两分支：

```
用户首次发消息 → back 查 agent_users：无记录/未激活
  → back 渲染「绑定引导」，链接指向 panel /oauth/bind（带 back 签发的 state）

panel /oauth/bind：创建 panel 自己的 oauth_ticket，存 back 的 state，
  跳转内部系统 OAuth 授权页

授权回调 → panel /oauth/callback（单回调端点，state 区分系统；重新授权走 /oauth/reauth）：
  1. 拿内部用户 id（工号）
  2. 查 identity_map_b（agent_user_id ↔ 内部用户）
     ├─ case a：无映射（只有工号）
     │    → 调 back `POST /bindings/ensure {emp_no, state}`
     │        back：按工号查 agent_users，无则新建；
     │              做 open_id 绑定（同 channel 已绑相同 agent_user 则幂等）；
     │              返回 agent_user_id
     │    → panel 用返回的 agent_user_id 建 identity_map_b 映射
     └─ case b：有映射
          → 调 back `POST /bindings/confirm {agent_user_id, state}`
              back：据此完成 open_id 绑定
  3. panel 标记绑定完成；用户下一条消息即可路由
```

要点：
- **back 持有绑定状态机**（`binding_states`/`bind_throttle` 随迁）：state 铸造、校验、一次性作废都在 back；front 只做归一化和透传，不持有任何状态。confirm 成功后的「绑定成功/新增渠道」通知经 back 的 outbox 下发（front 持 adapter 负责实际发送）。
- **`find_or_create_by_emp_no`** 是 back 新增能力：工号 → `agent_users` upsert + `channel_bindings` 绑定，幂等。
- 绑定完成后 `agent_users.status=active`，back 的入站门禁才放行。

---

## 7. 审批卡片流程（含文本去重）

`pending_actions` 留 panel。流程：

```
panel tool 方法（如 submit_approval）：
  1. 创建 pending_action（panel 库）
  2. 调 gateway-back `POST /messages` 发审批卡片（带 run_id）
       back：outbox 入队 → front 发渠道；back 记录 card_sent[run_id]=card_msg_id

agent_core 本轮结束发 message.completed（文本）→ back：
  查 card_sent[run_id]：存在 → 丢弃该文本（去重）；不存在 → 正常渲染发送

用户点卡片按钮 → front 收 action 回调、归一化转 back → back 推 panel webhook（5.6）
  → panel 校验 action_token、执行审批、更新 pending_actions
  → panel 调 gateway-back `POST /messages/update` 刷新卡片
```

- **去重状态存 gateway-back**（`card_sent` 或复用 `outbox` 的 run_id 关联），不再依赖 panel 的 outbox。
- 你之前确认的「每轮结束检查是否发过卡片，发了就不忽略文本」逻辑落在 **gateway-back 消费 `message.completed` 时**。

---

## 8. 身份 / 配额 / 会话门禁（入站）

gateway-back 入站处理顺序（取代 panel `inbound.py`）：

1. **身份门禁（唯一门禁）**：只校验 `agent_users[open_id→agent_user].status`；`disabled` → 拒（回固定文案）；`pending` → 回绑定引导；`active` → 放行。
2. **配额**：`usage_records` 判定 `exceeded` → 拒。
3. **会话解析**：`user_sessions` 求 `session_id`（无则建）。
4. **投递**：`post_message(session_id, agent_user_id, ...)` 到 agent_core。

> **已定（2026-12-30）：门禁只校验 agent_user 状态**。原 `inbound.on_message` 的「至少一个可用系统」前置检查（`vault.any_active`，读 panel 的 `vault_tokens`/`identity_map_b`）**取消**，改为按需绑定——用户可先聊天，tool 真正需要某系统而未授权时，走 `authorization_required` 返回绑定链接（与 `docs/10 §7`「按系统工具按需绑定」一致）。hot path 不碰 panel；vault 撤销由 panel 在 tool 执行时实时校验。

---

## 9. 信任与安全权衡

- **agent_core 成为信任锚**：它持有 `agent_user_id` 并在 tool 调用时透传，panel 无条件信任该 header。风险边界：`agent_core` 必须不被攻破、`K_TO_AGENT` 不泄露。这与现状（panel 信任 `K_TO_AGENT` 调 agent_core）同级，未新增攻击面。
- **panel 不再自行解析会话→用户**：消除「panel 从 session 反推用户」的旁路，用户定位单一来源（header）。过渡期双路径（5.4）结束后移除回落。
- **`back→panel` 仅 webhook 推送**：降低循环依赖与级联故障面；panel 不可用时，已绑定用户的消息路由不受影响（只影响新绑定/审批执行，action webhook 可重试）。
- **隐私**：`agent_user_id` 经 header 明文传 panel，属内部东西向流量，可接受；如需更强，可改为短期签名 token（建议后续，非本期）。

---

## 10. 迁移阶段（每阶段可独立部署 + 验证）

> 约束：**`agent_users` 迁移与入站门禁必须同阶段**（panel `inbound`/`resolve` 都读 `agent_users`，表一移走 panel 两处都断）；**`usage_records` 与配额检查必须同走**；**绑定编排与 `agent_users` 同走**。据此排序：

**P0 · agent_user_id 透传（管道，无行为变化）**
- `common/models.py`：`AgentMessageIn` 增可选 `agent_user_id`。
- `agent_core`：`runs.submit` 持久化 `agent_user_id`；`mcp/host.py`、`jobs/client.py` 附 `X-Agent-User-Id`。
- `panel`：`resolve.py`、`jobs/router.py::_resolve` 双路径（有 header 用 header，无则回落 session）。
- 验证：全量 pytest 不变；新增「agent_core 回显 header」「panel resolver 接受 header uid」用例。

**P1 · 出站面迁到 gateway-back**
- 起 gateway-back；`agent_core` emitter 目标重定向到 back。
- 移 `consumers.py` 渲染 + `outbox`/`message_records`/`notices`/`usage_records` 到 back；back 消费事件渲染、记配额、做卡片 dedup（run_id）。
- 移 `reconcile.py` 到 back（事件对账兜底随 emitter 走）：P1 用事件流自建会话目录，P3 随 `user_sessions` 升级全量（§5.2）。
- panel `consumers.py` 退役；panel 入站配额检查**临时**经 `panel→back` REST 读 usage（P3 移除）。
- 验证：出站消息、配额、卡片去重 E2E；panel 入站不变。

**P2 · 身份 + 绑定迁到 gateway-back**
- 移 `agent_users` + 绑定编排到 back（`find_or_create_by_emp_no`、`bind`、`binding_states` 归位）。
- panel OAuth callback 改：查 `identity_map_b` → 调 back `ensure`/`confirm` → 建映射；panel `identity.ensure`/`agent_users` 退役。
- 生命周期事件（`lifecycle.on_disabled/on_enabled`）改为 panel 本地部分 + 调 back `POST /lifecycle/status`（§5.5a）。
- panel 入站 `identity.status` **临时**经 `panel→back` REST（P3 移除）。
- 验证：绑定 a/b 两分支 E2E；`disabled`/`pending` 门禁。

**P3 · 入站面切到 gateway-back（消息面收口）**
- back 入站：身份门禁 + 配额 + 会话（移 `user_sessions`）+ `post_message(agent_user_id)`；`gateway-front → back → agent_core`。
- panel `inbound.py` 退役；**取消前置 `any_active` 门禁**（§8）。
- panel resolver 切到 `X-Agent-User-Id`，**移除 session 回落**与临时 REST；vault 撤销仍由 panel 在 tool 时实时校验。
- 验证：聊天 E2E、审批卡片、配额、绑定、撤销；全量回归。

**P4 · 清理**
- 删 panel 已迁移表/代码/临时 REST；更新 `docs/02`、`05`、`08`、`10`；全量回归 + live 冒烟。

> 若担心中间态过多，P1+P2+P3 可合并为一次「消息面整体切换」大版本（停写窗口 + 全量回归），但单次变更面大、回滚难。**推荐按 P0→P4 渐进**，每阶段可回滚。

---

## 11. 决策记录（原待决问题，2026-12-30 已全部拍板）

1. ~~**前置 `any_active` 门禁**~~：**已定**——门禁只校验 agent_user 状态，前置系统门禁取消（§8）。
2. ~~**`binding_states` 归属**~~：**已定（2026-12-30）——状态机归 back**。front 只是入口网关，只做消息归一化 + ack + 透传，不持有绑定/状态；`channel_bindings`/`binding_states`/`bind_throttle` 随迁 back，confirm 后的通知经 back outbox 下发。
3. ~~**双 outbox 边界**~~：**已定（2026-12-30）——保持两层不合并**。back outbox 决定「发什么」，入队后经 front 现有投递链（`hub_outbox`/`message_deliveries`/`outbound_log`）决定「怎么发/重投」，front 表不动。
4. ~~**`agent_user_id` header 的防伪**~~：**已定——本期明文**（内部东西向 + Bearer 签名保护），后续再评估短期签名 token。
5. ~~**回填窗口**~~：**已定（2026-12-30）——不回填**，切换时清空全部历史数据重建（panel/gateway/agent_core 各库），无存量 run 缺 `agent_user_id` 的边缘问题。
6. ~~**emitter 重定向的兼容**~~：**已定——清库后不再是问题**。重建后 emitter outbox 无待重试旧事件；切换瞬间的在途请求失败后对新目标（back）重试，事件格式相同 + `event_id` 幂等兜底，不做双发。

---

## 12. 文档 / 代码影响清单

- [x] `docs/02-gateway.md`：补 front/back 拆分、新契约。
- [x] `docs/05-target-architecture.md`：panel 职责收窄为业务层；标注本文取代其路由部分。
- [x] `docs/08-control-plane.md` / `08a`/`08b`：身份/配额/会话从 panel 移到 back 的说明。
- [x] `docs/10-agent-core-panel-contract.md`：`AgentMessageIn.agent_user_id`、`X-Agent-User-Id` header、emitter 目标变更。
- [x] `common/models.py`：`AgentMessageIn` 增字段。
- [x] `agent_core/`：run 存 `agent_user_id`（进 context_json）；mcp/jobs 附 header；emitter 目标可配。
- [x] `control_plane/`（panel）：`inbound.py`/`consumers.py`/`reconcile.py`/`identity/`/`sessions.py`/`usage.py` 退役；`lifecycle.py` 改「本地部分 + 调 back」（§5.5a）；MCP/jobs 解析改 header；OAuth callback 改调 back。
- [x] `gateway/`：拆 front/back；back 新增身份/配额/会话/绑定/outbox/事件消费；`hub_client.py` 投递目标 panel→back；`api.py` 的 `/bindings/*` 退役。
- [x] `scripts/`：无（不回填历史数据，切换时清库重建）。
- [x] 各服务测试：新增 header 透传、绑定 a/b、卡片去重、门禁用例。

> 落地位置注：`08`/`08a`/`08b` 实际只有 `08-control-plane-impl.md`（已补拆分注）；
> `10-agent-core-panel-contract.md` 不存在，契约内容已补进实际覆盖它的文档——
> [05](05-target-architecture.md) §5 拆分注（`AgentMessageIn.agent_user_id`）与
> [07](07-agent-impl.md) §4.2 拆分注（emitter 目标、`X-Agent-User-Id`）。