# 05 · 目标架构：控制面化演进

> 本文记录一次架构讨论的结论：把现有"Agent 核心"拆分演进为
> **控制面（业务层 + agent 的前端）** 与 **纯服务端 Agent**，并给出
> 两者之间、以及 Agent 与 MCP 工具面之间的契约设计。
> 整理日期：2026-12-21。现状实现见 `architecture.md` 与 `00`～`04` 文档；
> 本文是演进方向，落地节奏见 §10。
>
> 修订二（2026-12-21）：整体性评审后补全异常路径与生命周期契约——
> 授权失效处理（§5.4）、对账与超时（§5.5）、事件顺序（§5.2）、
> session 生命周期与删除（§3.1/§5.1）、入站路由（§4.2）、
> prompt 归属（§3.2）、第三方 MCP 用户解析（§6.5）、数据敏感级（§3.1）。
>
> 修订四（2026-12）：多系统支持与按需绑定已落地，见
> [10](10-multi-system.md)；本文"内部系统"相关条目按 oa/hr 两系统理解，
> 新增终态事件 `run.authorization_required`（§5.4 同族，10 §7）。
>
> **front/back 拆分注**（2026-12，见 [13](13-gateway-back-split.md)）：panel 职责
> 收窄为**纯业务层**（身份映射 B / OAuth / pending_actions / approvals / 系统适配器）。
> 本文"控制面承担消息路由、身份映射、配额、会话"的部分已由 **gateway-back（:8004）**
> 接管——13 取代本文 §4.2/§5 的相应职责描述；§5"控制面 ↔ agent"契约的对接方
> 实为 gateway-back。网关拆为 front + back，见 [02](02-gateway.md) §13。
>
> 修订三（2026-12-21）：二次评审修正——
> 身份边界回归（open_id 留在 gateway，中台只认 agent_user，§4.2）、
> token 改为 run 启动时惰性签发（§5.1/§7.1，解决排队 vs TTL 缝隙）、
> 事件回放端点对账（§5.5）、授权失效快速路径（§5.4）、
> 心跳事件（§5.2）、DELETE 409 语义与 `<<DATA>>` 包装责任（§5.1）、
> gateway 转发失败兜底提示（§4.2/§5.5）、事件持久化要求（§5.2）。
>
> 修订四（2026-12-21）：**调度队列前移**——
> per-session 排队归中台（§4.3），agent 不再排队、只保留
> session 单 run 不变量（并发返回 409）；token 随之改回
> 随 `POST /runs` 携带（撤销修订三的惰性签发），恢复
> "中台→agent 只有 API、agent→中台只有 webhook"的纯方向（§8）。
>
> 修订五（2026-12-21）：**补齐企业治理与运维四件套**（对标
> AgentCore Policy/Observability/Evaluations 等平台模块）——
> 新增 §12：策略层（§12.1）、可观测性（§12.2，run_id 全链路
> 贯穿，解决原 trace 传播开放问题）、评测（§12.3）、成本管控
> （§12.4）；§4.1 确认决策改由策略驱动，§10 增加 P5 阶段。
>
> 修订六（2026-12-21）：**队列回归 agent 侧 + dequeue 时按需取凭证**——
> per-session run 队列归 agent（DB 持久化、认领式出队、深度上限 3），
> 中台退化为无状态转发；token 不再随 `POST /runs` 携带，改由 agent
> 出队时向中台 fetch（仅配置 per_run MCP 时），取失败语义 = run 不启动、
> 消息留队重试；方向规则改述为命令面/事件面/凭证面三平面（§8）。
> 本修订取代修订四"队列归中台"的决策。
>
> 修订七（2026-12-21）：**run token 机制整体退役，改 session_id 实时解析**——
> agent 调中台 MCP 只携带 {agent 服务凭证, X-Session-Id, X-Run-Id}，
> 中台 MCP 验服务凭证后按 session_id → agent_user → vault 实时解析并
> 校验授权（§7）；签发时机/TTL/多机存储/凭证 fetch 接口/凭证面全部
> 取消，方向规则回到命令面/事件面两平面 + 独立的工具面（§8）。
> 队列仍归 agent 侧（保留修订六）。修订三～六围绕 token 的机制演进
> 至此终结。消息端点定名 `POST /sessions/{session_id}/messages`：
> 语义 = 给 session 递消息，run 创建权在 agent，run_id 由 agent 分配、
> 中台只作关联键。
>
> 命名修订（2026-12-21）：模块"中台"更名为**控制面（Control Plane）**——
> 该模块职责是身份解析、授权、工具代理、审批、审计，全是"控制"不含
> 执行；agent 才是执行面。命名对标 LangGraph Platform 的
> control plane / data plane 划分，避免"中台"的行业歧义（组织级共享
> 能力平台）。**下方修订二～七的历史记录保留旧名"中台"不改**，正文
> 及后续内容一律用"控制面"。

---

## 1. 动机

现有三模块（gateway / agent_core / mock_internal）中，agent_core 同时承担了
两类职责：

1. **AI 编排**：LLM 循环、session、工具调用、回复生成；
2. **业务集成**：OAuth 绑定与凭证保管（vault）、内部用户映射、审批业务
   （pending_actions、决策卡）、与内部系统通信。

两类职责的变更频率、安全边界、复用方式都不同：业务集成会随接入系统增多而
膨胀，且涉及全部用户凭证；AI 编排则应保持稳定、可被任意调用方复用。
因此演进目标：**agent 退化为纯粹的 AI Agent，业务逻辑整体抽到控制面**。

## 2. 目标架构总览

```
飞书 / 企微 / Web / CLI …（渠道）
        │
gateway（渠道网关：协议适配、渠道身份映射 open_id↔agent_user、投递）
        │  webhook（agent_user_id + 归一化消息）/ 操作 API
控制面（业务层 + agent 的"前端"）
        │  ① 无状态转发：直接 POST /sessions/{id}/messages（不带任何凭证）──► agent
        │  ② 消费 agent 事件流，决定发/忽略/渲染成卡片
        │  ③ 自身业务：OAuth/vault、agent_user↔session 映射、
        │     internal 通信、pending_actions（HITL 决策卡）
        │     + session_id→用户解析（承载控制面 MCP，§7）
        │
agent（纯服务端 Agent，Codex 服务端模式）
        │  自管 session（完整历史）、per-session run 队列（深度上限 3）、
        │  run 循环、内置工具 + MCP 工具（调用带 session_id）、
        │  对外吐类型化事件流
        │
MCP server 们（独立工具面，可由任意服务提供）
        ├─ 控制面 MCP：审批、RAG（代用户行动，session_id 解析，§7）
        ├─ 其他业务服务 MCP（static 或无鉴权）
        └─ …
```

