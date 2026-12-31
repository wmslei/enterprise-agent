# 00 · 模块间契约

> 本文定义三个模块（网关模块、Agent 核心、内部系统）之间的全部对接接口。
> 总体设计见 [架构文档](architecture.md) §8；各模块内部实现见 `01`～`04` 文档。
> 契约的代码形态是 `common/` 下的 pydantic 模型，本文是它们的规范来源。
>
> **v1 实现注**（2026-12）：事件消费方为控制面——三个 webhook 实际由
> `control_plane`（:8003，`/webhooks/gateway`、`/webhooks/internal`、
> `/webhooks/agent`）接收，本文 C1–C4 中的"核心"在 v1 拓扑中对应控制面
> （密钥名相应为 `K_GATEWAY_TO_HUB` 等，见 [.env.example](../.env.example)）。
> 信封与事件模型（`common/`）本身不变。详见
> [05](05-target-architecture.md) §4 与 [08](08-control-plane-impl.md)。
>
> **多系统注**（2026-12，见 [10](10-multi-system.md)）：`/webhooks/internal`
> 已拆为 `/webhooks/systems/{system}`（oa/hr 各一，按系统独立签名密钥）；
> OAuth 客户端与内部系统 API 地址不再用单数 env，统一由
> `OAUTH_SYSTEMS_JSON` 提供；本文其余"内部系统"相关条目按此理解。
>
> **front/back 拆分注**（2026-12，见 [13](13-gateway-back-split.md)）：上条 v1 注中
> "事件消费方为控制面"已更新为——C1 的接收方改为 **gateway-back**
> （`/webhooks/front`，密钥 `K_FRONT_TO_BACK`）；C3 的网关操作 API 拆为
> back 的 ops API（`K_BACK_TO_FRONT`）与 panel→back 的 REST（`K_PANEL_TO_BACK`）；
> agent 事件 webhook 为 `/webhooks/agent`（`K_AGENT_TO_BACK`）；C2 内部系统事件
> 仍由 panel 接收（`/webhooks/systems/{system}`）。密钥全表见
> [.env.example](../.env.example)。

## 1. 总览

```
网关模块 ──webhook──► 核心 ◄──webhook── 内部系统
网关模块 ◄──操作 API── 核心 ──操作 API──► 内部系统
浏览器   ──OAuth 回调──► 核心   （仅绑定流程）
```

| # | 接口 | 提供方 | 调用方 | 认证 |
|---|------|--------|--------|------|
| C1 | `POST /webhooks/gateway` | 核心 | 网关模块 | HMAC 签名（密钥 `K_GATEWAY→CORE`） |
| C2 | `POST /webhooks/internal` | 核心 | 内部系统 | HMAC 签名（密钥 `K_INTERNAL→CORE`） |
| C3 | 网关模块操作 API（§5） | 网关模块 | 核心 | HMAC 签名（密钥 `K_CORE→GATEWAY`） |
| C4 | 内部系统操作 API（§6） | 内部系统 | 核心 | 用户令牌（OAuth Bearer） |
| C5 | OAuth 绑定入口与回调（§7） | 核心 | 用户浏览器 | state + 浏览器 cookie |

要点：
- 服务间均为**无状态 HTTP/JSON**，不使用长连接。
- 两个 webhook 的密钥相互独立；任何一方的密钥泄露不影响另一方。
- 核心的所有对外动作都是"调用对方 API"；核心的 webhook **只接收事件，不返回业务数据**。

## 2. 通用约定

### 2.1 编码与标识

- 请求/响应均为 `application/json; charset=utf-8`；路径带版本前缀，下文省略 `/v1`。
- 时间一律 ISO 8601 UTC，如 `2026-12-17T12:00:00Z`。
- ID 均为不透明字符串，调用方不得解析其结构：`agent_user_id`（如 `u_12345`）、`event_id`、`msg_id`、`message_ref`、`action_token`。
- `content` 文本为 UTF-8，单条上限 16 KB；超出由网关模块截断并提示用户。

