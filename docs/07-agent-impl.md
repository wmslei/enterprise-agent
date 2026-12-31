# 07 · Agent 实现文档（v1）

> 对应 [05-target-architecture.md](05-target-architecture.md) §3/§4.3/§5/§6/§7
> 与 [06-implementation-plan.md](06-implementation-plan.md) Phase A/B/C 中
> agent 侧的任务。包名沿用 `agent_core`（服务角色 = agent，端口 8000）。
> 整理日期：2026-12-21。

---

## 1. 目标形态

纯执行面：**session store + per-session run 队列 + run 循环 + MCP host +
事件流**。无用户概念（接口/事件/日志中不出现 `agent_user`）、不持任何
用户凭证、不直接联系 gateway 与内部系统。

### 包布局（保留 / 新增 / 删除）

```
agent_core/
  app.py             # FastAPI 入口（现 main 拆出）
  config.py          # 瘦身：见 §6
  db.py              # schema 重写（§2），tx/锁机制保留
  core.py            # Agent 容器：装配下列组件（重写）
  session.py         # 改键：agent_user_id → session_id
  run/
    queue.py         # 重写：DB 持久化队列、认领式出队（§3）
    loop.py          # 保留工具循环，工具改走 MCP host（§5）
    wrap.py          # 保留：<<DATA>> 低信任包装
    system_prompt.txt # 保留通用规则；业务规则移控制面 MCP 工具描述（05 §3.2）
  llm/               # 保留：mock / openai_compat
  tools/
    registry.py      # 保留；ToolContext 改造（§5）
    builtin.py       # 删除业务工具，仅留 GENERAL（§5.3）
    delegate.py      # 新增：delegate 同步委派 tool（12 §9.3，§5.4）
  jobs/              # 新增：Job 机制（12 §7-§9，本文 §5.4）
    client.py        # panel job router 客户端（kinds/submit/status）
    tools.py         # create_job tool（kind enum 动态）
    manager.py       # JobManager：external 轮询 + builtin 终态驱动 + 重启恢复
    builtin.py       # builtin kind 注册表（subagent）+ 并发预算派发
  subagent.py        # 新增：子代理 profile 注册表（12 §9.2，首发 worker）
  mcp/
    host.py          # 新增：MCP 客户端连接管理（§5）
    config.py        # 新增：注册表（v1 硬编码，§5.1）
  events/
    store.py         # 新增：run_events 写入 + 回放查询（§4）
    emitter.py       # 新增：webhook 推送（outbox + 重试 + 心跳）（§4）
  errors.py          # 保留
  # —— 删除 ——
  # identity/  handlers/  clients/  inbox.py  outbox.py  pending.py  audit.py  webhooks.py
```

删除理由：identity/vault/OAuth → 控制面；handlers（审批工作流、dispatch）
→ 控制面；clients（internal、gateway）→ 控制面；inbox（gateway
webhook 入站）→ 控制面收消息后经命令面 API 进入；outbox（直发
gateway）→ 被事件流取代；pending/audit → 控制面。

## 2. 数据库 schema（agent.db）

```sql
-- session 与消息（键从 agent_user_id 换成 session_id；agent 不解释其含义）
CREATE TABLE sessions(
  session_id TEXT PRIMARY KEY, summary TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE session_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('user','assistant','tool','event')),
  content_json TEXT NOT NULL, run_id TEXT, compacted INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL);
CREATE INDEX idx_sm_session ON session_messages(session_id, compacted, id);

-- 入站消息队列（05 §4.3：DB 持久化、认领式出队、深度上限 3）
CREATE TABLE run_queue(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL, run_id TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL CHECK(source IN ('user','workflow','system')),
  text TEXT NOT NULL, context_json TEXT,
  idempotency_key TEXT UNIQUE,
  status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN ('queued','done','dropped')),
  enqueued_at REAL NOT NULL, claimed_at REAL);
CREATE INDEX idx_rq_session ON run_queue(session_id, status, id);

-- run 状态（runs 表改键：agent_user_id → session_id；无 user 列）
CREATE TABLE runs(
  run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded',
    'failed','cancelled','interrupted')),
  input_text TEXT, context_json TEXT, steps INTEGER NOT NULL DEFAULT 0,
  error TEXT, started_at REAL, finished_at REAL);

-- 事件持久化（05 §5.2：回放对账的数据基础；seq 按 run 内单调）
CREATE TABLE run_events(
  run_id TEXT NOT NULL, seq INTEGER NOT NULL,
  type TEXT NOT NULL, payload_json TEXT NOT NULL, ts REAL NOT NULL,
  PRIMARY KEY(run_id, seq));
-- webhook 投递队列（emitter 消费；per-run 按 seq 有序）
CREATE TABLE event_outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE, run_id TEXT NOT NULL, seq INTEGER NOT NULL,
  type TEXT NOT NULL, payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL,
  last_error TEXT, created_at REAL NOT NULL);
CREATE INDEX idx_eo_status ON event_outbox(status, id);
```

