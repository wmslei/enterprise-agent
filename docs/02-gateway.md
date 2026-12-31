# 02 · 网关模块（gateway）

> 对应架构文档 §5、§3.4。网关模块是 Agent 系统面向外部渠道的一侧：**渠道协议适配、外部身份映射（映射 A）、绑定流程、渠道选择与出站路由**。
> 对外接口以 [00-contracts.md](00-contracts.md) 为准，本文定义其内部实现，以及第一阶段唯一的 adapter——简单聊天（simple_chat）。
>
> **front/back 拆分注**（2026-12，见 [13](13-gateway-back-split.md)）：网关已拆为
> **front（归一化网关，:8002，`gateway/`）** 与 **back（业务路由层，:8004，`gateway_back/`）**。
> 映射 A、绑定流程、会话、配额、出站 outbox 全部移入 back；front 只保留渠道协议适配、
> WebSocket 接入与会话归一化。本文 §5–§8 中"网关 ↔ 核心"的契约实际演化为
> "front ↔ back ↔ panel/agent"；拆分终态的拓扑与新契约见本文 §13。

## 1. 职责与边界

| 持有 | 绝不接触 |
|------|---------|
| 外部身份映射表（渠道身份 ↔ agent_user）、渠道凭证、绑定 state、会话路由表 | 内部系统令牌、内部 uid、业务数据、核心的 session / vault |

模块由两部分组成：

```
gateway/
├─ 公共部分：映射 A、绑定流程、渠道选择、出站路由、与核心的通信
└─ adapters/（可插拔）
     ├─ simple_chat   第一阶段，面向 CLI / Web 客户端，对客户端使用 WebSocket
     └─ feishu        以后，事件通道，与 simple_chat 平级
```

- **adapter 只做"渠道协议 ↔ 统一消息"的转换**，不做身份映射、不做渠道选择、不与核心直接通信。
- 公共部分对核心的契约**与具体渠道无关**。WebSocket 是 simple_chat 面向客户端的私有协议（§9），不出现在与核心的契约里。
- 默认端口 `8002`。

## 2. 代码结构

```
gateway/
├─ app.py              FastAPI 装配：挂载操作 API（供核心调用）与各 adapter 的路由
├─ config.py           环境变量
├─ db.py               SQLite
├─ hub.py              GatewayHub：adapter 与公共逻辑之间的唯一入口
├─ bindings.py         映射 A 的读写、解绑
├─ binding_flow.py     未绑定流程：state 生成、限频、链接复用
├─ conversations.py    会话路由表
├─ router.py           渠道选择与出站投递
├─ inbound.py          入站归一化、去重、限流、生成 message.received
├─ core_client.py      向核心 webhook 投递（outbox + 签名 + 重试）
├─ api.py              操作 API：/messages、/messages/{ref}、/bindings/*
└─ adapters/
   ├─ base.py          ChannelAdapter 协议
   └─ simple_chat/     见 §9
```

## 3. adapter 接口

```python
class ChannelAdapter(Protocol):
    name: str                                   # 渠道名，如 "simple_chat"
    supports_update: bool                       # 是否支持原地更新已发消息

    async def start(self, hub: "GatewayHub") -> None: ...
    async def send(self, target: ChannelTarget, message: Message) -> SendResult: ...
    async def update(self, target: ChannelTarget, channel_message_id: str,
                     message: Message) -> SendResult: ...
```

```python
class ChannelTarget:      # adapter 理解的投递目标
    channel_user_id: str
    conversation_ref: str | None
    metadata: dict        # 来自会话路由表，原样交还

class SendResult:
    ok: bool
    channel_message_id: str | None
    error: str | None
```

adapter 通过 `hub` 向公共部分上报：

| 方法 | 用途 |
|------|------|
| `hub.on_inbound(ChannelInbound)` | 用户发来消息 |
| `hub.on_action(ChannelAction)` | 用户点击确认/取消 |
| `hub.on_command(ChannelCommand)` | 网关模块自己处理的命令（目前只有 `/unbind`） |

```python
class ChannelInbound:
    channel: str
    channel_user_id: str          # 渠道内的用户标识（飞书的 open_id 等价物）
    channel_message_id: str       # 渠道内消息 ID，用于去重
    conversation_ref: str         # 渠道内会话标识
    scope: Literal["direct", "group"]
    text: str
    metadata: dict
```

