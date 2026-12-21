# 05 · 目标架构：中台化演进

> 本文记录一次架构讨论的结论：把现有"Agent 核心"拆分演进为
> **中台（业务层 + agent 的前端）** 与 **纯服务端 Agent**，并给出
> 两者之间、以及 Agent 与 MCP 工具面之间的契约设计。
> 整理日期：2026-12-21。现状实现见 `architecture.md` 与 `00`～`04` 文档；
> 本文是演进方向，落地节奏见 §10。

---

## 1. 动机

现有三模块（connection / agent_core / mock_internal）中，agent_core 同时承担了
两类职责：

1. **AI 编排**：LLM 循环、session、工具调用、回复生成；
2. **业务集成**：OAuth 绑定与凭证保管（vault）、内部用户映射、审批业务
   （pending_actions、决策卡）、与内部系统通信。

两类职责的变更频率、安全边界、复用方式都不同：业务集成会随接入系统增多而
膨胀，且涉及全部用户凭证；AI 编排则应保持稳定、可被任意调用方复用。
因此演进目标：**agent 退化为纯粹的 AI Agent，业务逻辑整体抽到中台**。

## 2. 目标架构总览

```
飞书 / 企微 / Web / CLI …（渠道）
        │
connection（渠道网关：纯协议适配、渠道身份、投递）
        │  webhook / 操作 API
中台（业务层 + agent 的"前端"）
        │  ① POST 消息 {session_id, text, tokens}   ──►  agent
        │  ② 消费 agent 事件流，决定发/忽略/渲染成卡片
        │  ③ 自身业务：OAuth/vault、用户映射、internal 通信、
        │     pending_actions（HITL 决策卡）
        │
agent（纯服务端 Agent，Codex 服务端模式）
        │  自管 session（完整历史）、run 循环、
        │  内置工具 + MCP 工具、对外吐类型化事件流
        │
MCP server 们（独立工具面，可由任意服务提供）
        ├─ 中台 MCP：审批、RAG（代用户行动，per_run 鉴权）
        ├─ 其他业务服务 MCP（static 或无鉴权）
        └─ …
```

关键关系：

- **中台对 agent 而言只是一个"前端"**：它 POST 消息、消费事件、按自己的
  渲染策略决定用户看到什么。未来的 Web 前端实现**同一套前端契约**，
  agent 不需要任何改动。
- **业务 MCP 是独立的一块**，与"中台给 agent 的前端契约"在结构上没有
  必然关系——MCP 可以由任意服务提供，agent 只是 MCP host。
- agent **没有用户概念**：只认 `session_id`，不认 open_id、不认
  agent_user、不认 uid。

## 3. Agent 模块定义

agent 是一个完整的、自包含的服务端 agent，职责恰好五样：

| 职责 | 说明 |
|------|------|
| session 存储 | **完整对话历史**：user / assistant / tool_use / tool_result 成对落库，跨 run 恢复无丢失 |
| run 循环 | 收消息 → 组 prompt → LLM → 工具循环 → 产出事件流 |
| 内置工具 | 仅限通用能力（时间、计算器等），**不含任何业务知识** |
| MCP host | 按配置连接 MCP server，合并工具清单（见 §6） |
| 事件流输出 | 对一切调用方吐同一套类型化事件（见 §5.2） |

明确**不做**的事：不认识用户、不做授权判断、不存用户凭证、不发渠道消息、
不碰业务状态。

### 3.1 session 归属

- session 的内容（历史、压缩、恢复）完全归 agent；
- `channel_user ↔ session_id` 的映射、会话归一（跨渠道是否同一 session）
  归中台；
- 中台 POST 消息时只给 `session_id`，agent 据此装载历史。

这也顺带解决了早期讨论的问题：session 必须保存与 LLM 交互的完整历史
（含 tool_use/result 配对），否则跨 run 就是丢上下文。在"agent 自管
session"的形态下这天然成立。

## 4. 中台模块定义

中台 = 业务层 + agent 的前端，承接现有 agent_core 的业务职责：