关键关系：

- **控制面对 agent 而言只是一个"前端"**：它 POST 消息、消费事件、按自己的
  渲染策略决定用户看到什么。未来的 Web 前端实现**同一套前端契约**，
  agent 不需要任何改动。
- **业务 MCP 是独立的一块**，与"控制面给 agent 的前端契约"在结构上没有
  必然关系——MCP 可以由任意服务提供，agent 只是 MCP host。
- agent **没有用户概念**：只认 `session_id`，不认 open_id、不认
  agent_user、不认 uid。
- **控制面也不碰渠道身份**：只认 `agent_user_id`，open_id 始终留在
  gateway（§4.2）——原有"网关模块持外部身份、业务侧持内部身份"
  的边界原则完整保留。
- **控制面不排队**：直接转发，agent 受理即入队（per-session 队列，
  §4.3）；用户凭证不经过队列也不经过消息——agent 调 MCP 时携带
  session_id，控制面实时解析用户（§7），控制面不持有任何队列或 busy 状态。

## 3. Agent 模块定义

agent 是一个完整的、自包含的服务端 agent，职责恰好六样：

| 职责 | 说明 |
|------|------|
| session 存储 | **完整对话历史**：user / assistant / tool_use / tool_result 成对落库，跨 run 恢复无丢失 |
| run 队列 | per-session 待处理消息队列：DB 持久化、认领式出队、深度上限 3（§4.3） |
| run 循环 | 出队 → 组 prompt → LLM → 工具循环 → 产出事件流 |
| 内置工具 | 仅限通用能力（时间、计算器等），**不含任何业务知识** |
| MCP host | 按配置连接 MCP server，合并工具清单（见 §6） |
| 事件流输出 | 对一切调用方吐同一套类型化事件（见 §5.2） |

明确**不做**的事：不认识用户、不做授权判断、不存任何用户凭证
（§7——MCP 调用只携带 session_id 与服务凭证）、不发渠道消息、不碰
业务状态。session 单 run 不变量仍然保持——队列就是它的实现形态
（§4.3）；409 只留作竞态防御兜底。

### 3.1 session 归属与生命周期

- session 的内容（历史、压缩、恢复）完全归 agent；
- `channel_user ↔ session_id` 的映射、会话归一（跨渠道是否同一 session）
  归控制面；
- 控制面 POST 消息时只给 `session_id`，agent 据此装载历史。

这也顺带解决了早期讨论的问题：session 必须保存与 LLM 交互的完整历史
（含 tool_use/result 配对），否则跨 run 就是丢上下文。在"agent 自管
session"的形态下这天然成立。

**session_id 由控制面生成**，agent 首见自动创建（无需单独的创建接口，
避免两阶段状态不一致）；配套生命周期接口见 §5.1。

**数据敏感级**：session 库保存完整 tool_result，其中含审批内容等业务
数据——agent DB 的数据敏感级因此上升，必须配套保留/清理策略；且
**用户解绑或注销时，控制面必须调用 session 删除接口**（§5.1），否则
残留历史即是合规漏洞。

### 3.2 prompt 归属与业务约束

agent 的 system prompt **通用化**：只含对话风格、工具使用总则、
安全规则（如 `<<DATA>>` 低信任包装、不泄露凭证）。

现有 system prompt 中的业务性约束（"当前状态查询必须当轮实际调用工具"、
"未成功调用不得声称已发卡"、提交/修改/撤回需先文本确认等）**逐条迁出**，
承载方式：

| 约束类型 | 迁移目标 |
|---------|---------|
| "必须当轮调用工具、不得复用历史结果" | agent 通用 prompt 保留（这其实是通用规则） |
| "不得假称已发卡" | MCP 工具返回值本身承载（"已发送确认卡片，等待用户确认"）+ 通用 prompt 的"只陈述工具实际结果"规则 |
| 提交/修改/撤回先确认 | MCP 工具的 description + 返回值文案 |

迁移时逐条核对，防止约束在重构中丢失（这类约束对应的是已修复的线上
bug，回归成本高）。

## 4. 控制面模块定义

控制面 = 业务层 + agent 的前端，承接现有 agent_core 的业务职责：

| 职责 | 从现有代码迁移自 |
|------|----------------|
| agent_user ↔ session 映射 | agent_core 的 session 归属逻辑（渠道身份映射本身留在 gateway，§4.2） |
| OAuth 绑定/重授权、vault 凭证保管 | agent_core identity/（bind_oauth、vault、映射表） |
| session_id→用户解析 + 授权校验（承载控制面 MCP，§7） | 原 vault 直查路径的对外形态 |
| 内部系统通信（用户令牌调用） | agent_core internal client |
| 审批业务：查询、提交、pending_actions、决策卡 | agent_core handlers/approvals |
| RAG / 文档服务 | mock_internal docs + agent_core 检索工具 |
| 事件消费与渲染决策 | 原 core outbox + gateway 投递的组合 |
| 审计（业务动作层面） | 原 audit_log 中业务相关部分 |

控制面作为"前端"要承担前端应尽的可靠性责任：事件消费幂等（event_id 去重）、
webhook 重试、run 失败/超时的兜底展示。

> **命名说明**：`agent_user` = "agent 产品的用户"（终端用户），**不是**
> "agent 模块内部的实体"——agent 侧无用户概念（§3）。该 ID 只出现在
> gateway 与控制面之间（gateway 持 open_id↔agent_user 映射，控制面
> 持 agent_user↔session 映射与 vault），不出现在 agent 的任何接口、
> 事件或日志中（§4.2 身份边界）。

### 4.1 HITL（决策卡）归控制面