**渠道身份是 `(channel, channel_user_id)` 二元组**，在整个公共部分里不拆开、不省略 channel。

`Message` 渲染由 adapter 负责：`confirm_request` 是渲染成飞书卡片、邮件链接还是结构化帧交给客户端，由各 adapter 决定。
`deleted` 表示撤回一条已投递的消息（如占位符在确认卡片发出后退役），adapter 将其渲染为对应渠道的撤回/移除操作。
adapter 声明 `supports_update=False` 时，公共部分在更新时改为调用 `send` 追加新消息。

## 4. 数据模型（SQLite）

```
channel_bindings(
  id, channel, channel_user_id, agent_user_id, display_name,
  priority, status, created_at, unbound_at, system)
  status: active | unbound
  system: 绑定时授权的业务系统（多系统，10 §6.2；记录用，首条消息
          时以 bound_system 并入 conversation metadata 透传给控制面）
  唯一约束：(channel, channel_user_id) 在 status=active 时唯一；
  另有 (channel, agent_user_id) 在 status=active 时唯一
  （同渠道第二个账号不得绑同一 agent_user，confirm 返回 409，10 §9）

binding_states(
  state_hash, channel, channel_user_id, conversation_ref,
  created_at, expires_at, used_at)

bind_throttle(channel, channel_user_id, window_start, link_count, notice_sent)

conversations(
  conversation_id, channel, channel_user_id, agent_user_id,
  conversation_ref, scope, metadata_json, created_at, last_active_at)

inbound_dedupe(channel, channel_message_id, message_id, created_at)   -- 主键 (channel, channel_message_id)

message_refs(message_ref, agent_user_id, last_seq, created_at)
message_deliveries(message_ref, channel, channel_user_id, channel_message_id)

outbound_log(msg_id, response_json, created_at)                       -- /messages 幂等

core_outbox(event_id, agent_user_id, type, data_json, status, attempts,
            next_attempt_at, last_error, created_at)
  status: pending | sent | dead
```

- `priority`：同一 agent_user 的多个绑定，数字越小越优先，**优先级最高的即"首选渠道"**；默认按绑定先后递增，用户可调整（第一阶段不提供界面）。
- `binding_states` 只存 state 的 SHA-256 哈希，明文只出现在发给用户的链接里。
- `conversations.conversation_id` 由网关模块生成并交给核心；核心回传它，网关模块据此找回渠道与元数据。

## 5. 入站流程

```
adapter.on_inbound
  → 限流（§5.1）
  → 去重：(channel, channel_message_id) 已存在则丢弃
  → 查映射 A：(channel, channel_user_id) → agent_user_id
      ├─ 未命中 → 未绑定流程（§6），不进核心
      └─ 命中   → upsert conversations 得到 conversation_id
                → 写 core_outbox：message.received
                → 立即返回（adapter 向客户端确认已收到）
```

`message.received` 的字段按 00 文档 §3.3 填充：`agent_user_id` 来自映射 A；`context.conversation_id` 为上面的路由表 ID；`context.channel_metadata` 为 adapter 给的 `metadata`，**不解析、不修改**；`context.scope` 取自 adapter。

### 5.1 限流

对每个渠道身份做令牌桶：默认每分钟 20 条，突发 5 条。超限的消息被丢弃，并通过 adapter 回一条"发送过于频繁"（同一窗口内最多提示一次）。
限流发生在查映射之前，所以未绑定的身份也受约束。

### 5.2 命令

`/unbind` 由网关模块直接处理，不进核心：把该渠道身份的绑定置为 `unbound`，回复"已解除绑定"，并向核心发 `binding.removed` 事件（见 00 文档 §3.3）。其他以 `/` 开头的文本（如 `/stop`）**原样当消息转给核心**，由核心解释。

### 5.3 向核心投递（core_outbox）