不再有：agent_users、identity_map_b、vault_tokens、bind_sessions、inbox、
pending_actions、message_records、outbox、audit_log、notices（全部归控制面）。

## 3. 命令面 API 与 run 队列

### 3.1 端点（鉴权：Bearer `K_TO_AGENT`，控制面持有）

| 端点 | 语义 |
|---|---|
| `POST /sessions/{session_id}/messages` | 递一条消息；body `{source, text, context, idempotency_key}`；**run 创建权在 agent**：受理即分配 run_id 并入队，返回 `202 {run_id}`；队满 `429 queue_full`；`idempotency_key` 重复 → 返回原 run_id（幂等） |
| `GET /sessions/{session_id}` | session 概要（消息数、最近 run） |
| `DELETE /sessions/{session_id}` | 删除全部历史；有 queued/running run 时 `409` |
| `GET /runs/{run_id}` | run 状态 |
| `GET /runs/{run_id}/events?after_seq=N` | 事件回放（对账主路径，05 §5.5） |
| `GET /healthz` | 健康检查 |

### 3.2 队列实现（run/queue.py 重写）

替代现有内存队列（`RunManager` 的 per-user list + merge 语义作废）：

- **入队**：`POST messages` 在一个事务里 `INSERT run_queue` + 分配 run_id +
  写 `run_events(run.queued, {position})` + 写 `event_outbox`；
  position = 该 session `status='queued'` 的行数（含本条）；
- **深度上限**：入队前计数，`>= 3` → 429，不落库；
- **出队（认领式）**：每 session 一个 worker；`UPDATE run_queue SET
  status='done', claimed_at=? WHERE id=(SELECT id FROM run_queue WHERE
  session_id=? AND status='queued' ORDER BY id LIMIT 1) AND status='queued'`
  ——受影响行数为 0 表示被别的 worker 抢走；
- **单 run 不变量**：worker 循环串行执行，前一个 run 终态后才出队下一条；
  进程重启时 `interrupt_stale`（保留现有逻辑，改按 session 处理）；
- **409 仅竞态兜底**：正常路径入队永不冲突，DELETE 与入队竞态时 DELETE 返回 409。

## 4. 事件面（events/）

### 4.1 事件类型（v1 最小集，05 §5.2 定稿）

信封：`{event_id, run_id, session_id, seq, type, payload, ts}`（seq 为
run 内序号）。

| type | 时机 | payload 要点 |
|---|---|---|
| `run.queued` | 入队 | `{position}` |
| `run.started` | 出队开始执行 | `{}` |
| `run.heartbeat` | 执行中空闲 ≥25s | `{}`（05 §5.2：≥30s 间隔） |
| `message.completed` | run 产出回复 | `{message}`（复用 common.models.Message union） |
| `run.succeeded` / `run.failed` / `run.cancelled` | 终态 | `{error?, usage}` |
| `run.authorization_lost` | 授权失效 | `{stage: "tools_list" \| "tool_call", usage}`；**可能无前置 run.started**（MCP 连接阶段即发现，05 §5.4） |
| `run.authorization_required` | 工具调用命中按需绑定门禁（hub 返回 -32002） | `{panel_data, context, usage}`；panel_data = panel 门禁错误数据，agent_core **原样中转不解析**（system 概念留在 panel 边缘）；run 终止语义同 authorization_lost，不喂模型（10 §7） |
| `run.interrupted` | 重启清扫 | `{}` |

`usage`（全部终态事件携带，05 §12.4）：`{model, input_tokens,
output_tokens, llm_calls, tool_calls}`——run 内多次 LLM 调用与工具调用
的累计值；控制面据此记成本台账并做配额快速路径（08 §4.4）。

写入规则：状态变更与 `run_events`/`event_outbox` 写入在**同一事务**，
杜绝"run 终态了事件却没落库"。