### 2.2 服务间签名（C1、C2、C3）

请求头：

| 头 | 含义 |
|----|------|
| `X-Timestamp` | 发送时刻，Unix 秒 |
| `X-Signature` | `hex(HMAC_SHA256(secret, X-Timestamp + "." + 原始请求体))` |

接收方校验：签名一致（常量时间比较）；`|now - X-Timestamp| ≤ 300s`，否则 `401 invalid_signature`。
重放由 `event_id` / `msg_id` 幂等兜底，不依赖时间窗。

### 2.3 统一错误格式

```json
{ "error": { "code": "invalid_signature", "message": "…", "details": {} } }
```

| HTTP | code | 含义 | 发送方是否重试 |
|------|------|------|----------------|
| 400 | `bad_request` | 格式错误、缺字段 | 否 |
| 401 | `invalid_signature` / `invalid_token` | 验签失败 / 令牌无效或过期 | 否（令牌过期按 §6.1 刷新后重试） |
| 403 | `forbidden` | 无权限；或事件类型不属于该来源 | 否 |
| 404 | `not_found` | 资源不存在（或无权可见，见 §6.4） | 否 |
| 409 | `conflict` / `version_conflict` | 状态冲突 / 单据版本已变 | 否 |
| 410 | `expired` | state、action_token 已过期 | 否 |
| 422 | `unknown_event_type` / `validation_error` | 类型未知 / 字段校验失败 | 否 |
| 429 | `rate_limited` | 限流，带 `Retry-After` | 是 |
| 5xx | `internal_error` | 接收方暂时故障 | 是 |

### 2.4 重试与幂等

- **发送方重试**：仅对网络错误、429、5xx；指数退避 `1s → 5s → 30s → 2m → 10m`，最多 8 次，之后进入死信并告警。
- **幂等键**：webhook 用 `(来源, event_id)`；核心调网关模块用 `msg_id`；审批决定用 `Idempotency-Key` 头。
  同一键的重复请求返回**与首次相同的结果**，不重复产生副作用。
- **顺序**：不保证跨事件顺序。核心对同一 `agent_user_id` 的事件按到达顺序在 inbox 中串行处理；
  状态类事件（如 `approval.changed`）带 `version`，核心以版本号判新旧，旧版本事件忽略。

## 3. 核心 webhook（C1、C2）

### 3.1 统一信封

```json
{
  "event_id": "evt_01HZ…",
  "type": "message.received",
  "ts": "2026-12-17T12:00:00Z",
  "data": { }
}
```

| 字段 | 说明 |
|------|------|
| `event_id` | 发送方生成，全局唯一；重试时**保持不变** |
| `type` | 事件类型，按端点区分来源，不加来源前缀 |
| `ts` | 事件发生时间 |
| `data` | 随 `type` 变化，见下 |

### 3.2 处理规则（两个端点相同）

```
验签 → 解析信封 → type 是否属于本端点？ → 按 (来源, event_id) 去重 → 校验 data → 写 inbox → 返回 202
```

- 成功：`202 {"accepted": true}`；重复事件同样返回 `202`（不再次入队）。
- type 不属于本端点：`422 unknown_event_type`。type 白名单是端点的固有属性，不靠运行时配置。
- **入队前不做业务处理**，所以 202 的延迟与 agent 运行时间无关。
- 入队成功之后的失败（如用户被禁用）由核心通过操作 API 通知用户，不会反映在 webhook 响应里。

### 3.3 网关模块事件 `POST /webhooks/gateway`

#### `message.received` 用户发来消息

```json
{
  "agent_user_id": "u_12345",
  "message_id": "m_9f3…",
  "context": {
    "conversation_id": "c_abc",
    "reply_to": "m_8e1…",
    "scope": "direct",
    "channel_metadata": {}
  },
  "content": "查下我的待办",
  "attachments": []
}
```