确认卡片由**控制面自己的 pending_actions 业务状态**驱动，不走"解析 agent
事件流"的路线——因为卡片要支持点击回调、单据编辑后重发、状态对账，这些是
业务状态机，不是渲染层能从事件流重建的。

流程与现状同构，只是发卡方换成控制面：

1. agent 调 MCP `propose_approval_decision` → 控制面建 pending action、发卡；
2. MCP 返回"已发出确认，等待用户"→ 模型照常说一句话，**run 正常结束**；
   该 run 的尾部文本被控制面**丢弃**（run 内发过确认卡片即卡片即交付物，
   文本只会复述卡片内容；判定依据 `pending_actions.origin='run:<id>'`，
   见 08 §4.3）；
3. 用户点击 → 走控制面自己的业务路径执行（不经过 agent）；
4. 执行结果作为新一轮事件/消息进 agent（或直接确定性文本回用户，
   不经 LLM——与现有审批通知做法一致）。

**某类写操作是否需要确认，不由业务代码硬编码，而由策略规则决定**
（§12.1）——"给用户发确认卡片，还是直接操作"正是策略引擎的决策点。

### 4.2 入站路由：gateway 保留渠道身份，控制面不碰 open_id

**身份边界完整保留**（与现有架构原则一致）：

- gateway 继续持有**渠道身份映射**（open_id ↔ agent_user_id，即现有
  channel_bindings 表）与**本地未绑定引导**（含限流）——这两件事不经过
  控制面，避免每条消息多一跳；
- gateway **不再持有**的是绑定激活与 OAuth（全部迁控制面）：控制面 OAuth
  回调完成后调 gateway 的 confirm 接口激活/登记渠道绑定（与现有
  confirm_binding 形态相同）；
- 控制面只见归一化后的 `agent_user_id`，**全程不接触 open_id**；出站同样
  按 agent_user_id 寻址，由 gateway 路由到具体渠道。

入站链路：

```
渠道消息 → gateway（验签、协议归一化）
    → 查本地渠道身份表：
        未绑定 → 本地绑定引导（限流，链接指向控制面 /oauth/bind）
        已绑定 → 转发 {agent_user_id, text} 到控制面 webhook
    → 控制面校验用户授权（快速路径，§5.4）：
        失效 → 直发 reauth 提示，不起 run
        正常 → 解析 agent_user → session_id → 直接 POST /sessions/{id}/messages
               （agent 受理即入队，§4.3；控制面不排队）
```

**可用性兜底**：gateway 转发控制面失败（重试耗尽）→ **直接提示用户**
（"服务暂时不可用，请稍后再试"），不静默丢消息。控制面是当前架构的
关键路径依赖（入站、MCP、事件消费都在它身上），gateway 保留这一条
最简的用户可感知兜底，其余状态一律不存。

### 4.3 调度队列：排队归 agent，控制面无状态转发

"session 一次只跑一个 run"，实现这个不变量的队列**归 agent**：
session 与 run 都是 agent 侧概念，排的是 agent 的执行，队列就该由
agent 自己管（修订六，取代修订四"队列归控制面"）。控制面退化为无状态
转发——不持久化队列、不持 dispatch 锁、不维护 busy 台账：

- **队列在 agent 侧**：per-session 待发消息队列，**DB 持久化**
  （多机共享）；出队用认领式获取（`UPDATE ... WHERE active_run IS
  NULL` 形态的事务），任意 agent 机器都可抢占，无需粘性路由——
  DB 认领队列本身就是调度器；
- **深度上限**：单 session 待处理消息 ≤ 3（可配）。超限消息端点返回
  **429 queue_full**，控制面确定性提示用户"系统繁忙，请稍后再试"；
- **出队时无凭证环节**（修订七）：消息在队列里等待不携带任何凭证，
  等待时长与凭证新鲜度彻底解耦；用户凭证由控制面 MCP 在工具调用时
  按 session_id 实时解析（§7）；
- **run.queued 事件**：受理即发 `run.queued`（带队列位置），控制面从
  事件流直接渲染"前面还有 N 条消息在处理"——队列可观测性走事件面，
  控制面不需要查 agent 的队列状态；
- **409 只是兜底**：正常路径是"受理即入队"，409 busy 仅出现在竞态
  场景（幂等键失效导致重复入队等）；控制面收到后退避重试；
- **幂等**：`idempotency_key` 去重控制面重试，防止同一消息重复入队。

附带收益：控制面极薄（纯转发 + 事件消费 + session 解析）；agent
多机扩展不需要额外调度层。

代价：agent 侧必须持久化队列（DB 表）——不持久化则 agent 重启会丢
排队中的消息。

## 5. 前端契约（控制面 ↔ agent）

> **拆分注**（docs/13）：消息投递与事件接收方已改为 gateway-back（:8004）而非控制面；
> `AgentMessageIn` 新增可选字段 `agent_user_id`（back 由自己的 channel_bindings 解析填入，
> docs/13 §5.2）。本节契约形状不变。

### 5.1 消息投递与 session 生命周期：控制面 → agent

消息投递为同步 API，返回"受理"即可（run 是异步的）。端点语义是
**"给 session 递一条消息"**——**run 创建权在 agent**：run_id 由 agent
受理时分配，控制面只把它当不透明关联键用（事件对账、状态查询，
§5.2/§5.5），不参与 run 的创建与调度：

```
POST /sessions/{session_id}/messages
{
  "source": "user",                // user | workflow | system（见下）
  "text": "帮我查一下我有哪些审批",
  "context": { ... },              // 可选：来源事件的上下文（source=workflow 时必带）
  "idempotency_key": "..."         // 控制面重试去重
}
→ 202 { "run_id": "run_xxx" }      // 受理即入队；run_id 由 agent 分配
→ 429 queue_full                   // 队列满（默认上限 3），控制面确定性提示用户
→ 409 busy                         // 竞态兜底，正常路径不出现（§4.3）
```

`session_id` 不透明，控制面生成并负责映射；agent 首见自动创建（§3.1）。