| 职责 | 从现有代码迁移自 |
|------|----------------|
| 渠道身份 → session 映射 | connection 的绑定检查 + agent_core 的 channel_bindings |
| OAuth 绑定/重授权、vault 凭证保管 | agent_core identity/（bind_oauth、vault、映射表） |
| 内部系统通信（用户令牌调用） | agent_core internal client |
| 审批业务：查询、提交、pending_actions、决策卡 | agent_core handlers/approvals |
| RAG / 文档服务 | mock_internal docs + agent_core 检索工具 |
| 事件消费与渲染决策 | 原 core outbox + connection 投递的组合 |
| 审计（业务动作层面） | 原 audit_log 中业务相关部分 |

中台作为"前端"要承担前端应尽的可靠性责任：事件消费幂等（event_id 去重）、
webhook 重试、run 失败/超时的兜底展示。

### 4.1 HITL（决策卡）归中台

确认卡片由**中台自己的 pending_actions 业务状态**驱动，不走"解析 agent
事件流"的路线——因为卡片要支持点击回调、单据编辑后重发、状态对账，这些是
业务状态机，不是渲染层能从事件流重建的。

流程与现状同构，只是发卡方换成中台：

1. agent 调 MCP `propose_approval_decision` → 中台建 pending action、发卡；
2. MCP 返回"已发出确认，等待用户"→ 模型照常说一句话，**run 正常结束**；
3. 用户点击 → 走中台自己的业务路径执行（不经过 agent）；
4. 执行结果作为新一轮事件/消息进 agent（或直接确定性文本回用户，
   不经 LLM——与现有审批通知做法一致）。

## 5. 前端契约（中台 ↔ agent）

### 5.1 消息投递：中台 → agent

同步 API，返回"受理"即可（run 是异步的）：

```
POST /runs
{
  "session_id": "sess_xxx",        // 不透明，中台负责映射
  "text": "帮我查一下我有哪些审批",
  "tokens": {                      // run token 包（见 §7）
    "midplatform": "<opaque>"
  },
  "idempotency_key": "..."
}
→ 202 { "run_id": "run_xxx" }
```

### 5.2 事件流：agent → 中台

**v1 用签名 webhook 推送**（即现有 outbox 模式的平移：异步、带重试、
幂等消费）。事件类型参照 AG-UI 的家族划分，agent 吐**全量**事件，
"哪些给用户看"由消费方决定：

| 事件族 | 示例 | 中台的典型处理 |
|--------|------|---------------|
| run 生命周期 | run.started / run.completed / run.failed | 失败兜底文案、超时处理 |
| 文本 | message.delta / message.completed | 透传（或聚合后发） |
| 工具调用 | tool.call_started / tool.call_completed | 默认忽略或转"正在处理…"状态行 |
| 状态 | status / progress | 按需 |

> 调研结论（§9）：主流产品一致采用"agent 发全量类型化事件、渲染策略归
> 调用方"的模型，因此契约按全量事件设计，即使 IM 渠道 v1 只消费文本。

**升级路径**：Web 渠道需要打字机效果时，同一事件流改由 agent 的 SSE 端点
提供（`Last-Event-ID` 断点续传）。**不用 WebSocket**：agent→调用方是单向流，
SSE 更简单且 HTTP 原生；只有"run 中途还要从调用方往里塞消息"（打断、中途
补输入）才值得上 WS，当前无此需求。

### 5.3 签名与密钥

- webhook 签名：`HMAC(timestamp + "." + body)`，带时间戳与 nonce 防重放
  （GitHub/Slack 标准做法；只签 body 不够）；
- **每对服务、每个方向独立密钥**：中台调 agent API 用 bearer token
  （中台持有），agent 回调中台 webhook 用 HMAC secret（agent 持有）；
- 严禁一把全局 key 跨服务对共用——一处泄露全线失守。

## 6. MCP 配置机制

agent 的 MCP 层 = **静态注册表（部署配置）+ 动态凭证（run token 包）+
每连接 tools/list 过滤**，三层正交。新增业务 MCP 只改配置，不改 agent 代码。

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

  - name: midplatform       # ③ 动态鉴权：代用户行动
    url: http://mid.internal/mcp
    auth:
      type: per_run
      token_key: midplatform      # run token 包里的键