- worker 取到期记录，`POST {CORE_WEBHOOK_URL}/webhooks/gateway`，信封与签名见 00 文档 §2.2、§3.1，密钥 `K_GATEWAY→CORE`
- `2xx` → `sent`；网络错误、`429`、`5xx` 按 `1s、5s、30s、2m、10m…` 重试，最多 8 次后 `dead`；其他 `4xx` 直接 `dead`
- **同一 `agent_user_id` 的事件严格按入库顺序串行投递**，队首未成功（或未 dead）时后面的事件等待；不同用户互不阻塞。这样用户连发两条消息不会因重试而乱序
- 重试时 `event_id` 不变

## 6. 未绑定流程与绑定确认

### 6.1 未绑定流程

```
未命中映射 A
  → 查 bind_throttle：同一渠道身份 60 秒内最多发出 1 次链接
  → 未超限：
       有未过期且未使用的 state → 复用，重发同一链接
       否则生成新 state：随机 32 字节，有效期 10 分钟，只存哈希
     通过 adapter 回复：
       "你还没有绑定账号，请点击链接完成绑定：<CORE_PUBLIC_URL>/oauth/bind?state=<state>"
  → 超限：同一窗口内至多回复一次"绑定链接已发送，请先完成绑定"，其余丢弃
```

- 群聊（`scope=group`）里未绑定用户 @bot：**不在群里发链接**，通过 adapter 改为私聊引导；adapter 无私聊能力时只回复"请私聊我完成绑定"。simple_chat 没有群聊，此规则在飞书 adapter 实现。
- 此流程不经过核心，不创建 session。

### 6.2 绑定确认 `POST /bindings/confirm`

按 00 文档 §5.3，校验顺序：

1. 验签
2. 按 `state` 的哈希查 `binding_states`：不存在 → `404`；已使用或过期 → `410`
3. 目标渠道身份当前是否已有 `active` 绑定且属于**另一个** agent_user → `409`；属于同一个 agent_user 视为幂等成功
4. **同一事务内**：标记 state 已使用、写 `channel_bindings`（`priority` 为该用户现有最大值 + 1）
5. 通过 adapter 向该渠道身份发"已绑定到 张三（采购部）"
6. 向该 agent_user **已有的其他渠道**发"新增了渠道绑定：simple_chat 账号 xxx"，提示本人确认；若不是本人，可 `/unbind` 或联系管理员

第 5、6 步失败不回滚绑定，只记录日志。

### 6.3 解绑 `POST /bindings/unbind`

按 00 文档 §5.4。置对应绑定为 `unbound`、写 `unbound_at`，关闭该渠道身份相关的会话路由；
之后该渠道身份再发消息会重新进入未绑定流程。`reason=offboarding` 时同时解绑该用户全部渠道。

## 7. 出站流程与渠道选择

### 7.1 `POST /messages`（00 文档 §5.1）

```
验签
→ outbound_log 按 msg_id 查幂等：命中则直接返回首次响应
→ 取 to 的全部 active 绑定，按 priority 升序；为空 → 404 not_found(no_binding)
→ 选渠道（§7.2）
→ 逐个渠道调用 adapter.send，记录每个渠道的结果
→ 写 message_refs + message_deliveries（仅成功的投递）
→ 写 outbound_log，返回响应
```

### 7.2 渠道选择

候选渠道列表的生成规则：

| 条件 | 候选 |
|------|------|
| `mode=reply` 且 `context.conversation_id` 存在，**该会话属于 `to`** | 先尝试会话所在渠道；失败则退到 push 候选（排除已失败的） |
| `mode=reply` 但会话不存在、已关闭，或**不属于 `to`** | 按 `push` 处理 |
| `mode=push` | 按 `priority` 升序的所有 active 绑定 |

投递策略：
- 默认：**依次尝试，第一个成功即停止**，不群发
- `must_deliver=true`：**所有 active 渠道都投递**，响应里逐渠道给出结果
- 响应 `status`：至少一个成功为 `delivered`，全部失败为 `failed`

"会话必须属于 `to`"是硬性检查：即使核心传错 `conversation_id`，也不会把一个用户的消息发到另一个用户的会话里。

### 7.3 更新 `PUT /messages/{message_ref}`

- 以 `message_refs.last_seq` 做乐观检查：请求 `seq` ≤ 已处理值 → 返回 `200 {"applied": false}`；否则**原子地**推进 `last_seq` 再投递（并发更新不会让旧版本覆盖新版本）
- 对 `message_deliveries` 里每个渠道：`supports_update` 为真则调 `adapter.update`，否则调 `adapter.send` 追加新消息
- `message_ref` 不存在 → `404`。`message_ref` 由网关模块签发且不可猜测，更新只能作用于它所记录的那组投递目标