**队列在 agent 侧，消息不携带任何凭证**（修订七）：控制面直接 POST、
agent 受理即入队（202）。消息可以在队列里等很久，与凭证新鲜度零
耦合——用户凭证由控制面 MCP 在工具调用时按 session_id 实时解析
（§7）。控制面不排队、不维护 busy 台账；方向规则保持命令面/事件面
两平面（§8）。

**`source` 的语义**：真人消息（`user`）与系统/工作流事件（`workflow`、
`system`）区别对待——工作流事件（如 approval.created）可以选择进 agent
会话让模型组织成自然语言通知，也可以由控制面不经 agent 直接确定性直发。
两条路都允许，由控制面按事件类型决定；进 agent 的那条路保证工作流信息
不丢失上下文。

**`<<DATA>>` 包装责任在 agent**：控制面只负责送数据；agent 构造 prompt 时
对一切非 `user` 来源内容（workflow context、MCP 工具结果、历史中的
系统事件）统一做低信任包装，与真人输入区分。控制面不包装、agent 不例外。

**session 生命周期接口**：

| 接口 | 语义 |
|------|------|
| `POST /sessions/{session_id}/messages`（session_id 首见） | 隐式创建 session |
| `DELETE /sessions/{session_id}` | 删除全部历史。**用户解绑/注销时必须调用**（§3.1 合规要求）。该 session 有活跃 run 时返回 **409**——控制面先停止/等待 run 结束再删，避免删除与写入竞态 |
| `GET /sessions/{session_id}` | 存在性与元信息（可选，用于对账） |

### 5.2 事件流：agent → 控制面

**v1 用签名 webhook 推送**（即现有 outbox 模式的平移：异步、带重试、
幂等消费）。事件类型参照 AG-UI 的家族划分，agent 吐**全量**事件，
"哪些给用户看"由消费方决定：

| 事件族 | 示例 | 控制面的典型处理 |
|--------|------|---------------|
| run 生命周期 | run.queued / run.started / run.completed / run.failed / **run.authorization_lost** / run.timed_out | 队列位置提示（"前面还有 N 条"）、失败兜底文案、超时处理、触发 reauth（§5.4） |
| 文本 | message.delta / message.completed | 透传（或聚合后发） |
| 工具调用 | tool.call_started / tool.call_completed | 默认忽略或转"正在处理…"状态行 |
| 状态 | status / progress | 按需 |

**事件信封与顺序保证**（webhook 重试会导致乱序到达，必须显式解决）：

```json
{
  "event_id": "evt_xxx",     // 全局唯一：消费方据此幂等去重
  "run_id": "run_xxx",
  "session_id": "sess_xxx",
  "seq": 7,                  // 每 run 单调递增：据此排序、丢弃重复/过期投递
  "type": "message.completed",
  "payload": { ... },
  "ts": "..."
}
```

消费方规则：先按 `event_id` 去重，再按 `seq` 排序；`seq` 回退的事件
说明是重试的旧投递，丢弃。run 终止事件（completed/failed/authorization_lost/
timed_out）是终态，收到后该 run 的事件通道关闭，迟到的非终态事件一律丢弃。
注意 `run.authorization_lost` 可能**没有前置的 run.started**——控制面 MCP
在 `tools/list` 阶段即发现授权失效时，run 未产出业务事件即终止（§5.4）。

**心跳**：run 执行期间 agent 至少每 30 秒发一条 `status` 事件（覆盖
LLM 长思考、长工具调用等无业务事件的时段）。控制面的对账巡检以"**心跳
缺失**"为信号（§5.5），而不是"没有任何事件 N 秒"——后者会被正常的
长工具调用误触发。

> 调研结论（§9）：主流产品一致采用"agent 发全量类型化事件、渲染策略归
> 调用方"的模型，因此契约按全量事件设计，即使 IM 渠道 v1 只消费文本。

**升级路径**：Web 渠道需要打字机效果时，同一事件流改由 agent 的 SSE 端点
提供（`Last-Event-ID` 断点续传）。**不用 WebSocket**：agent→调用方是单向流，
SSE 更简单且 HTTP 原生；只有"run 中途还要从调用方往里塞消息"（打断、中途
补输入）才值得上 WS，当前无此需求。

**事件持久化是前置要求**：SSE 的 `Last-Event-ID` 回放与 §5.5 的事件回放
对账端点都依赖 agent 按 run 留存事件（含终态事件，留存期 ≥ run 超时 +
对账窗口）。v1 webhook 模式虽不强制消费回放，但**事件落库从 v1 就要做**，
否则升级 SSE 或事后审计都要补历史。

### 5.3 签名与密钥

- webhook 签名：`HMAC(timestamp + "." + body)`，带时间戳与 nonce 防重放
  （GitHub/Slack 标准做法；只签 body 不够）；
- **每对服务、每个方向独立密钥**：控制面调 agent API 用 bearer token
  （控制面持有），agent 回调控制面 webhook 用 HMAC secret（agent 持有），
  agent 连控制面 MCP 用一把 agent 服务凭证（agent 持有，§7）——
  服务间信任，与用户凭证无关；
- 严禁一把全局 key 跨服务对共用——一处泄露全线失守。

### 5.4 授权失效处理

授权校验收敛为两个时点，**快速路径为主、run 内实时解析为兜底**
（修订七：出队 fetch 闸随 token 机制一并退役）：

**快速路径（收到消息即校验）**：控制面收到用户消息后、POST 消息之前，
先校验该 agent_user 的授权状态（vault/binding）。已失效 → 直接经
gateway 发 reauth 提示，**不启动 run**——省 LLM 成本、避免空跑、
用户响应更快。这是绝大多数"授权失效"场景的处理路径。

**run 内实时解析路径（兜底）**：控制面 MCP 对每次工具调用都实时解析
session_id 并校验授权（§7），授权失效**一触即查**——无论失效发生在
排队等待期间（用户在另一渠道解绑）还是 run 执行中。走确定性路径，
**不经模型**——若不显式约定，会出现"模型自己组织一句'需要重新授权'
+ 控制面又发一张 reauth 卡片"的双消息冲突：