### 4.2 emitter

> **拆分注**（docs/13）：emitter 目标已改为 **gateway-back**——`AGENT_WEBHOOK`
> 默认 `http://localhost:8004/webhooks/agent`，签名密钥 `K_AGENT_TO_BACK`；
> 事件以裸 `AgentEvent` 投递（无 Envelope 包裹）。agent 调 panel MCP/jobs 时
> 另附 `X-Agent-User-Id` header（来自 `runs.context_json` 的透传值，docs/13 §5.4）。

- 后台循环扫 `event_outbox`，`POST {AGENT_WEBHOOK}`，HMAC
  `K_AGENT_TO_HUB`（复用 `common/signing.py`）；
- per-run 按 seq 升序推送；重试退避沿用现有 core_outbox 模式
  （BACKOFF 数组）；重试耗尽标 `dead` 并记日志——最终一致性由控制面
  回放对账兜底（`GET /runs/{id}/events?after_seq=N`）；
- 心跳：run 执行期间由 run loop 在 LLM 调用/长工具调用间隙触发。

## 5. 工具面：MCP host

### 5.1 注册表（mcp/config.py + mcp/plane.py + config/mcp_servers.json）

MCP server 声明在 JSON 配置文件里（默认仓库根 `config/mcp_servers.json`，
可用 `MCP_SERVERS_CONFIG` 环境变量覆盖）。**仓库只提交 example**
（`config/mcp_servers.example.json`），真实文件 gitignore、由部署方复制创建；
工具面完全依赖该文件，没有 env/Settings 回退——增删 MCP server 是配置变更，
不是代码变更：

```json
{
  "servers": [
    {"name": "hub", "auth": "session",
     "url": "http://localhost:8003/mcp", "token": "dev-only-agent-to-hub-mcp-key"}
  ]
}
```

`url`/`token` 为字面量（端点与密钥直接写在文件里）。校验严格且全有或全无：
任何非法（含 **name 重复**）都拒绝整个文件。加载由 `ToolPlane`（mcp/plane.py）
负责：**启动加载一次 + 定时重读**（默认 60s，`MCP_REFRESH_INTERVAL` 可配，
`<=0` 只启动加载）。文件缺失/格式错误时**不清空内存**——启动时为空、定时
刷新时保留上一次正常状态——只告警。run 只读内存中的 `plane.servers`，不碰文件。

`auth: session` 的连接固定携带三件套：
`Authorization: Bearer ${token}` + `X-Session-Id` + `X-Run-Id`
（05 §7.1；agent 的全部职责就是"带上并透传"，不解析不存储）。

合并与路由都在 `tools/router.py`（ToolRouter）：builtin Registry + 各 MCP
连接 + `mcp__<server>__<tool>` 路由表；run loop 只见到 `specs()` 与
`call()`，tool_call 由 router 路由回所属 server。

### 5.2 运行时流程（run 开始时）

1. 对配置里每个启用的 server 并行建 MCP 连接（streamable HTTP），带三件套；
2. `tools/list` → 工具名加全局前缀 `mcp__<server>__<tool>`（05 §6.3 双下划线）；
   结果按解析用户过滤（过滤发生在控制面侧，agent 只管透传）；
3. 若此阶段收到 `{"error": "authorization_lost"}` → run 以
   `run.authorization_lost` 失败，**不发 run.started**，错误不进模型；
4. 工具循环中 `tools/call` 结果统一 `<<DATA>>` 包装（复用 wrap.py）；
   同样的 authorization_lost 结构化错误 → run 失败 + 事件，不喂模型；
   `{"error": "authorization_required"}`（-32002，data 带 system +
   bind_url）→ `MCPAuthorizationRequired`（data 原样持有，不解析字段）→ run 以
   `run.authorization_required` 终止（payload 的 panel_data 原样中转）（10 §7），
   绑定链接由 hub 侧 notify_bind 发给用户，agent 不拼 URL。

### 5.3 builtin GENERAL（tools/builtin.py）

现有 9 个工具全部是业务工具（search_docs/get_doc/审批五件套等），
**全部迁控制面 MCP**。builtin 仅保留一个通用工具：

- `get_current_time`（无参，返回服务器时间）——满足"内置工具只剩通用
  能力"的验收标准；不强制，删空也可运行。