### 7.4 账号被禁用时

网关模块不判断 agent_user 状态。映射 A 保留；核心收到消息后判定用户已禁用，通过 `POST /messages` 回复"账号不可用"。网关模块只负责把这条消息送达。

## 8. 通信安全

| 方向 | 校验 |
|------|------|
| 核心 → 网关模块 API | `K_CORE→GATEWAY` 验签，时间窗 300 秒（00 文档 §2.2）；失败 `401` |
| 网关模块 → 核心 webhook | `K_GATEWAY→CORE` 签名 |

网关模块不持有、也不转发任何内部令牌。`channel_metadata`、渠道身份、`display_name` 之外的内容不写入日志；消息正文默认不记日志。

## 9. simple_chat adapter

### 9.1 定位

模拟"一个外部聊天平台"：有自己独立的账号体系和消息通道。它与内部系统的账号**完全无关**，对应飞书里"open_id 与企业内部工号无关"的关系，因此必须走完整的绑定流程。
CLI 与 Web 是它的两个客户端，二者协议相同。

### 9.2 渠道账号

```
chat_accounts(channel_user_id, display_name, password_hash, created_at)
chat_sessions(token_hash, channel_user_id, expires_at, created_at)
chat_messages(
  id, channel_user_id, direction, payload_json, message_ref,
  created_at, updated_at, version)
  direction: in | out
```

| 接口 | 说明 |
|------|------|
| `POST /chat/register` | `{channel_user_id, display_name, password}`；仅当 `CHAT_ALLOW_REGISTER=true`（演示默认开启） |
| `POST /chat/login` | 返回会话令牌（有效期 12 小时，只存哈希） |
| `POST /chat/logout` | Bearer 令牌删除对应会话行，服务端立即失效；对未知/缺失令牌幂等返回 200 |
| `GET /chat/history?before_id&limit` | 当前账号的历史消息，用于客户端首次加载 |
| `WS /chat/ws` | 实时通道 |

渠道账号只证明"这是聊天平台上的某个用户"，**不代表任何内部身份**。

### 9.3 WebSocket 协议

所有帧为 JSON，带 `type`。连接后 5 秒内必须发 `hello`，否则关闭连接。

**客户端 → adapter**

| type | 字段 | 说明 |
|------|------|------|
| `hello` | `token`、`last_seen_id?` | 认证；`last_seen_id` 用于补发断线期间的消息 |
| `message` | `client_msg_id`、`text` | 用户发消息 |
| `action` | `message_ref`、`action_token`、`action_id` | 点击确认按钮 |
| `ping` | — | 心跳，30 秒一次 |

**adapter → 客户端**

| type | 字段 | 说明 |
|------|------|------|
| `ready` | `channel_user_id` | 认证成功。绑定状态不在此帧：front 不感知绑定（docs/13 §4），未绑定用户发消息后由 back 回绑定引导 |
| `ack` | `client_msg_id`、`id` | 已收到用户消息（先 ACK，不等 agent） |
| `message` | `id`、`message_ref`、`message`、`ts` | 新消息，`message` 为 00 文档 §4 的 `Message` |
| `update` | `message_ref`、`message` | 已发消息的更新（如确认卡片变为"已同意"） |
| `error` | `code`、`message` | 如 `rate_limited`、`too_long`、`unauthorized` |
| `pong` | — | 心跳应答 |

规则：
- `message` 帧由 adapter 直接把结构化的 `Message` 交给客户端，**adapter 不预渲染成文本**，让 CLI 与 Web 各自决定展示方式（Web 渲染按钮，CLI 渲染"输入 y/n"提示）
- 用户消息超过 16 KB：回 `error(too_long)`，不进入后续流程
- 同一账号可同时有多个连接（CLI + Web）：出站消息推给所有连接
- **离线保存**：出站消息先写入 `chat_messages` 再推送，所以账号不在线（审批提醒到达时）也不丢；客户端重连时用 `last_seen_id` 补发，无该字段时只补发未送达过的消息