```
1. 控制面 MCP 解析 session_id → 用户并校验授权，发现失效
   （vault 空/刷新失败/内部系统 401）
2. MCP 返回结构化错误：{"error": "authorization_lost", "detail": "..."}
   ——这是协议级错误码，不是普通工具失败
3. agent 收到该错误码 → 立即终止 run：
   - 不把错误喂回模型（避免模型生成与控制面重复/矛盾的文案）
   - 发出终态事件 run.authorization_lost（tools/list 阶段即发现时
     可能无前置 run.started，§5.2）
4. 控制面收到该事件 → 经 gateway 向用户发 reauth 提示（复用现有限流
   防轰炸，避免多 session 并发失效时重复推送）
5. 用户完成 reauth 后，后续消息正常路由；触发本 run 的消息不自动
   重放，用户如需再执行须重发（v1 从简）
```

对照：MCP 的**普通失败**（超时、业务错误、参数错）仍按常规工具错误
喂回模型，由模型决定解释或重试——只有 `authorization_lost` 这一个错误码
走确定性通道。

### 5.5 对账、超时与故障降级

webhook 推送可能丢（控制面长时间宕机、重试耗尽），对账以**事件回放**为主
机制——只有状态、没有结果的查询对"恢复用户可见的回复"没有用：

| 机制 | 约定 |
|------|------|
| **事件回放（主）** | `GET /runs/{run_id}/events?after_seq=N` 返回 seq > N 的事件（含终态）。控制面恢复/巡检时用它拉齐**整体丢失**（webhook 全丢）与**部分丢失**（丢中间几条）两种场景。依赖 §5.2 的"事件按 run 落库" |
| 状态查询（辅） | `GET /runs/{run_id}` → `{state: queued|running|completed|failed|authorization_lost|timed_out, ...}`。A2A 的 Get Task 即此模式，用于判断"继续拉事件还是放弃该 run" |
| 控制面侧巡检 | 以**心跳缺失**为信号（§5.2：run 期间至少每 30 秒一条 `status` 事件），不用"无事件 N 秒"——后者会被正常的长工具调用误触发。心跳中断 → 查状态 + 回放拉齐；仍无果 → 按 failed 兜底展示 |
| run 级超时 | agent 侧强制（建议默认 5 分钟，可配）；超时发 `run.timed_out` 终态事件 |
| MCP 调用超时 | 每 server 独立配置（§6.1）+ 重试上限；防止控制面宕机时 run 卡死 |
| 队列与 busy | run 队列在 agent 侧（§4.3）：出队认领式获取，run 终态即释放队列槽位；卡死的 run 会塞满该 session 队列、后续消息被 429 拒绝——run 超时机制必须生效。控制面不再维护 busy 台账，终态事件丢失不再阻塞后续消息（agent 队列自行推进），只影响该 run 的兜底展示 |

连带风险明确记录：**控制面宕机 = 全体 agent 的 MCP 调用不可用**。run 会因
MCP 超时快速失败（而不是挂起），用户消息得到失败反馈而非无限等待；控制面
恢复后消息可重发（幂等键保证不重复执行）。入站侧的兜底见 §4.2：
gateway 转发控制面失败直接提示用户。agent 侧不为此做特殊容错——
控制面是依赖项，失败语义按上表收敛即可。

## 6. MCP 配置机制

agent 的 MCP 层 = **静态注册表（部署配置）+ session 引用（服务凭证 +
X-Session-Id）+ 每连接 tools/list 过滤**，三层正交。新增业务 MCP 只改
配置，不改 agent 代码。

### 6.1 注册表

```yaml
mcp_servers:
  - name: wiki              # ① 无鉴权：只读内部服务，靠网络边界
    url: http://wiki-mcp.internal/mcp
    auth: none

  - name: hr-system         # ② 固定鉴权：服务级集成，不代表用户
    url: http://hr-mcp.internal/mcp
    auth:
      type: static
      token_env: HR_MCP_TOKEN     # 引用环境变量/密钥源，绝不写明文

  - name: midplatform       # ③ session 解析：代用户行动
    url: http://mid.internal/mcp
    auth:
      type: session           # 连接带服务凭证 + X-Session-Id，server 端解析用户（§7）
```

三种鉴权类型的判定标准：

| 类型 | 语义 | 例子 |
|------|------|------|
| `none` | 工具不代表任何用户，只读/低敏感 | 内部 wiki 搜索、公共日历 |
| `static` | 服务级凭证，代表"这个 agent 服务"而非用户 | 共享知识库、HR 服务账号 |
| `session` | **代用户行动**，按 session_id 实时解析用户 | 审批、提单、含权限过滤的 RAG |

规则一句话：**只要工具会"以用户身份"读写数据，就必须 session 型**。

字段职责：

- `name`：agent 侧标识，注册表内唯一，工具前缀来源（见 §6.3）；
- **`session` 型的连接凭证是固定契约**：agent 在连接上携带
  `X-Session-Id`（当次 run 的 session_id）+ agent 服务凭证（§5.3/§7）。
  agent 对 session_id 的全部职责只有两条：**带上、放进连接
  header**——agent 不解析 session_id 对应的用户、不校验授权，
  那是 server 侧（控制面）的事（§7）。

配置还应覆盖：工具 allowlist/denylist、每 server 超时/重试、`enabled`
开关（灰度）。

### 6.2 session 引用走连接层，绝不进 tool 参数

LLM 可见的 `inputSchema` 只有业务字段（`approval_id`、`comment`…）；
用户身份隐含在连接的 `X-Session-Id` + 服务凭证里。MCP server 从
header 取 session_id → 验服务凭证 → 解析用户并实时校验授权 → 用
vault 真凭证执行（§7）。模型无法注入、无法篡改、也看不到凭证。

连接生命周期 = run 生命周期：出队后建 MCP 会话（带服务凭证 +
X-Session-Id）→ `tools/list`（server 按解析出的用户权限动态过滤工具——
"未绑定用户不给审批工具"在 server 侧落地）→ 工具循环 → run 结束关
连接。`tools/list` 可按解析出的用户缓存（同一用户连续 run 不必每 run
重拉）。