| 字段 | 说明 |
|------|------|
| `agent_user_id` | 网关模块已通过映射 A 归一化的身份。**核心只信任此字段**，不接受其他身份信息 |
| `message_id` | 网关模块生成的消息 ID，用于核心回复时 `reply_to` |
| `context.conversation_id` | 渠道无关的会话标识，核心原样回传，用于"原渠道就地回复" |
| `context.scope` | `direct`（私聊）或 `group`（群聊，第一阶段不启用，字段预留）。群聊时 `agent_user_id` 为发消息者 |
| `context.channel_metadata` | 渠道私有信息，**核心不解析，只透传**回给网关模块 |
| `attachments` | 第一阶段恒为 `[]`，预留 |

核心不应出现任何渠道概念（open_id、渠道名）；`channel_metadata` 对核心是不透明黑盒。

#### `binding.removed` 渠道绑定被移除

```json
{ "agent_user_id": "u_12345", "channel": "simple_chat", "reason": "user_request", "remaining_bindings": 1 }
```

由网关模块在用户自行解绑（如 `/unbind` 命令）时发出，核心据此审计；`remaining_bindings` 为 0 时核心可决定是否清理令牌。
核心发起的解绑（§5.4）不产生此事件。这里的 `channel` 仅用于审计，不得进入业务逻辑。

#### `action.invoked` 用户点击确认/取消

```json
{
  "agent_user_id": "u_12345",
  "action_token": "act_7d2…",
  "action_id": "approve",
  "context": { "conversation_id": "c_abc", "message_ref": "mr_41b", "scope": "direct", "channel_metadata": {} }
}
```

- 只带 `action_token` 和被点的 `action_id`，**不带任何业务参数**；参数从核心保存的 Pending Action 读取。
- `agent_user_id` 是**点击者**。核心校验它与 Pending Action 绑定的用户一致，否则拒绝。

### 3.4 内部系统事件 `POST /webhooks/internal`

内部系统用**内部 uid** 标识人，核心用映射 B 转为 `agent_user_id`；查不到映射的事件记录后丢弃（该人尚未使用 agent）。
事件只带标识和版本，**详情由核心带用户令牌回查**，避免 webhook 载荷成为数据泄露面。

#### `approval.created` 新审批待办

```json
{ "approval_id": "ap_1001", "version": 1, "approver_uid": "e0042", "applicant_uid": "e0107" }
```

#### `approval.changed` 审批状态变化

```json
{ "approval_id": "ap_1001", "version": 3, "status": "approved", "operator_uid": "e0042", "applicant_uid": "e0007" }
```

`status`：`pending | approved | rejected | withdrawn`。核心据此使相关 Pending Action 失效或刷新已发出的卡片；并向申请人（`applicant_uid`，经映射 B）推送处理结果通知。

#### `user.disabled` / `user.enabled` 账号停用/恢复

```json
{ "uid": "e0042" }
```

核心据此禁用/恢复 agent_user，并执行架构文档 §3.2 的联动（吊销令牌、中止 run、使 Pending Action 失效）。

## 4. 核心发出的消息模型

核心对网关模块只表达"**发给谁、发什么**"，消息类型与渠道无关。

### 4.1 `Message` 联合类型（字段 `type`）

**`text`**
```json
{ "type": "text", "text": "你有 2 条待办" }
```

**`confirm_request`** 需要人确认的动作（卡片、邮件链接、命令行提示均由网关模块渲染）
```json
{
  "type": "confirm_request",
  "action_token": "act_7d2…",
  "title": "审批：王五的采购申请",
  "summary": "超预算 12%，金额 ¥45,000",
  "details": [ { "label": "申请人", "value": "王五（采购部）" }, { "label": "金额", "value": "¥45,000" } ],
  "actions": [
    { "id": "approve", "label": "同意", "style": "primary" },
    { "id": "reject",  "label": "拒绝", "style": "danger" }
  ],
  "expires_at": "2026-12-17T13:00:00Z"
}
```

**`action_result`** 动作处理后的结果，用于更新原确认消息
```json
{ "type": "action_result", "status": "success", "text": "已由你于 12:03 同意" }
```
`status`：`success | failed | expired | cancelled`。