ToolContext（tools/registry.py）改造：删除 `internal`、`core`、
`agent_user_id` 字段，仅保留 `run_id`、`context`；MCP 工具不经
ToolContext，直接走 mcp/host。

### 5.4 run 内建 tool：create_job / delegate（12 §7-§9 回写）

run 启动时与 MCP 握手**并行**做 job kinds 发现
（`GET {HUB_JOBS_URL}/jobs/kinds`，12 §7.3）：可用性故障降级为
空列表（本轮失去 external kind），授权故障与 MCP 面同语义传播
（run 失败，不喂模型）。随后按 run 组装两个内建 tool：

- `create_job(kind, args)`：kind enum = builtin 注册表（`subagent`，
  恒在，发现降级不影响，12 §9.4）+ 本轮发现的 external kind；
  description 携带各 kind 的描述与 args_schema。external kind 走
  panel 提交 + JobManager 轮询（12 §8.1）；`subagent` 走进程内
  builtin 执行器（12 §8.4）：detached run（不占 session 槽位、
  抑制 message.completed、独立 `subagent_timeout`），超
  `max_concurrent_subagent_jobs` 排队不拒绝；
- `delegate(task, profile)`：同步委派，子代理 run 全新上下文
  （profile instructions + 任务，不含主 session 历史），叶子 run
  （无 create_job/delegate，深度 ≤1），usage 并入父 run；
  失败隔离为 tool error，授权故障照常向上传播。同一条 assistant
  消息内的多个 delegate 批内并发（上限 `max_concurrent_delegates`，
  普通 tool 照常顺序，结果按 tool_call 顺序回填，12 §2.2）。

## 6. 配置（config.py 瘦身）

保留：`db_path`、`llm_*`、`run_max_steps`、`run_timeout`、
`session_max_chars`、`queue_max`（默认改 **3**）、`placeholder` 相关删除、
`background`。

新增：`agent_webhook`（默认 `http://localhost:8003/webhooks/agent`）、
`k_agent_to_hub`、`k_to_agent`（校验入站 Bearer）、
`mcp_servers_config`（MCP 注册表文件路径，置空即关闭 MCP 面，见 §5.1）、
`mcp_refresh_interval`（MCP 注册表定时重读秒数，默认 60）。

Job/子代理新增（12 §13 回写）：`jobs_servers_config`（job 服务器注册表
文件路径，置空即关闭 job 面；端点与 token 都在注册表文件里，见 12 §7.1）、
`jobs_refresh_interval`（job 注册表定时重读秒数，默认 60）、`job_poll_interval`、
`job_max_poll_duration`、`job_max_consecutive_errors`、`subagent_timeout`、
`max_concurrent_subagent_jobs`、`max_concurrent_delegates`。

删除：gateway/internal 相关全部、oauth/vault、pending/notice、
`approval_ai_summary`。开发默认密钥沿用 dev-only 前缀风格。

## 7. system_prompt（run/system_prompt.txt）

保留通用 9 条中与技术行为相关的部分；**删除业务规则**（审批前复述确认、
不要编造字段等）——这些随工具描述迁到控制面 MCP 的 tool description
（现有 builtin.py 中各工具的 description 原文迁移）。用户/时间 meta
注入保留，但"当前用户"改为不注入（agent 无用户概念；展示名由控制面
渲染时使用）。

**后续加固**（联调期，针对小模型的指令遵循实测）：① 查询当前状态
必须当轮实际调用工具，禁止复用历史消息里的旧查询结果；一次工具都
没调用时禁止给出任何数据状态结论；② 回复中顺带提及单据状态同样须
以当轮工具结果为准；③ 不主动附带用户未询问的单据状态/进度。业务
规则随工具的边界不变——这些全是"何时必须调工具/如何引用结果"的
行为约束。发卡后不复述卡片内容的规则在 tool description 与工具返回
文案中兜底（硬抑制见 08 §4.3）。

## 8. 测试要点（tests/agent_core 改造）

- 队列：并发入队、深度 3、429、认领竞争、重启 interrupt_stale（按 session）；
- 事件：终态与事件同事务；回放 `after_seq` 分页正确；seq 按 run 单调；
- 命令面：幂等键重放返回原 run_id；DELETE 409 竞态；
- MCP host：三件套 header 正确；authorization_lost 两时点（tools_list /
  tool_call）；`<<DATA>>` 包装回归；
- 用 fake MCP server（tests 内 stub）替代原 internal mock。