**工具结果的防注入包装**：MCP 工具返回值会进入 session 历史、在后续 run
中再次喂给 LLM——包装责任与 §5.1 一致，**在 agent 构造 prompt 的统一
收口处**：一切非 `user` 来源内容（含 MCP 工具结果）都按 `<<DATA>>`
低信任包装。MCP server 返回原始业务数据即可（控制面内部可信，无需自包装），
单一收口比多点包装更难漏。

### 6.3 工具命名

线上工具名（发给 LLM）用**双下划线**：MCP 工具 `mcp__<server>__<tool>`
（全局 `mcp__` 前缀 + server 名 + 工具名，如 `mcp__hub__approve`），
builtin 工具保持裸名。

- OpenAI 系 function calling 限制工具名 `^[a-zA-Z0-9_-]{1,64}$`，
  `server/tool`、`server.tool` 都会被严格的服务端拒绝；
- 双下划线是 Claude Code 的实际约定（`mcp__server__tool`），且 tool 名
  本身是 snake_case 单下划线，双下划线人眼可分；
- dispatch 是**注册表字典查找**，不需要解析字符串切分，无歧义风险；
- 约束：server 名 ≤ 12 字符（64 字符总预算，含 `mcp__` 全局前缀）、
  server 名禁止包含双下划线；
- 注册表/审计日志另存结构化字段：
  `{server, tool, wire_name}`。

### 6.4 与现有 ToolContext 的对应

| 现在（进程内） | MCP 化后 |
|----------------|----------|
| `ToolContext(agent_user_id, run_id, internal)` 由 harness 注入 | session_id + 服务凭证由 harness 放进连接 header |
| `tool.handler(ctx, args)` | `tools/call(name, arguments)` → server 端从连接取上下文 |
| 模型只见 `Args` schema | 不变，模型只见 `inputSchema` |

现有 ToolContext 机制不用推翻，只是从"函数参数注入"变成"连接鉴权注入"，
凭证物理上不可能出现在模型可见的任何字段里。

### 6.5 第三方 MCP 的用户解析（v1 不适用）

修订七退役 run token 后，agent 的 MCP 调用只携带 session_id + 服务
凭证，而 **session_id 只有控制面能解析回用户**（映射表在控制面手里，
§4）。第三方 MCP server 无法自行解析——因此 `session` 鉴权型在 v1
**不适用于第三方 MCP**，第三方只能用 `none`/`static`。

将来若需要第三方"代用户行动"的工具，演进选项：

| 方案 | 做法 | 取舍 |
|------|------|------|
| **(a) resolve 端点（默认）** | 控制面提供 `POST /session/resolve`：服务凭证 + session_id → `{agent_user_ref, 授权状态}`。第三方 server 每 run 调一次、run 内缓存 | 多一次内网调用；控制面是唯一解析方，语义最干净 |
| (b) 恢复签名委托票据 | 为第三方场景重新引入短 TTL 签名断言 | 把签发/TTL/吊销窗口整套机制带回来（§7 修订历史），确有需求才值得 |

新增"代用户行动"的第三方 MCP 前，先落地 (a)。

### 6.6 Job 面与子代理（12 回写）

在 MCP 工具面之外，agent 与 control plane 之间增加**Job 面**
（12 §7-§9 定稿，实现细节以 12 为准）：

- control plane 增 **job router**（`GET /jobs/kinds`、`POST
  /jobs/submit`、`GET /jobs/status`）：kind 注册表 + 用户解析/授权
  门禁复用（§6.1-§6.4 同规则）。agent 侧 job 面**与 MCP 工具面同构**：
  由 `config/jobs_servers.json` 注册表文件驱动（多 job 服务器、启动加载
  + 定时刷新，12 §7.1），每 server `{name, url, token}`，token 与 panel
  的 `K_AGENT_JOBS` 一致；
- agent run 启动时向注册表里**所有 job 服务器并行**发现 kinds，动态组装
  `create_job` tool：external kind 以 `job__<server>__<kind>` 命名空间进
  enum（与 `mcp__<server>__<tool>` 同构，§6.3），builtin `subagent` 保持
  裸名（异步子代理，进程内 detached run 执行）；另有内建 `delegate`
  （同步子代理）；
- job 完成经**再入通道**回到 agent：control plane 侧的完成信号
  （轮询终态）由 agent 的 JobManager 转化为一条新的会话 run，
  复用 origin run 的 context 投递——控制面对 job 无回调、无推送。

## 7. 身份与凭证：session_id 实时解析（修订七）

修订七**整体退役 run 级委托 token 机制**（修订三惰性签发 → 修订四随
dispatch 签发 → 修订六出队 fetch 的演进至此终结），替换为等价但更简单
的机制：**agent 调 MCP 只携带 session_id，控制面实时解析用户**。

### 7.1 机制

```
agent → 控制面 MCP 连接携带：
  {agent 服务凭证, X-Session-Id, X-Run-Id}

控制面 MCP 处理（每连接、每工具调用）：
  验 agent 服务凭证（§5.3）
  → session_id → agent_user（查自己的映射表，§4）
  → 实时校验授权（vault/binding 表）
  → 用 vault 真凭证执行 → 调内部系统
```

为什么这个机制成立：

- **session_id 是 agent 自己的 key**：agent 没有用户概念，但有
  session_id——不需要发明任何新的"身份传递"概念；
- **解析不需要跨系统协作**：agent_user↔session 映射与 vault 都在控制面
  手里（§4），解析就是一次进程内 DB 查询；
- **队列零凭证**：消息在队列里等多久都与凭证新鲜度彻底解耦——修订四～六
  围绕"签发时机 vs 排队时长 vs TTL"的问题类从根上消失；
- **无 TTL、无存储、无多机问题**：不存在任何签发物，"token 存哪里、
  多机怎么同步、何时过期"这些问题不存在（旧 §7.2 整体作废）。

纯聊天 run（未配置 session 型 MCP）不发起任何 MCP 调用，天然零凭证
开销。

### 7.2 安全前提

**session_id 是标识符，不是凭证**——它本身不证明任何事。因此：

- **agent 服务凭证是硬前提**：没有服务凭证校验，泄露的 session_id 就是
  裸冒充。服务凭证与 session_id 必须成对出现，缺一不可；