### 9.4 adapter 行为

- `send`：写 `chat_messages`（`direction=out`），推给在线连接，返回 `channel_message_id = 消息 id`。落库即视为渠道已受理（对应飞书 API 返回成功）
- `update`：更新同一行的 `payload_json` 并 `version + 1`，推 `update` 帧；`supports_update = True`
- 用户 `message` 帧：写 `chat_messages`（`direction=in`），回 `ack`，调用 `hub.on_inbound`；`conversation_ref` 固定为 `chat:<channel_user_id>`，`scope = direct`
- 用户 `action` 帧：校验 `message_ref` 对应的消息属于当前账号，再调 `hub.on_action`。点击者身份取自**该 WebSocket 连接已认证的账号**，不取自帧内容
- 用户消息文本 `/unbind` → `hub.on_command`

### 9.5 `ChannelAction` 的归一化

```python
class ChannelAction:
    channel: str
    channel_user_id: str      # 点击者，来自已认证的连接
    action_token: str
    action_id: str
    message_ref: str
    conversation_ref: str
    metadata: dict
```

公共部分用 `(channel, channel_user_id)` 查映射 A 得到点击者的 `agent_user_id`，生成 `action.invoked`。**网关模块不判断点击者是否有权处理该 token**，那是核心的职责（核心比对 Pending Action 绑定的用户）。点击者未绑定时，回复引导绑定，不进核心。

## 10. 配置

| 变量 | 说明 |
|------|------|
| `CORE_WEBHOOK_URL` | 核心地址，如 `http://localhost:8000` |
| `CORE_PUBLIC_URL` | 核心对**用户浏览器**可达的地址，用于绑定链接 |
| `K_GATEWAY_TO_CORE` / `K_CORE_TO_GATEWAY` | 两个方向的签名密钥 |
| `CHAT_ALLOW_REGISTER` | 是否允许自助注册渠道账号 |
| `DB_PATH` | 默认 `data/gateway.db` |

## 11. 安全不变式

1. **身份只来自映射 A**：核心收到的 `agent_user_id` 只能由已 `active` 的绑定产生，adapter 传来的任何用户字段都不直接作为身份
2. 渠道身份始终是 `(channel, channel_user_id)` 二元组，不同渠道的相同 ID 互不相干
3. 绑定 state 一次性、10 分钟有效、只存哈希；确认时校验并使用在同一事务内完成
4. 回复投递前校验 `conversation` 属于 `to`；否则降级为 push，不向他人会话投递
5. 点击者身份取自已认证的连接，不取自消息内容
6. 网关模块不持有内部令牌、内部 uid；日志不记录消息正文、state、会话令牌
7. 出站渲染时，`Message` 里的文本一律视为不可信纯文本

## 12. 验收清单

自动化测试位于 `tests/gateway/`；契约层面用例见 00 文档 §9。

**映射与身份**
- [ ] 未绑定身份发消息：不产生 `message.received`，收到绑定链接
- [ ] 绑定后发消息：`message.received.agent_user_id` 为映射 A 中的值
- [ ] 两个渠道的相同 `channel_user_id` 互不影响（二元组）
- [ ] 同一渠道身份重复绑定到另一个 agent_user 返回 `409`；同一个 agent_user 重复确认为幂等成功
- [ ] `/unbind` 后再发消息重新进入未绑定流程，并发出 `binding.removed`

**绑定流程**
- [ ] 60 秒内多次未绑定消息：只发出 1 个新链接，期间复用同一个未过期 state
- [ ] state 过期、已使用、不存在分别返回 `410`、`410`、`404`；数据库中无明文 state
- [ ] 绑定成功后该渠道收到"已绑定到 XX"；该用户其他渠道收到新增绑定通知
- [ ] 绑定确认失败（如 `409`）时不产生任何 `channel_bindings` 记录

**出站与渠道选择**
- [ ] `reply` 且会话有效：走会话所在渠道
- [ ] `reply` 但会话不属于 `to`：不投递到该会话，降级为 push
- [ ] `push` 有多个绑定：只发 priority 最小的渠道；首选渠道失败时降级到下一个
- [ ] `must_deliver=true`：所有 active 渠道都投递，响应逐渠道给出结果
- [ ] 没有任何绑定：`404 not_found`（`no_binding`）
- [ ] 同一 `msg_id` 重复请求只投递一次，响应与首次相同
- [ ] 并发更新：旧 `seq` 不会覆盖新 `seq`；不支持更新的渠道降级为追加消息