### 4.2 展示约束

- `title`、`summary`、`details[].value` 里可能含**不可信内容**（如申请事由），网关模块渲染时必须当纯文本处理，不得解释为标记或链接。
- `actions[].id` 取值只在对应 `action_token` 内有意义，由核心定义；网关模块只回传，不解释。

## 5. 网关模块操作 API（C3，核心调用）

### 5.1 `POST /messages` 发送消息

```json
{
  "msg_id": "out_5a1…",
  "to": "u_12345",
  "message": { "type": "text", "text": "已处理" },
  "context": { "conversation_id": "c_abc", "reply_to": "m_9f3…", "channel_metadata": {} },
  "delivery": { "mode": "reply", "must_deliver": false }
}
```

| 字段 | 说明 |
|------|------|
| `msg_id` | 核心生成，**幂等键**；重试时不变 |
| `to` | agent_user_id。**核心不指定渠道** |
| `context` | 可选。有则表示这是对某次入站的回复，网关模块优先走原渠道；无则为主动推送 |
| `delivery.mode` | `reply`（就地回复）或 `push`（主动推送）。`reply` 但无可用上下文时降级为 `push` |
| `delivery.must_deliver` | `true` 时才允许多渠道同发（紧急、必达类），默认 `false` |

网关模块的渠道选择（架构文档 §5.4）：`reply` 走原渠道；`push` 只发首选渠道，失败降级下一渠道；`must_deliver` 才多发。

响应 `200`：

```json
{
  "msg_id": "out_5a1…",
  "message_ref": "mr_41b",
  "status": "delivered",
  "deliveries": [ { "channel": "simple_chat", "status": "delivered", "error": null } ]
}
```

- `status`：`delivered`（至少一个渠道成功）｜`failed`（全部失败）。`deliveries` 逐渠道给出结果。
- `message_ref`：网关模块签发的不透明引用，核心保存，用于后续更新这条消息。
- 用户在网关模块没有任何绑定：`404 not_found`（`details.reason = "no_binding"`）。
- **`deliveries[].channel` 只用于审计与排障，核心业务逻辑不得依赖它。**

### 5.2 `PUT /messages/{message_ref}` 更新已发消息

```json
{ "seq": 2, "message": { "type": "action_result", "status": "success", "text": "已同意" } }
```

- `seq` 单调递增；网关模块只接受 `seq` 大于已处理值的更新，旧的忽略（返回 `200`，`applied=false`）。
- 渠道不支持原地更新（如纯文本命令行）时，网关模块自行降级为追加一条新消息，不报错。
- 更新频率由核心控制（建议同一消息每秒不超过 1 次），网关模块也可对渠道频控做合并。

### 5.3 `POST /bindings/confirm` 绑定确认

由核心在 OAuth 回调完成后调用（流程见 §7）。

```json
{ "state": "bs_3c9…", "agent_user_id": "u_12345", "display": { "name": "张三", "department": "采购部" } }
```

网关模块校验：state 存在、未过期、未使用；该渠道身份未绑定其他 agent_user。成功后写映射 A，向该渠道发"已绑定到 张三（采购部）"，并通知该 agent_user 已有的其他渠道。

| 响应 | 含义 |
|------|------|
| `200 {"bound": true}` | 成功；`state` 立即失效 |
| `410 expired` | state 过期或已使用 |
| `404 not_found` | state 不存在 |
| `409 conflict` | 该渠道身份已绑定其他 agent_user |

### 5.4 `POST /bindings/unbind` 解绑

```json
{ "agent_user_id": "u_12345", "channel": "simple_chat", "reason": "user_request" }
```

`channel` 省略表示解绑该用户全部渠道。`reason`：`user_request | admin | offboarding`。
只删除映射 A，不影响核心侧的 agent_user 与令牌（令牌清理由核心负责）。

## 6. 内部系统操作 API（C4，核心调用）