```

三种鉴权类型的判定标准：

| 类型 | 语义 | 例子 |
|------|------|------|
| `none` | 工具不代表任何用户，只读/低敏感 | 内部 wiki 搜索、公共日历 |
| `static` | 服务级凭证，代表"这个 agent 服务"而非用户 | 共享知识库、HR 服务账号 |
| `per_run` | **代用户行动**，必须用户级委托 | 审批、提单、含权限过滤的 RAG |

规则一句话：**只要工具会"以用户身份"读写数据，就必须 per_run**。

字段职责：

- `name`：agent 侧标识，注册表内唯一，工具前缀来源（见 §6.3）；
- `token_key`：从 run token 包取凭证的键，与 `name` **解耦**
  （允许包键 `mp`、server 名 `midplatform` 这类不一致）；
- **`audience` 不进 agent 配置**：它是签发方（中台）与 MCP server
  （校验方）之间的约定。agent 对 token 全部职责只有两条：
  **按 token_key 取、放进 `Authorization` header**。agent 把 token 当
  完全的不透明字符串——不解码、不校验，token 内部形态（JWT/不透明引用）
  随便签发方与消费方约定，agent 代码零感知。

配置还应覆盖：工具 allowlist/denylist、每 server 超时/重试、`enabled`
开关（灰度）。

### 6.2 token 走连接层，绝不进 tool 参数

LLM 可见的 `inputSchema` 只有业务字段（`approval_id`、`comment`…）；
用户身份隐含在连接的 `Authorization: Bearer <token>` 里。MCP server 从
header 取 token → 验签/解析 → 用 vault 真凭证执行。模型无法注入、
无法篡改、也看不到凭证。

连接生命周期 = run 生命周期：run 开始取 token 包 → 建 MCP 会话 →
`tools/list`（**带 token**，server 按用户权限动态过滤工具——"未绑定用户
不给审批工具"在 server 侧落地）→ 工具循环 → run 结束关连接。

### 6.3 工具命名

线上工具名（发给 LLM）用**双下划线**：`midplatform__approve`。

- OpenAI 系 function calling 限制工具名 `^[a-zA-Z0-9_-]{1,64}$`，
  `server/tool`、`server.tool` 都会被严格的服务端拒绝；
- 双下划线是 Claude Code 的实际约定（`mcp__server__tool`），且 tool 名
  本身是 snake_case 单下划线，双下划线人眼可分；
- dispatch 是**注册表字典查找**，不需要解析字符串切分，无歧义风险；
- 约束：server 名 ≤ 12 字符（64 字符总预算）、server 名禁止包含双下划线；
- 注册表/审计日志另存结构化字段：
  `{server, tool, wire_name}`。

### 6.4 与现有 ToolContext 的对应

| 现在（进程内） | MCP 化后 |
|----------------|----------|
| `ToolContext(agent_user_id, run_id, internal)` 由 harness 注入 | run token 由 harness 放进连接 header |
| `tool.handler(ctx, args)` | `tools/call(name, arguments)` → server 端从连接取上下文 |
| 模型只见 `Args` schema | 不变，模型只见 `inputSchema` |

现有 ToolContext 机制不用推翻，只是从"函数参数注入"变成"连接鉴权注入"，
凭证物理上不可能出现在模型可见的任何字段里。

## 7. 身份与凭证：run 级委托 token

### 7.1 粒度：run 级

中台 POST 消息本来就会触发一个 run——token 直接随 POST 送达
（`tokens` 包）。run 级而非 session 级的理由：

1. **零成本**：不需要额外的签发/换取调用；
2. **agent 不持久化任何凭证**：token 只活在 run 期间；
3. **爆炸半径与审计对齐 run**：泄露只影响一个 run；token ↔ run ↔ 工具
   调用三方可对账；
4. **吊销天然成立**：run 结束/失败即失效。

### 7.2 存储与多机：签发方为唯一事实来源

中台多机部署时，token 不能只存在签发它的那台机器内存里。结论：

- **agent 侧**：run 内存持有、用完即弃。一次 run 只在一台 agent 机器上
  执行，这没有多机问题；
- **中台（签发/校验方）侧**：token 做成**自包含签名断言（JWT 形态）+
  短 TTL（10–15 分钟）**。签名密钥是部署配置（所有机器相同，或非对称
  私钥签、各机器持公钥验），任何机器离线验签，**不需要共享存储、不需要
  回源签发机**；
- 吊销用短 TTL 兜底 + **敏感操作前实时查授权**（查中台自己的
  vault/绑定表——DB 天然多机一致）；
- `jti` 留作防重放钩子，内网 v1 可不做；若将来出现秒级吊销的合规要求，
  叠加 `jti` 黑名单即可，架构不变。

备选方案"不透明 token + 共享 Redis"也可行（可即时吊销、多一次读依赖），
作为演进选项记录，v1 不采用。

### 7.3 token 是委托票据，不是 OAuth token

中台 vault 存真正的长期 OAuth token；run token 只是"本次 run 代表该用户
行动"的短期凭证，MCP server 拿它向中台解析回真实授权。**agent 全程见不到
真凭证**。

边界情况：

- run 重试/重放：每次尝试新 token，旧的随旧 run 作废；
- run 结束后的动作（点卡片、审批编辑重发）：走中台业务路径 + 中台自己的
  vault，不经过 agent，不存在"run 结束后还要用 token"的场景；
- 将来若出现"run 之外 agent 还要活动"（定时跟进 run），那也是新 run
  新 token。

### 7.4 签发约束

- aud 严格限定为当次 run 真正需要的 server（即 `token_key` 对应的目标），
  **不签万能 token**；
- 中台 POST 的 token 包只包含该 session/run 实际可用的 server 凭证；
  缺失的 server 对本 run 直接不可用（`tools/list` 跳过），而不是运行到
  一半才失败。

## 8. 通信方式选型结论

| 方向 | 内容 | 方式 |
|------|------|------|
| 中台 → agent | 发消息/起 run | 同步 API（幂等键） |
| agent → 中台 | 事件流 | 签名 webhook 推送（异步、重试、幂等消费） |
| （升级）agent → Web 前端 | 实时事件 | SSE，不用 WebSocket |

原则：**命令用同步 API，事件用 webhook 推送，流式才上 SSE**。
"双向都提供普通 API"本身不是坏设计，坏的是把命令和事件通知混成一种调用；
不要让中台轮询 agent，让 agent 推。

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

因此本设计：agent 吐全量事件（含 tool_use/tool_result）；中台扮演
"IM 渲染器"（文本透传、tool 事件忽略或转状态行、确认动作渲染成卡片），
未来 Web 前端是"网页渲染器"，**契约相同、渲染策略不同**。

## 10. 迁移路径（渐进，不必一次到位）

| 阶段 | 内容 | 退出标准 |
|------|------|---------|
| P1 | 抽中台骨架：identity/vault/oauth + internal client + pending_actions 从 agent_core 迁出；中台开始消费 agent 事件 | agent_core 不再持用户凭证 |
| P2 | 业务工具 MCP 化：审批/RAG 改为中台 MCP server（per_run 鉴权）；agent 侧 MCP host + 配置注册表落地 | agent_core 内置工具只剩通用能力 |
| P3 | 前端契约固化：事件类型按 §5.2 定稿；中台成为唯一事件消费方；connection 退化为纯渠道网关 | 渠道消息全链路经中台 |
| P4 | 体验升级：Web 渠道接 SSE 事件流（打字机效果）；按需启用 token 包多 server | — |

每阶段保持现有测试可跑、服务可独立启动；P1/P2 期间允许新旧路径并存
（灰度开关）。

## 11. 开放问题

- 工具清单的配置归属：全局一份，还是 per-user/per-session 可不同？
  （倾向后者：`tools/list` 按 token 动态返回，agent 每 run 拉取而非启动
  时静态注册——§6.2 已按此设计，待实现验证。）
- session 压缩策略与跨渠道会话归一规则（归中台，待细化）。
- 审计的完整归属：业务动作审计在中台，对话审计在 agent，跨系统对账
  依赖 run_id 贯穿——run_id 的生成与传递规范待写入契约。
- 多 agent 实例水平扩展时 run 的调度（粘性 vs 抢占重试）——与 token 设计
  无关（run_id 全局可解析），但队列语义需定义。