**核心投递**
- [ ] 核心不可达时事件保持 `pending` 并按退避重试；恢复后补发，`event_id` 不变
- [ ] 同一用户连发 A、B 两条消息，A 重试期间 B 不会先到达核心
- [ ] 不同用户的事件互不阻塞
- [ ] 用户消息被限流后不进入 `core_outbox`

**simple_chat**
- [ ] 未发 `hello` 或令牌无效时连接被关闭
- [ ] 账号离线期间到达的出站消息，重连后补发且不重复
- [ ] CLI 与 Web 同时在线时，两端都收到出站消息与更新
- [ ] `action` 帧中伪造他人 `message_ref` 被拒绝，且不产生 `action.invoked`
- [ ] 超过 16 KB 的消息返回 `too_long`，不入 outbox
- [ ] 渠道账号与内部账号无关：不绑定就无法触发任何 agent 能力

## 13. front/back 拆分终态（docs/13）

> 本节是 [13](13-gateway-back-split.md) 落地后的终态补充。上文 §1–§12 描述拆分前的
> 单进程网关；与本节冲突处，以本节为准。

```
渠道/客户端 ──► gateway front (:8002)   渠道适配 / WS / 会话归一化 / 限流去重
                 │   webhook（K_FRONT_TO_BACK）        ▲ ops API（K_BACK_TO_FRONT）：
                 │   inbound.message / action.invoked  │ 发消息 / 更新消息 / 清除会话
                 ▼                                    │
             gateway back (:8004)   映射 A / 绑定状态机 / 会话 / 配额 / 身份 /
                 │   ▲                 inbox / outbox / 对账
   事件（K_AGENT_TO_BACK）│   │ 命令（K_BACK_TO_AGENT）      │
                 ▼   │                                ▲
             agent_core (:8000)                  panel (:8003)
                                                ──K_PANEL_TO_BACK──►（发卡/绑定确认/生命周期）
                                                ◄──K_BACK_TO_PANEL──（/webhooks/back 动作）
```

**职责划分**

- **front（`gateway/`）**：adapters、WS 协议、`conversations` 表、入站归一化与去重；
  将 `inbound.message`/`action.invoked` 以 Envelope 转发 back；执行 back 的 ops API
  （`POST /messages`、`PUT /messages/{ref}`、会话清除）并投递渠道。
- **back（`gateway_back/`）**：持有 `channel_bindings`（映射 A）、sessions、usage、
  binding_flow、inbox（幂等消费）、outbox（send/update/action，per-user 有序）、
  reconciler（front 丢失事件的对账巡检）。对外端点：`/webhooks/front`、
  `/webhooks/agent`、`POST /messages`（panel 发卡/回复）、`/messages/update`、
  `/bindings/confirm`、`/bindings/ensure`、`/lifecycle/status`、
  `GET /identity/status`。

**新契约**（`common/models.py`，docs/13 §5）

| 方向 | 契约 | 密钥 |
|------|------|------|
| front → back | Envelope 包裹 `InboundMessage` / `ActionInvoked` | `K_FRONT_TO_BACK` |
| back → front | `SendMessageRequest` / `UpdateMessageRequest`（ops API） | `K_BACK_TO_FRONT` |
| back → panel | Envelope 包裹 `ActionInvoked` → `/webhooks/back` | `K_BACK_TO_PANEL` |
| panel → back | `SendMessageRequest`、绑定确认/ensure、生命周期（REST） | `K_PANEL_TO_BACK` |
| agent → back | 裸 `AgentEvent` → `/webhooks/agent` | `K_AGENT_TO_BACK` |
| back → agent | `AgentMessageIn`（**新增 `agent_user_id`**）等命令面 | `K_BACK_TO_AGENT` |

`agent_user_id` 只由 back 产生和持有；agent_core 只透传（进 `runs.context_json`，
调 panel MCP/jobs 时附 `X-Agent-User-Id` header）；panel 只在收到该 header 时用它定位用户。