所有接口以 `Authorization: Bearer <用户令牌>` 调用，**服务端据令牌识别用户并鉴权，不接受请求里自报的用户身份**。
此处只定接口轮廓，数据模型与规则见 `01-mock-internal.md`。

### 6.1 认证（OAuth 2.0 授权码流程）

| 接口 | 说明 |
|------|------|
| `GET /oauth/authorize?client_id&redirect_uri&state&scope&response_type=code` | 登录并授权页面（面向浏览器） |
| `POST /oauth/token` | `grant_type=authorization_code` 或 `refresh_token`；返回 `access_token`（短期，如 15 分钟）、`refresh_token`、`expires_in`、`scope` |
| `POST /oauth/revoke` | 吊销令牌（用户禁用、解绑、登出时使用） |
| `GET /api/me` | 令牌对应的用户：`uid`、`name`、`department`、`roles`、`status` |

- 核心用 `client_id` + `client_secret` 换令牌；`redirect_uri` 必须与注册值**完全一致**。
- `access_token` 过期返回 `401 invalid_token`，核心用 `refresh_token` 刷新后重试一次；
  刷新失败（被吊销、账号停用）视为授权失效，通知用户重新绑定授权，**不静默失败**。
- 账号停用后，该用户所有令牌立即不可用。

### 6.2 审批

| 接口 | 说明 |
|------|------|
| `GET /api/approvals?role=approver&status=pending` | 当前用户作为审批人的待办列表 |
| `GET /api/approvals/{id}` | 单据详情，含 `version` |
| `POST /api/approvals/{id}/decision` | 请求体 `{"decision":"approve\|reject","version":3,"comment":"…"}`，需 `Idempotency-Key` 头 |

- 仅**指定审批人本人**的令牌可处理；否则 `403 forbidden`。
- `version` 与服务端当前版本不一致返回 `409 version_conflict`，保证"用户确认的版本就是执行的版本"。
- 单据已终态时再次处理返回 `409 conflict`；同一 `Idempotency-Key` 重复提交返回首次结果。

### 6.3 文档检索（RAG）

| 接口 | 说明 |
|------|------|
| `POST /api/docs/search` | `{"query":"…","top_k":5}` → `{"results":[{"doc_id","chunk_id","title","snippet","score"}]}` |
| `GET /api/docs/{doc_id}` | 文档全文，需有访问权限 |

**权限过滤在内部系统的检索层完成**：返回结果只含该令牌用户有权查看的文档；核心不做、也不应依赖二次过滤。

### 6.4 可见性与错误

用户无权查看的资源，列表中不出现；按 ID 直接访问时返回 `404 not_found`（不用 403，避免泄露资源存在性）。
对用户"有权看、无权改"的资源写操作才返回 `403`。

## 7. OAuth 绑定入口与回调（C5）

由核心身份服务提供，面向用户浏览器：

| 接口 | 说明 |
|------|------|
| `GET /oauth/bind?state=<bs_…>` | 绑定入口。网关模块发给用户的链接指向这里 |
| `GET /oauth/callback?code&state` | 内部系统授权完成后的回调（即注册给内部系统的 `redirect_uri`） |
| `GET /oauth/reauth?ticket=<…>` | 重新授权入口。令牌失效时由**核心**经 `POST /messages` 把链接发给已绑定用户；回调要求登录身份与映射 B 一致，不再调用网关模块 |

流程：

```
1. 网关模块生成 state（绑定渠道身份、一次性、10 分钟有效），在渠道里发出 <核心>/oauth/bind?state=…
2. 用户打开链接 → 核心：设置一次性 cookie nonce，用 nonce 与 state 派生 OAuth state，302 到内部系统 /oauth/authorize
3. 用户在内部系统登录并授权 → 内部系统 302 回 /oauth/callback?code&state
4. 核心校验 cookie nonce 与 state 一致（防登录 CSRF）→ 用 code 换令牌 → GET /api/me
5. 账号存在且启用？否 → 展示失败页，不继续
6. 建立/复用 agent_user，令牌写 vault（映射 B）
7. 核心调网关模块 POST /bindings/confirm（§5.3）
8. 成功 → 展示"绑定成功"；失败 → 展示原因，并清理刚写入的令牌
```