- session_id 由控制面生成（§3.1）、不透明随机、不可猜测；
- agent 服务凭证是服务间信任（§5.3），与用户凭证无关；控制面对两层
  分别校验：服务凭证验"是不是我们家的 agent"，session 解析验"这个
  run 服务的是哪个用户"。

### 7.3 解析成本与缓存

- 每次工具调用一次映射表查询（DB 主键查，微秒级），可接受；
- 控制面 MCP 可在单个 run 内缓存 session→user（以 X-Run-Id 为缓存键、
  run 结束即弃）；**授权校验不缓存**——实时查 vault/binding 表，
  敏感操作本来就要实时校验；
- 授权吊销**立即生效**：每次调用都解析并校验，不存在任何 TTL 窗口
  （强于旧 token 机制的"短 TTL + 实时查兜底"）。

### 7.4 边界、对比与修订沿革

- agent 的全部职责只有两条：**连接上带 session_id + 服务凭证、透传
  X-Run-Id**（§12.2）。不解析、不校验、不存储；
- run 之外的动作（点卡片、审批编辑重发）走控制面业务路径 + 控制面自己的
  vault，与本机制无关；
- 与旧 run token 对比：token 带来签发时机、TTL、多机存储、吊销窗口、
  凭证面整套机制，只为承载"委托证明"；session_id + 服务凭证在
  "内网 + agent 是唯一 MCP 客户端 + 控制面是唯一解析方"的信任模型下
  达到等价安全，机制面小得多。将来第三方 MCP 需要"代用户行动"时
  （§6.5）再评估 resolve 端点或签名委托票据；
- 修订沿革：修订三惰性签发 → 修订四随 dispatch 签发 → 修订六出队
  fetch → **修订七 token 退役、session_id 实时解析**。

## 8. 通信方式选型结论

| 方向 | 内容 | 方式 |
|------|------|------|
| 控制面 → agent | 发消息/起 run、session 管理 | 同步 API（幂等键） |
| agent → 控制面 | 事件流 | 签名 webhook 推送（异步、重试、幂等消费） |
| agent → 控制面 MCP | 工具调用（带 session_id） | MCP 协议（§6/§7，工具面） |
| （升级）agent → Web 前端 | 实时事件 | SSE，不用 WebSocket |

原则：**命令用同步 API，事件用 webhook 推送，流式才上 SSE**。方向规则
改述为两平面：**命令面**（控制面→agent API）、**事件面**（agent→控制面
webhook）。MCP 工具调用是独立的**工具面**（§2），与前端契约在结构上
正交——修订七退役了凭证面：agent 对控制面业务 API 不再有任何同步调用，
用户解析发生在工具面内部（§7）。控制面收到 409 busy 后的退避重试属命令
重试（§4.3），正常路径不出现 409。

## 9. 调研结论：主流 agent 的消息可见性与通信方式

**消息可见性**（ChatGPT / Claude / Cursor / Copilot 收敛出的模式）：

- 最终回答：必显；
- 工具调用：显示为"工作状态"——紧凑状态行（"正在搜索网页…"），默认折叠，
  可展开看参数与结果；不直接甩原始 tool result；
- 危险操作：执行前显式 approve / edit / reject（Cursor 命令审批模式）；
- 推理：最多给摘要，不给原始 CoT。

**通信方式**：清一色"agent 发全量类型化事件，渲染策略归调用方"：

- **AG-UI 协议**：双向类型化事件流，8 类事件（run 生命周期、文本、工具
  调用、状态、推理、子 agent、自定义），"同一 agent 可驱动 web、移动端、
  终端或 Slack"；
- **OpenAI Responses API**：`response.output_text.delta`、function call
  参数增量、`response.completed` 等流式事件；
- **A2A 协议**：任务状态/工件更新，SSE 流式 + push notification（webhook）
  + 轮询三种消费方式——与本设计"webhook 为主、SSE 可选"一致。

因此本设计：agent 吐全量事件（含 tool_use/tool_result）；控制面扮演
"IM 渲染器"（文本透传、tool 事件忽略或转状态行、确认动作渲染成卡片），
未来 Web 前端是"网页渲染器"，**契约相同、渲染策略不同**。

## 10. 迁移路径（渐进，不必一次到位）

| 阶段 | 内容 | 退出标准 |
|------|------|---------|
| P1 | 抽控制面骨架：identity/vault/oauth + internal client + pending_actions 从 agent_core 迁出；控制面开始消费 agent 事件 | agent_core 不再持用户凭证 |
| P2 | 业务工具 MCP 化：审批/RAG 改为控制面 MCP server（session_id 解析，§7）；agent 侧 MCP host + 配置注册表落地；**agent run 队列落地**（§4.3） | agent_core 内置工具只剩通用能力 |
| P3 | 前端契约固化：事件类型按 §5.2 定稿；控制面成为唯一事件消费方；gateway 退化为纯渠道网关 | 渠道消息全链路经控制面 |
| P4 | 体验升级：Web 渠道接 SSE 事件流（打字机效果）；多 MCP server 按需启用 | — |
| P5 | 治理与运维落地（§12）：策略规则上线、OTel 全链路 trace、黄金集评测进 CI、成本台账与配额 | 治理能力生产可用 |

每阶段保持现有测试可跑、服务可独立启动；P1/P2 期间允许新旧路径并存
（灰度开关）。v1 实现切片、模块拓扑与任务分解见
[06-implementation-plan.md](06-implementation-plan.md)。

## 11. 开放问题

修订二定稿了异常路径与生命周期契约（§3.1/§3.2/§4.2/§5.1/§5.2/§5.4/§5.5/
§6.2/§6.5），修订三修正了身份边界、事件回放对账与心跳（§2/§4.2/§5.2/
§5.4/§5.5），修订四把调度队列前移控制面（§2/§3/§4.3/§5.1/§5.5），修订五
补齐治理与运维四件套（§12），修订六队列回归 agent 侧（§2/§3/§4.3/§5），
修订七退役 run token、改 session_id 实时解析（§2/§3/§5/§6/§7/§8）。
以下为剩余待办：

- **事件持久化实现**（§5.2/§5.5 的前置）：按 run 落库的存储选型、
  留存期（建议：run 终态后保留 ≥ 对账窗口 + 审计需求期）、清理策略。