安全要点：
- 核心**不自行判断 state 有效性**，只透传给网关模块，由持有渠道身份的一方裁决。
- cookie nonce 把"发起授权的浏览器"与"回调的浏览器"绑定，防止他人诱导用户完成别人发起的绑定。
- 第 8 步失败或用户中途放弃产生的令牌，按 TTL 清理。
- 以内部系统为准入依据：账号不存在或已停用时，绑定失败。

## 8. 配置项汇总

| 配置 | 持有方 | 用途 |
|------|--------|------|
| `K_GATEWAY→CORE` | 网关模块、核心 | 签 / 验 C1 |
| `K_INTERNAL→CORE` | 内部系统、核心 | 签 / 验 C2 |
| `K_CORE→GATEWAY` | 核心、网关模块 | 签 / 验 C3 |
| `OAUTH_CLIENT_ID` / `OAUTH_CLIENT_SECRET` / `OAUTH_REDIRECT_URI` | 核心；内部系统注册 | C5 授权码流程 |
| `CORE_WEBHOOK_URL`、`GATEWAY_API_URL`、`INTERNAL_API_URL` | 各调用方 | 对端地址 |

密钥只放环境变量，不入库、不进日志。

## 9. 验收清单

契约层面的用例，实现后写成自动化测试（位于 `tests/contracts/`）：

**签名与幂等**
- [ ] 签名错误、时间戳超出 300 秒的 webhook 返回 `401`，且不入 inbox
- [ ] 重复 `event_id` 返回 `202`，核心只处理一次
- [ ] 用 `K_GATEWAY→CORE` 签名调用 `/webhooks/internal` 返回 `401`（密钥不互通）
- [ ] 向 `/webhooks/gateway` 发 `approval.created`、向 `/webhooks/internal` 发 `message.received` 均返回 `422`
- [ ] 重复 `msg_id` 调用 `POST /messages`，只投递一次，返回与首次相同的 `message_ref`
- [ ] 重复 `Idempotency-Key` 的审批决定只生效一次

**身份与权限**
- [ ] 内部系统忽略请求里自报的用户标识，只按令牌鉴权
- [ ] 用户 A 的令牌无法读取/处理用户 B 的审批，按 ID 直访返回 `404`
- [ ] 文档检索结果不含该令牌用户无权访问的文档
- [ ] `action.invoked` 的点击者与 Pending Action 绑定用户不一致时被拒绝
- [ ] 带过期 / 已吊销令牌调用返回 `401`；账号停用后该用户令牌立即失效
- [ ] 审批决定的 `version` 与当前不一致返回 `409 version_conflict`

**绑定**
- [ ] state 一次性：二次使用返回 `410`；过期返回 `410`
- [ ] cookie nonce 与 state 不匹配的回调被拒绝
- [ ] 内部账号不存在或已停用时绑定失败，且 vault 中不残留令牌
- [ ] 同一渠道身份绑定第二个 agent_user 返回 `409`

**消息与渠道无关性**
- [ ] 核心代码与 `common/` 契约模型中不出现渠道专有字段（open_id 等）；`channel_metadata` 仅透传
- [ ] `push` 默认只发首选渠道；仅 `must_deliver=true` 才多渠道
- [ ] 旧 `seq` 的更新被忽略
- [ ] 渠道不支持原地更新时降级为新消息，不报错

**可靠性**
- [ ] webhook 在核心 agent 运行期间仍能快速返回 `202`
- [ ] 发送方对 5xx / 429 按退避重试，对 4xx 不重试，超限进入死信

## 10. 暂未覆盖（后续迭代）

- 附件（`attachments`）的格式与大小限制
- 群聊（`scope=group`）的会话归属与可见性规则
- 流式输出的更新粒度（当前以 `PUT /messages` 的整条更新承载）
- 内部系统事件的轮询兜底