- **agent run 队列的持久化选型**（§4.3 的前置）：DB 表 vs Redis；
  认领式出队的事务与多机并发行为（含 agent 崩溃后队列槽位释放——
  活跃 run 的租约/心跳超时清理）。
- **待实现验证**：`tools/list` 按解析出的用户动态返回 + 每 run 拉取
  （§6.2 已按此设计）；需实测 MCP 会话建立 + 拉清单对 run 首延迟的
  影响，决定缓存粒度（按用户缓存的失效时机）。
- session 压缩策略与跨渠道会话归一规则（归控制面，待细化）。
- 审计落地细节：归属与 trace 传播已定（§12.2：业务动作审计在控制面、
  对话审计在 agent、run_id 全链路贯穿），存储 schema 与跨系统对账
  格式待细化。
- 契约版本化：事件信封与 MCP 配置的 schema 演进规则（加字段易、改语义难，
  需要版本号或能力协商机制）。
- ~~多 agent 实例水平扩展时 run 的调度~~：修订六已解决——DB 认领
  队列本身就是调度器，任意机器可受理（入队）与出队（认领），无需
  粘性路由或选机层。
- ~~队列深度的用户提示~~：agent 发 `run.queued`（带队列位置），控制面
  从事件流直接渲染"前面还有 N 条消息在处理"（§4.3/§5.2）。

## 12. 治理与运维：策略、可观测、评测、成本

对标企业级 agent 平台（AgentCore 的 Policy/Observability/Evaluations
模块、行业"治理是落地主要障碍"的共识）补齐四块能力。总原则：
**agent 保持纯粹——一切带用户/业务维度的治理归控制面；agent 只做
与用户无关的运行时护栏**。

### 12.1 治理 / 策略层

不新增组件，两级执行点：

| 层级 | 执行点 | 管什么 |
|------|--------|--------|
| 运行时护栏（通用） | agent | 工具循环上限、单工具/run 超时、`<<DATA>>` 包装、不泄露凭证——与用户无关，agent 内置 |
| 业务策略（用户维度） | 控制面 MCP server 侧 | 工具白名单、写操作确认要求、限频、审计 |

- **粗策略 = tools/list 过滤**（§6.2 已有）：session 解析定位用户，
  决定工具可见性——"未绑定用户不给审批工具"在 server 侧落地；
- **细策略 = 执行时校验**：MCP server 每次工具调用按
  解析出的用户 → 策略规则校验（声明式：`{tool, require_confirm,
  rate_limit, roles}`），不满足返回结构化错误（模型可据此解释）；
- **策略接管 HITL 决策点**（§4.1）：某类写操作走 pending_action 确认
  还是直接执行，由规则决定，不硬编码在业务代码；
- 规则 v1 用 YAML 声明式配置（控制面加载、热更新），暂不引入 Cedar 类
  形式化策略语言，预留演进位。

### 12.2 可观测性

**run_id 是全链路关联 ID**（解决原 §11 trace 传播开放问题）：

- **传播**：agent 受理消息时分配 run_id（随 `POST /sessions/{session_id}/messages`
  的 202 返回）；
  agent → MCP 连接携带 `X-Session-Id`、`X-Run-Id` + W3C `traceparent`
  （§7）。agent 不解析其语义，只透传；MCP server / 内部系统调用继续
  向下传；
- **日志**：各组件结构化日志带 run_id/session_id；**agent 侧日志不出现
  agent_user**（agent 无用户概念），用户维度视图由控制面台账
  run ↔ session ↔ user join 得出；
- **trace**：OTel 兼容 span——agent 出 run/llm/tool 三类 span；控制面出
  收消息/受理转发/事件消费/session 解析/工具执行 span；
- **指标**：run 时长、首事件延迟、工具调用成功率、MCP 分 server 延迟、
  队列深度、每 run token 用量（§12.4）。

### 12.3 评测

目标：prompt/模型/工具变更的回归防护。§3.2 的业务约束对应已修复的
线上 bug——这类约束必须有评测兜底，不靠人肉记忆。两级：

1. **契约测试（确定性）**：事件信封 schema、429 queue_full 与 409 兜底
   语义、签名校验、幂等去重、队列出队与认领——现有单元/集成测试扩展，
   CI 必过；
2. **行为评测（黄金集）**：对话剧本 + 断言条件（"本轮必须调用
   midplatform__query_approvals"、"未拿到工具结果不得声称已发卡"、
   "写操作必须走确认"……）。离线 harness 对 agent + 控制面 MCP mock
   模式（mock_internal）回放，断言为主、LLM-judge 为辅；prompt/模型/
   工具清单变更时触发，设阈值门禁。

用例入库：YAML 随仓库管理；线上抽样 + 用户反馈（赞/踩）定期提炼进
黄金集。v1 只做离线黄金集，不做在线评测。

### 12.4 成本管控

分工：**agent 报用量，控制面管预算**——预算是用户维度概念，agent 无用户：

- agent 在终态事件（run.completed/failed）附 `usage`（输入/输出
  tokens、模型、工具调用次数）——符合"全量类型化事件"哲学；
- 控制面台账按 agent_user/session/日聚合（DB）；MCP 工具调用经 session
  解析归因到用户（§7），一并计入；
- **配额**：按用户设日 token/成本上限；超限走快速路径（§5.4 同款）
  确定性拒绝并提示，不起 run；
- 可选演进：**配额细化**——当前为全局单一 `daily_token_quota`；后续可
  按用户/组差异化限额（优先级：用户级配额 > 全局默认）、按周/月等
  周期扩展、按成本限额（token × 单价）；模型路由（简单会话走便宜
  模型）——v1 不做，单模型 + 配额 + 台账即可。

v1 落地：agent 在全部终态事件（run.succeeded/failed/cancelled/
authorization_lost）payload 附 `usage`（model、input/output_tokens、
llm_calls、tool_calls）；控制面 `usage_records` 台账按 event_id 记账
（回放幂等），`daily_token_quota`（0=不限）在当日累计 ≥ 配额时走快速
路径确定性拒绝（notices 限流提示），不起 run。成本价格换算与模型路由
未实现。