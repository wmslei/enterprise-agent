# 子代理与后台 Job 设计（12-subagent-and-jobs）

本文档沉淀两轮设计分析的结论：①子代理（sub-agent）采用哪种编排模式；
②长耗时任务（生图/视频、内部系统长任务）如何接入。两者最终收敛到同一个
抽象——**kind 可插拔的 Job 机制**，以及一条统一原则：**主 agent 是唯一的
协调者和唯一的说话人**。

设计依据：docs/architecture.md §4（session/run/sub-agent 三概念）、
docs/05 §5-6（run 模型与 MCP）、docs/07（run_tools_loop 实现）。

## 1. 背景与问题

1. architecture §4.1 已把 sub-agent 列为第三个正交概念，但未定编排模式：
   handoff（移交控制权）还是 delegation（委派）？阻塞还是不阻塞？
2. 出现长耗时需求（生图/视频生成、内部系统的长任务）：不能占用 run
   （run_timeout=120s、一 run 一 session、queue_max=3 都会被击穿）。
3. 讨论中先后涉及：长耗时任务、workflow 编排、异步子代理——三者的
   **触发方式与完成回调**骨架相同，是否应收敛为一个抽象。

结论：是。抽象的是**生命周期管理层**（提交→跟踪→完成再入），不是执行层；
执行层按 kind 可插拔。

## 2. 子代理：delegation-as-tool，不是 handoff

### 2.1 模式选择

| 维度 | handoff（移交） | delegation（委派，选定） |
|------|----------------|------------------------|
| 控制权 | 移交给子代理，主 agent 退场 | 留在主 agent，子代理是 tool |
| 历史传递 | 全量带过去 | **不带**：子代理只拿 [子 system prompt + 任务] |
| 与用户隔离原则 | 冲突（上下文/身份连带移交） | 一致（architecture §4.2 用户隔离是硬性要求） |
| 结果回主 | 需再移交回来 | tool result 天然回主 |

handoff 被否决的核心原因：历史/身份全量传递与本项目"主 agent 持有用户
身份、权限、渠道"的隔离原则正相反。

### 2.2 阻塞语义（成熟实现的共识）

- **默认按调用阻塞**：一次 delegate tool call 阻塞等待子代理结果，结果以
  tool result 回到主 run 的上下文（Claude Code Task tool、Copilot CLI
  subagent 均如此）。
- **并行 = 多次调用并发**，不是"不阻塞"：主 agent 在一条 assistant
  消息里发多个 delegate tool call，run_tools_loop 从顺序 for 循环改为
  对批内 delegate 调用 gather。wall-clock 从求和变取 max——这是在
  run_timeout 内塞下更多工作的手段。批处理规则：
  - 混合批次只并发 delegate，普通 tool 照常顺序；
  - `max_concurrent_delegates` 上限，超限排队不拒绝；
  - 失败隔离（gather return_exceptions）：单个子代理失败只影响它自己的
    tool result，批内其他 call 照常；
  - 每个 call 仍是独立子代理（独立上下文、深度 ≤1、token 各自并入
    RunUsage）。
- 批内任务超出主 run 剩余预算时，模型应改用异步子代理
  （create_job(kind=subagent)，§2.4），两者可在同一条消息里混用。
- 真正的 fire-and-forget（不阻塞、结果走别的通道）是**另一件事**，见 §5
  的 Job 机制；常规子代理不需要它。
- **已实现**：run_tools_loop 对同一条 assistant 消息的批内 delegate
  调用 gather 并发（信号量上限 max_concurrent_delegates，超限排队）；
  普通 tool 照常顺序；tool result 仍按原 tool_call 顺序回填。

### 2.3 v1 落地要点（delegation）

- `delegate(task, profile)` 作为 run_tools_loop 内的内建 tool；
- 子代理消息 = [子 system prompt + 任务描述]，**不含主 session 历史**；
- 深度 ≤1（子代理不能再派生）；
- v1 用临时子代理（parent_run_id 关联即可），不做持久化子代理树；
- 子代理 token 消耗并入父 run 的 RunUsage；
- delegate 调用批内并发（上限 max_concurrent_delegates，§2.2）。

### 2.4 异步变体：subagent 作为 builtin job kind

同步委派被父 run 的 run_timeout（120s）封死，且用户必须等在主 run 里。
需要"用户先拿 ack、结果稍后到"或超出 run 预算的任务（深度研究类）时，
走 job 机制：**kind=subagent 的 builtin job**（§4.3、§8.4）。分工：

- 秒级~分钟级、主 run 等得起 → 同步 `delegate` tool（§2.2）；
- 超预算 / fire-and-forget → `create_job(kind=subagent)`，立即返回
  {job_id}，子代理在后台跑，完成经再入通道（§6）由主 agent 投递。

### 2.5 编排的三个层次（分类学，避免概念混淆）

| 层次 | 机制 | 控制流在谁手里 | 本项目 |
|------|------|---------------|--------|
| 同步委派 | sub-agent as tool | 主 agent 模型 | §2，v1 做 |
| 控制移交 | handoff | 接收方 agent | 不做 |
| 脚本编排 | workflow（Claude Code dynamic workflows 式：脚本持有循环/分支/中间结果，后台跑，只有最终答案进模型上下文） | 编排脚本 | 留作 kind 位（§4.3），v1 不做 |

## 3. 长耗时任务：成熟模式六要素

对照 OpenAI（background mode + webhook）、Manus（v2 异步 API +
polling/signed webhook）、LangGraph（durable execution）、Claude Code
（run_in_background + BashOutput 增量轮询）、Copilot CLI（async bash +
background agent + 完成通知）后的共识：

1. **提交只返回 ack（job_id），永不返回结果**；
2. **生命周期状态机**：submitted/queued → running → succeeded/failed/
   cancelled（Manus 另有 waiting：等人工输入，是一等公民状态）；
3. **完成信号双通道**：轮询（poll）或回调（webhook），成熟系统两者都支持；
4. **持久化 + 重启可恢复**（durable execution：LangGraph checkpointer、
   OpenAI "connection drops don't kill the response"）；
5. **HITL 等待是持久化状态**，不是回调临时态；
6. webhook 工程：按事件 id 去重、校验事件归属、先 2xx 再异步处理。

关键差异点：CLI 类产品（Claude Code/Copilot CLI）的后台任务是
**模型轮询**（开发者守在终端）；本产品的终端用户已离开 IM，必须是
**worker 推送**——完成信号要主动触发主 agent 的新 run 来投递结果。

## 4. 抽象 Job 机制

### 4.1 统一骨架（所有 kind 共用，harness 实现）

| 要素 | 内容 |
|------|------|
| 身份 | job_id（内部）、out_job_id（外部）、kind、session_id、origin_run_id |
| 状态机 | submitted → running → succeeded / failed / cancelled（waiting 留扩展位） |
| 提交语义 | submit 只返回 ack，结果经完成再入通道送达 |
| 完成再入 | 完成 → 入队 session 新 run（绕过 queue_max，§6）→ 主 agent 投递 |
| 持久化 | DB 落盘；启动扫描在途 job 恢复（pull-only 下即恢复轮询） |
| 操作 | cancel、list |

**边界原则**：JobManager 只做 track + notify，不做业务判断，不知道渠道
和消息格式——与 RunManager 对称（RunManager 管 agent run 生命周期，
JobManager 管后台 job 生命周期），也是"agent_core 不关心 user"分层原则
的延续（job 表**不设 agent_user_id**，权限/绑定由 run 内现有授权机制
兜底，见 §6.3）。

### 4.2 payload 不透明

job 的 args/result 一律当不透明 JSON blob 存取，harness 不解释内容。
kind 描述符（给模型的 description + args schema）由发现协议带来（§7）。

### 4.3 kind 可插拔：builtin 与 external 两类

kind 注册表有两个来源，`create_job` 的 enum 合并两者（builtin 的
description/args_schema 硬编码在 agent_core，external 的经 §7.3 从
panel 发现）：

- **builtin kind**：执行器在 agent_core 进程内，无外部协议、无轮询；
  完成信号由内部终态事件直接驱动；
- **external kind**：执行器在内部系统，经 panel job router 转发调用
  （§7），JobManager 轮询完成。

| kind | 类 | 执行方式 | v1 |
|------|-----|---------|-----|
| video / image（生成视频/图片） | external | 提交到外部 provider，轮询完成 | 做（首个实现；原 media 拆为 video/image 两个 kind） |
| internal-task（内部系统长任务） | external | 同上，走 §7 接入协议 | 做（与 video/image 同一机制，仅 kind 不同） |
| subagent（异步子代理） | **builtin** | 启动 detached 子代理 run，终态事件驱动（§8.4） | 做（执行器无 HTTP，随机制一起） |
| approval（HITL 审批） | builtin | 现有 pending_actions 即其雏形 | 留扩展位（§4.4），不迁移 |
| workflow | external/builtin 均可 | 执行器是编排脚本运行时；job 表只记**顶层生命周期**，内部进度/checkpoint/子步骤归 workflow 引擎自己 | 留 kind 位，不做 |

判定"要不要建 job"的标准：**工作是否需要活得比提交它的 run 久**。
需要 → job；同步委派在 tool call 内阻塞返回，run 结束即结束，无独立
生命周期（§2.4 是它的异步变体，才需要 job）。

### 4.4 与 HITL 的关系（演进位）

现有审批（pending_actions → 卡片 → 回调 → 新 run）本质上就是
kind=approval、status=waiting 的 job。v1 不迁移，但接口设计上留口子：
完成再入通道（§6）就是为这种统一准备的，将来"完成信号"可泛化为
"job 状态变化事件"。

## 5. 唯一原则：主 agent 是协调者也是说话人

**所有后台产出（job 完成、workflow 结束、异步子代理结果）一律通知主
agent，由主 agent 组织并投递给用户。** 不做"JobManager 直接推消息到
渠道"的旁路。

理由：

1. 直接推送会击穿既定隔离原则——主 agent 持有用户身份、权限、渠道；
   只有 message.completed 能到达用户渠道；
2. 分离更干净：JobManager 永远不知道渠道/格式，只发完成事件；
3. 设计更简单：再入路径只有一条（完成 → 新 run），无特例。

代价（接受）：每次投递多一次模型调用。收益：主 agent 可加解说、容错、
处理失败态；可用便宜模型跑投递 run。

## 6. 完成再入通道

### 6.1 入队策略：完成事件绕过 queue_max

queue_max=3 是**用户消息**的背压（可过期、可合并、防刷）；job 完成是
**有承诺的交付物**（数量受在途 job 数约束），必须始终入队，不因队列满
而丢弃。可选加一个高水位安全 cap（如 100）防 bug 刷爆。

### 6.2 去重 = 状态迁移幂等

pull-only 下没有入站 webhook 去重问题，但轮询会重复看到完成态。规则：
**入队只发生在 running → succeeded 这一次迁移**，用条件更新兜底：

```sql
UPDATE jobs SET status='succeeded', ... WHERE job_id=? AND status='running'
-- 影响行数 = 1 才入队
```

（将来若加 webhook，再引入 OpenAI 式入站去重：按事件 id + job_id。）

### 6.3 入队前检查（最小化）

- **session 存在** → 不存在则 job 标 completed、记"未投递"，按策略丢弃；
- **绑定有效性不主动查**：run 执行时走现有 session → MCP → 授权链路，
  失效自然触发 run.authorization_lost（docs/07 §4.1），job 层不重复判断；
- **例外——轮询撞上的授权错误**：JobManager 轮询经 panel，收到
  authorization_lost / authorization_required（§7.2）说明用户已失权/
  未绑定，此时**job 标 failed(authorization) 且不入队投递 run**
  （用户已无接收渠道；重绑后由用户重新发起）。

### 6.4 新 run 的内容

完成事件转成结构化输入消息交给主 agent，例如：
"job {kind} {job_id} 已完成，结果：{result}"（失败则带 error），由模型
组织对用户的投递。

### 6.5 批处理（可选优化，v1 不做）

N 个完成 = N 个 run = N 次模型调用。可改为：完成事件持久化记录，主
agent run 启动时一次性 drain 全部 pending 完成合并投递。v1 用户一次只
生成一个任务的场景下不必做；接口上把"完成事件落表"与"入队动作"分开，
就保留了将来合并的空间。

## 7. 接入协议：panel 转发、pull-only（v1 定稿）

**v1 决策：**

1. agent_core 不开放 webhook，也不开放任何入站 API；
2. **agent_core 也不直连内部系统**——job 流量全部经 panel
   （control_plane）专用 job router 转发，与 MCP 完全同构：
   **internal 提供能力、panel 转发、用户凭证由 panel 注入**
   （on-behalf-of，token 永不进入 agent_core，同现有 tool handler
   模式——router.py/resolve.py 的 resolve + vault gate + 审计全部复用）；
3. 完成信号全部由 JobManager 轮询获得；webhook 留作后续优化，且其
   入站边缘也是 panel 而非 agent_core（§12）。

### 7.1 两层协议面

**层一：agent_core → panel job router**（HTTP，与 /mcp 同款鉴权形态）：

```
GET  /jobs/kinds                        → [{kind, description, args_schema}]
POST /jobs/submit       {kind, args, job_id?}  → {out_job_id, kind}
GET  /jobs/status?kind=&out_job_id=     → {status, result?, error?, job_id?}
       status ∈ running | succeeded | failed
       job_id?: 提交时传入的关联 id，原样回传（§7.4 关联 id 模式）

请求头：Authorization: Bearer ${注册表 token}
        （jobs_servers.json 中对应 server 的 token，须与 panel 的
        K_AGENT_JOBS 一致；注册表见下）
        + X-Session-Id / X-Run-Id（成对出现，docs/05 §7.2）
错误语义：
  401  agent 凭证无效
  400  头不成对 / kind 未知 / args 校验失败
  403  {"error": "authorization_lost"}
  403  {"error": "authorization_required", "system": ..., "bind_url": ...}
  502/503  内部系统不可用
```

job 面由一份 JSON 注册表文件驱动（默认仓库根 `config/jobs_servers.json`，
可用 `JOBS_SERVERS_CONFIG` 覆盖；**仓库只提交 example**）——**与 MCP 注册表
同构**（07 §5.1）：可声明多个 job 服务器，**启动加载 + 定时重读**（默认 60s，
`JOBS_REFRESH_INTERVAL` 可配），文件缺失/格式错误（含 name 重复）不清空内存、
只告警。每个 server 为 `{name, url, token, mode?, webhook_secret?}`，
`name` 唯一，用于 kind 命名空间（§7.3）与 submit/poll 的路由；`url`/`token`
为字面量。`mode` ∈ `poll`（默认）| `webhook`（状态回传改回调，§7.6），
webhook 模式必须配非空 `webhook_secret`。agent 侧没有 env/Settings 回退，
job 端点与密钥都在该文件里。

**层二：panel → 内部系统任务 API**（转发）：

- panel job 注册表沿用 tools/hr.py、oa.py 的先例——**kind 描述符
  （system、description、args_schema、submit_path、status_path）声明在
  panel 代码/配置**，内部系统只提供任务 API；
- handler 携带**用户 vault token** 调内部系统任务 API；
- 内部系统任务 API 校验用户 token 与业务权限（docs/10 §4.4）。

### 7.2 鉴权链路（全部复用 MCP 模式）

- `resolve(session_id, run_id)` → 用户；**每次调用 live 检查、不缓存**
  （撤销即时生效，resolve.py 语义）；
- 按 kind 所属 system 查 vault gate：未绑定/pending →
  authorization_required + bind_url；revoked → authorization_lost；
- 审计：每次 submit/轮询写 audit（同 tool.call 模式）；
- **轮询的 run_id**：X-Run-Id = origin_run_id。resolver 只做
  session→user 映射 + user active 检查，**不检查 run 是否存活**，
  提交 run 已结束也合法（审计语义恰好正确：job 由该 run 派生）。

### 7.3 kind 发现：per-run，按用户过滤

- run 开始时向注册表里**所有 job 服务器并行**发 `GET /jobs/kinds`
  （`asyncio.gather`，与 MCP 连接建立也并行，不增加关键路径延时），各
  服务器返回的 kinds 合入 `create_job` 的 kind enum；
- **命名空间**：external kind 以 `job__<server>__<kind>` 进 enum（与
  `mcp__<server>__<tool>` 同构，05 §6.3），避免多服务器间撞名；builtin
  subagent 保持裸名。描述符携带真实 kind + 所属 server，submit/poll 按
  server 路由回属主服务器——**不做字符串解析**；
- **按用户过滤**：panel 解析用户后只返回其有权限系统的 kinds
  （与 tools/list 过滤粗策略同构）——模型只看到自己能用的 kind；
- 降级：某个 job 服务器 kinds 不可达 → **只**该服务器的 external kinds
  不进 enum（builtin subagent 与其它服务器的 kinds 不受影响），**不能打死
  普通聊天 run**（MCP tools/list 是权限语义、失败即 fail run；kinds 是
  能力目录，失败降级）。**鉴权错误例外**：403 authorization_lost/required
  与 MCP 工具面一致向上传播、fail run（§7.5），不当作可降级；
- 模型 toolcall 已下线/无权限的 kind → 403/400 → error tool result
  给模型自纠。

**演进位（文档记录，本次不做）**：后期可改"启动 + 定时刷新 + 内存
缓存"消除每 run 发现延时；因 kinds 现按用户过滤，缓存 key 须含用户
维度。MCP tools/list 可复用同一缓存机制（docs/05 §6.2 已有此优化位）；
若做，两者一起换同一机制，不搞两套语义。

### 7.4 接入方工作量

| 内部系统提供 | 需要做的 |
|-------------|---------|
| 任务 API（submit/status）+ 用户 token 校验 | 在 panel 注册表声明 kind 描述符（system + paths + schema），panel 零新组件以外的改动 |
| 特殊鉴权/复杂逻辑 | 在 panel 写转发 handler 变体（后续扩展位） |

内部系统**无需理解内部 job_id 的语义**——它只是 agent_core 在提交前
生成的关联 id（correlation id）：接入方把它原样存下、在 status 响应与
webhook 回调里原样回传即可（登记与对账是 agent_core 的事，JobManager
是进程内方法调用）。agent_core **不知道用户 token 的存在**（vault 注入
在 panel）。关联 id 让回调/轮询按 agent_core 自己的主键对账，而不是去
猜外部 handle（§7.6）。

### 7.5 create_job tool 流程（external kind）

> builtin kind（subagent）不走本节协议，提交与完成见 §8.4。

```
模型 toolcall create_job(kind, args)
  → 校验 kind 在注册表（含用户权限）
  → 先生成本地 job_id（agent_core 主键，提交前就绪，§7.4 关联 id）
  → POST panel /jobs/submit（triple header，body 带 job_id）
      panel: resolve → vault gate → 用户 token 转发 → out_job_id
      （job_id 透传给内部系统，由其存储并回传）
  → 持久化 job（job_id ↔ out_job_id + system）
  → tool result 返回 {job_id, status:"submitted"}，run 正常继续/结束
  → 主 agent 告知用户"已提交，完成后通知你"

对账：轮询/回调若回传了 job_id，agent_core 校验其与本地行一致后才写入
（不一致按错误处理，防止把 A 任务的结果写到 B 任务上）；未回传的按
(server, kind, out_job_id) 反查（§7.6）。

授权错误翻译（submit 发生在 run 内）：
  authorization_required → 复用 run loop 的 -32002 处理：run 结束，
                           hub 发按需绑定链接（docs/10 §7）
  authorization_lost     → run 失败（-32001 语义，不喂模型）
```

生图/视频等高成本 kind 可挂现有审批流（risk=propose，docs/architecture
§7.4）：提交前先走 Pending Action 确认。

### 7.6 状态回传：webhook 模式（回调）

poll 模式下状态由 agent_core 轮询拉取（§7.1 层一）。`mode: "webhook"` 的
server 反转方向：**接入方主动 POST 终态，agent 不再对该 server 发
`GET /jobs/status`**。

**入站边缘是 control_plane，不是 agent_core**（§12 演进路径第 1 条的落地）：
agent_core 只在内网，外部 job server 不可直连，回调走两跳中继：

```
接入方（外部）                     control_plane（边缘）                agent_core（内网）
POST /webhooks/jobs/{server}   →  校验 X-Webhook-Secret            →  复验 secret + 校验 body
     X-Webhook-Secret: …            （JOBS_WEBHOOK_SECRETS_JSON，        + 按 job_id 或
                                    按 server 配置，与注册表            (server, kind, out_job_id)
                                    secret 独立轮换）                  反查 + 幂等 apply
                                →  原样转发 POST /webhook/jobs/{server}
                                    （同 secret 头，状态码/响应体透传）
```

```
body：  {job_id?, kind, out_job_id, status ∈ running|succeeded|failed, result?, error?}

  job_id：agent_core 提交前生成并交给接入方的关联 id，接入方回传
          （kind 放 body 而非 URL path，两个 webhook 同此约定）。
          有 job_id → 按主键反查，且 server/kind/out_job_id 须与该行
          一致，不一致 409（串线/伪造回调拒绝）；无 job_id（旧版接入
          方）→ 按 (server, kind, out_job_id) 反查，唯一索引保证单行。

响应语义（agent_core 产生，中继透传）：
  200  {ok, job_id, status}          running 为 no-op（仅确认）
  400  body 缺字段 / status 非法 / out_job_id、kind、job_id 类型非法
  401  secret 缺失或不对（hmac.compare_digest 恒时比较）
  404  server 未注册 / job_id 或 (server, kind, out_job_id) 无对应 job
  409  该 server 是 poll 模式（配置错方向）/ 回传的 job_id 与本地行不一致
```

要点：

- **两层 secret，两层职责**：边缘 secret（control_plane
  `JOBS_WEBHOOK_SECRETS_JSON`，按 server 隔离，新增 job server 加一条即可）
  把外部伪造挡在边界；agent_core 用自己注册表里的 `webhook_secret`
  （config/jobs_servers.json）复验，防内网横向渗透。两份 secret 须一致，
  可独立轮换；
- **中继是哑管道**：control_plane 只验 secret + 原样转发（body/头/状态码
  全透传，agent 不可达回 502），不解析业务语义、不去重——幂等与去重仍归
  agent_core；
- **鉴权与 command 面隔离**：agent_core 的 webhook 路由挂在 bearer
  `command` router 之外，用共享 secret 而非用户/MCP token——回调方是内部
  系统服务，不代表任何用户。该端点仅内网可达（§7 决策 1"agent_core 不开放
  入站 API"的唯一例外：不暴露公网，只接受 control_plane 中继的转发）；
- **幂等**：终态重复投递安全——`apply_callback` 走条件 UPDATE
  （仅 running→终态），重复回调 no-op（§6.2 同语义）；
- **安全网仍在**：webhook 模式只是不再主动轮询，`max_poll_duration`
  超时检查照跑，到期判 `failed(webhook_timeout)`（"回调超时，任务状态
  未知"），接入方彻底失联不会让 job 永远挂起；
- **接入方工作量**（对照 §7.4）：任务到达终态后按 §7.1 同款 backoff 形
  态推送（mock_internal `tasks/callbacks.py` 为参考实现：settle + 推送
  worker，401/404/409 视为永久失败不再重试），推送地址是 control_plane
  中继端点（`MOCK_JOBS_WEBHOOK_URL`）而非 agent_core；submit 协议不变。

## 8. JobManager 与数据模型

### 8.1 JobManager（agent_core 内，RunManager 的兄弟组件）

- asyncio worker，镜像 RunManager 的形态（queue.py：claim、heartbeat、
  recover）；
- 职责：扫在途 job → 状态迁移（§6.2 幂等）→ 完成/失败时触发再入通道
  （§6）；**轮询只适用于 external kind**（按 interval 经 panel
  `GET /jobs/status` 轮询，§7.1 层一；X-Run-Id = origin_run_id，§7.2；
  `mode: "webhook"` 的 server 例外——不轮询，状态由回调驱动，§7.6）；
  builtin kind 无轮询，完成由内部终态事件驱动（§8.4）；
- 启动恢复：扫 status='running' 的 external job 直接恢复轮询（pull-only
  无需与外部对齐任何状态）；builtin 子代理 job 见 §8.4 恢复规则；
- **轮询失败 ≠ 任务失败**：网络错误/5xx 记 consecutive_errors 继续等。
  三个预算：poll_interval、max_poll_duration（超时判 failed）、
  max_consecutive_errors；**授权错误不在此列**——
  authorization_lost/required → job failed(authorization)，不入队（§6.3）；
- cancel：v1 external 只停轮询 + 本地标 cancelled，不通知内部系统；panel
  协议留可选的 `DELETE /jobs/{out_job_id}?kind=` 扩展位，接了才调。
  builtin 子代理 job 的 cancel = 取消对应 detached run。

### 8.2 jobs 表（agent_core/db.py 扩展）

```
jobs(
  job_id TEXT PRIMARY KEY,        -- 内部 id
  kind TEXT NOT NULL,
  session_id TEXT NOT NULL,
  origin_run_id TEXT,             -- 提交它的 run（审计溯源 + 轮询 X-Run-Id）
  status TEXT NOT NULL,           -- submitted|running|succeeded|failed|cancelled
  args JSON NOT NULL,             -- 不透明
  out_job_id TEXT,                -- 外部 handle；builtin 为 NULL
  result JSON,                    -- 不透明
  error TEXT,
  consecutive_errors INTEGER DEFAULT 0,
  created_at TEXT, updated_at TEXT, completed_at TEXT
)
```

无 agent_user_id（§4.1 边界原则）。索引：(status)、(session_id)，以及
**部分唯一索引** `ux_jobs_server_kind_outjob ON jobs(server, kind,
out_job_id) WHERE out_job_id IS NOT NULL`——同一 server 同一 kind 下
out_job_id 全局唯一（跨 kind 允许重复，见 §7.6 关联 id 模式），回调按
job_id 主键（首选）或 (server, kind, out_job_id) 反查 job 才有确定性；
builtin kind 的 out_job_id 为 NULL，不受约束。唯一索引建在 `_migrate`
而非 SCHEMA：启动时先查重复行，有重复直接报错列出（数据问题要炸响，
不能静默吞），干净库才建索引；存量库重复行需人工清理后重启。
builtin kind（subagent）的 result = 子代理回传的摘要/结构化结果。

### 8.3 组件地图（更新后）

```
RunManager     —— agent run 生命周期（已有，queue.py）
JobManager     —— 后台 job 生命周期（新增，本节）
完成再入通道    —— HITL 回调→新 run 的泛化（§6，完成也走它）
outbox/gateway —— 投递（已有，不变）
主 agent       —— 唯一协调者、唯一说话人（§5）
```

### 8.4 builtin 执行器：异步子代理（kind=subagent）

提交（create_job tool 内，进程内调用）：

1. 校验并发预算 `max_concurrent_subagent_jobs`（子代理消耗真实模型
   调用，必须有上限）；
2. 启动一个 **detached run**：进 runs 表、带 `origin_job_id` 标记，但
   **不占 session 的 one-run-per-session 槽位、不进用户消息队列**——
   它是内部工作 run，不是会话 run；
3. job 落表（system/out_job_id 为 NULL），status=submitted→running；
4. tool result 返回 {job_id, status:"submitted"}。

子代理 run 的语义（复用 run 机器，四处特殊化）：

- **上下文**：全新 [子 system prompt + 任务]，不含主 session 历史
  （§2.3）；
- **权限**：走同一 session 的 MCP 连接，同一用户权限——权限语义不变、
  隔离语义不变；授权失效 → run 失败 → job failed（§6.3 兜底）；
- **timeout**：用独立的、更长的 `subagent_timeout`（不受父 run
  run_timeout=120s 约束，这正是异步变体存在的理由）；
- **说话人原则**：子代理 run **抑制 message.completed**，任何产出都不
  直接到用户渠道；终态时把摘要写入 job.result。

完成信号（无需轮询）：

- run 终态事件（run.succeeded / run.failed / run.cancelled /
  run.interrupted，已有）→ 条件更新 job（§6.2 同一幂等规则）→
  再入通道入队主 agent run（§6）→ 主 agent 组织投递；
- **恢复**：进程重启时 running 的子代理 job 对应 run 已死 → 直接标
  failed(interrupted)，**不复跑**（子代理无副作用幂等保证，复跑可能
  重复执行动作）；submitted（超预算排队中）同样终止，失败通知照常入队；
- token 消耗：同步 delegate 并入父 run 的 RunUsage（§2.3）；**异步
  子代理无法并入**——origin run 早已终态，无法追改其 usage 事件。
  实现偏差（v1 接受）：detached run 自带 run.succeeded/failed 的
  usage，成本统计按 run 汇总时天然覆盖；
- 深度 ≤1：子代理 run 内**既不提供 create_job 也不提供 delegate**，
  是真正的叶子（§2.4 同）。

## 9. Tool 契约：delegate / create_job / profile

### 9.1 成熟实现的子代理定义（参照）

两家 CLI 的子代理定义收敛为同一模式——**命名角色目录 + 任务文本分离**：

| | Claude Code | Copilot CLI |
|---|---|---|
| 定义载体 | `.claude/agents/*.md`：YAML frontmatter + body | `.github/agents/<name>.agent.md`：frontmatter + 指令正文 |
| 必填字段 | **只有 name 和 description** | **description 必填**（"Copilot reads it to decide when to hand the agent a task"） |
| system prompt | body 即子代理 system prompt；子代理拿到的是"该 prompt + 基本环境信息"，**不继承父 system prompt/上下文** | 同 |
| 工具控制 | `tools` / `disallowedTools` 白名单/黑名单 | `tools` 可选子集，缺省 = 全部工具 |
| 模型覆盖 | `model`（sonnet/opus/haiku/inherit） | `model` 单个或列表（按序尝试） |
| 深度/并发 | 运行时配置 `CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH`（默认 3 层） | 运行时配置 `subagents.maxConcurrency` / `maxDepth` |
| 计费/用量 | 子代理请求计入同一用量额度 | 同 |

要点：**深度/并发是运行时预算，不是 profile 字段**；profile 只定义
"角色"（是谁、擅长什么、能用哪些工具、用什么模型）。

### 9.2 本项目 profile 定义（采纳上述模式）

```
profile = {
  name,           # 必填，模型按名字选择
  description,    # 必填，给模型的路由依据（什么任务用哪个 profile）
  instructions,   # 必填，子代理 system prompt（正文）
  tools,          # 可选，工具白名单（从父 run 可见集合中过滤）；缺省 = 继承
  model,          # 可选，模型覆盖；缺省 = 继承
}
```

- v1：agent_core 配置内置 profile，首发一个通用 `worker`；
  后续可扩展为配置文件多 profile（对齐两家的"目录"形态）；
- 深度 ≤1、并发上限是运行时配置（§2.2、§8.4），不进 profile。

### 9.3 delegate（同步委派）schema

```json
{
  "name": "delegate",
  "description": "把独立子任务委派给子代理并等待结果。子代理没有主会话上下文，task 必须自包含。适用于秒级~分钟级子任务；更长或无需等待的任务用 create_job(kind=subagent)。",
  "inputSchema": {
    "type": "object",
    "properties": {
      "task":    {"type": "string", "description": "完整任务描述（子代理看不到主会话历史）"},
      "profile": {"type": "string", "enum": ["worker"], "description": "子代理角色，默认 worker"}
    },
    "required": ["task"]
  }
}
```

### 9.4 create_job（异步，builtin + 发现式统一）schema

```json
{
  "name": "create_job",
  "description": "提交长耗时后台任务，立即返回 job_id；任务完成后会自动通知你，由你组织投递。回复中引用的 job_id 必须逐字来自本工具本次的实际返回。",
  "inputSchema": {
    "type": "object",
    "properties": {
      "kind": {"type": "string", "enum": ["subagent", "<发现式 kind，动态>"]},
      "args": {"type": "object", "description": "按该 kind 的 args_schema 传参"}
    },
    "required": ["kind", "args"]
  }
}
```

- enum 在 run 启动时拼装：builtin 注册表（硬编码）+ §7.3 从 panel
  `GET /jobs/kinds` 的发现结果（**按用户过滤**）；发现失败 → external
  kinds 不进 enum（§7.3 降级），builtin 不受影响；
- builtin subagent 的 args schema 固定：`{task: string, profile?: string}`
  （同 §9.3 字段语义）；
- external kind 的 args 按发现带来的 args_schema 校验；无 schema 则透传；
- kind 不在注册表 / args 校验失败 → error tool result 给模型自纠；
- 选择规则写进两个 tool 的 description（等得起→delegate；等不起→
  create_job），模型侧无 mode 参数。

## 10. 端到端时序示例

### 10.1 生视频（external kind + 审批挂接）

```
用户（飞书私聊）: "生成一条 15 秒的产品宣传视频"

run 1
  model → create_job(kind=video, args={prompt, duration: 15})
  harness: video 属高成本 kind（risk=propose）
          → Pending Action + 审批卡片；run 结束等待确认
用户点"同意"
  回调 → run 2
  harness 实际提交: POST panel /jobs/submit（triple header）
          panel: resolve → vault gate → 用户 token 转发内部系统
          → out_job_id；job 落表（running）
          tool result {job_id, submitted}
  model → "已提交，完成后通知你"；run 2 结束

JobManager 轮询 panel GET /jobs/status（interval=30s，
X-Run-Id = origin_run_id，§7.2）
  → status=succeeded, result={video_url}
  → 条件更新 running→succeeded（影响行数=1，§6.2）
  → 再入通道：session 存在 → 入队（绕过 queue_max，§6.1）

run 3（投递 run）
  输入: "job video j_123 已完成，结果: {video_url}"（§6.4）
  model 组织语言 → message.completed → 飞书私聊发出视频链接
```

### 10.2 异步子代理（builtin，无审批）

```
用户: "深度调研一下方案 X 的可行性"

run 1
  model → create_job(kind=subagent, args={task: "深度调研方案 X..."})
  harness: 并发预算 OK → detached run（origin_job_id 标记）
          + job 落表（running）；tool result {job_id, submitted}
  model → "正在调研，完成后向你汇报"；run 1 结束

子代理 run（独立上下文；subagent_timeout=600s；抑制 message.completed）
  完成 → 摘要写入 job.result
  → run 终态事件 → 条件更新 job running→succeeded
  → 再入通道入队

run 2（投递）
  model 读摘要 → 组织 → message.completed → 用户收到调研结论
```

## 11. 测试计划

（pytest，风格对齐 tests/agent_core/ 现有用例；mock_internal 提供任务
API（submit/status + 用户 token 校验）作为首个 internal 接入方，panel
job router 转发之。）

**panel job router**（tests/control_plane/，镜像 test_mcp_router.py 形态）

- 鉴权：缺 bearer / 头不成对 → 401/400；
- resolve 失败（session 不存在/用户失活）→ 403 authorization_lost；
- vault gate：未绑定 → 403 authorization_required + bind_url；
  revoked → 403 authorization_lost；
- 转发：携带用户 vault token 调内部系统任务 API；内部系统 5xx →
  502/503；内部系统 401/403（token 失效/缺 scope）→ 403
  authorization_lost（让 run 走失权引导，而不是笼统 internal_error）；
- kinds 按用户过滤：只返回有权限系统的 kinds；
- 审计：submit/轮询各写一条 audit。

**job 状态机与幂等**（tests/agent_core/test_jobs.py）

- 重复完成信号（两次轮询同时看到 succeeded）→ 条件更新只入队一次；
- submitted→running→succeeded/failed 正常迁移；failed 落 error；
- 轮询 5xx/网络错误 → consecutive_errors++ 不判 failed；
  超 max_poll_duration → failed；
- cancel：external 停轮询 + cancelled；builtin = 取消 detached run。

**再入通道**

- 完成入队不受 queue_max 限制（用户消息队列占满仍可入队）；
- session 不存在 → job 标 completed + 记未投递，不入队、不抛错；
- 投递 run 的输入消息含 kind/job_id/result（失败含 error）。

**kind 发现**

- 未配置 job 注册表 → create_job enum 只含 builtin kind；
- panel kinds 不可达 → 降级（external kind 不进 enum），普通 run 不受
  影响；
- 模型 toolcall 已下线的 kind → error tool result。

**builtin subagent**

- detached run 不占 one-run-per-session 槽位（子代理运行中 session
  仍可接受用户消息入队）；
- 子代理 run 的 message.completed 不进 outbox；
- 超 max_concurrent_subagent_jobs → 排队不拒绝；
- 子代理上下文不含主 session 历史；子代理 run 内不提供
  delegate/create_job（深度 ≤1）；
- 重启恢复：running 的 subagent job → failed(interrupted)，不复跑，
  失败通知照常入队；external job → 恢复轮询。

**delegate 批**

- 同一消息多个 delegate（v1 顺序）→ 结果按 tool_call 顺序全部回填；
- 失败隔离：一个 delegate 失败，其余 tool result 正常；
- 子代理 usage 并入父 run RunUsage。

**协议端（panel job router + mock_internal + 集成）**

- panel 层一契约：GET /jobs/kinds / POST /jobs/submit /
  GET /jobs/status（§7.1）；mock_internal 任务 API（sleep N 秒后
  succeeded）+ 用户 token 校验；
- 端到端：create_job → panel 转发 → 轮询 → 完成 → 投递 run → outbox
  出现 message.completed。

## 12. 明确不做（v1）/ 演进路径

不做：webhook 入站（§7）、workflow kind 执行器、批处理投递（§6.5）、
cancel 通知内部系统、waiting 状态、job 重试策略（失败即终态，用户可重新
发起）、子代理 job 的持久化树/嵌套派生。

演进路径（均不破坏现有接口）：

1. **webhook**：完成信号多一条来源（panel 收 webhook → 鉴权 + 事件去重
   → 转内部完成迁移；**入站边缘是 panel 而非 agent_core**，agent_core
   仍零入站面），job 表、create_job、再入通道全不动；模型侧与存储侧对
   "完成信号从哪来"无感知；
2. **kind 发现缓存**：启动+定时+内存（§7.3，缓存 key 含用户维度），与
   MCP tools/list 共用；
3. **HITL 统一进 job**：审批 = kind=approval、status=waiting（§4.4）；
4. **workflow kind**：顶层走 job 机制，内部编排引擎独立实现；
5. **投递批处理**（§6.5）。

## 13. 对现有代码的影响清单（实现时）

| 位置 | 改动 |
|------|------|
| control_plane/jobs/（新） | panel job router：kind 注册表（描述符声明在 panel，沿用 tools/hr.py、oa.py 先例）+ 三端点（kinds/submit/status）+ resolve/vault gate/审计复用 + 用户 token 转发 handler |
| agent_core/db.py | SCHEMA 增 jobs 表（含 server 列，§7.3 属主 job 服务器）；runs 表增 origin_job_id 列（detached 子代理 run 标记） |
| agent_core/config.py | job 配置：jobs_servers_config（job 服务器注册表文件，与 MCP 注册表同构，§7.1）、jobs_refresh_interval、poll_interval、max_poll_duration、max_consecutive_errors；subagent_timeout、max_concurrent_subagent_jobs、max_concurrent_delegates（§2.2 批内并发上限）；profiles（§9.2，首发 worker，代码内注册表） |
| agent_core/run/loop.py | run_tools_loop 增内建 tool：create_job（kind enum = builtin 注册表 + §7.3 发现结果）、delegate（同步委派）；kinds 发现与 MCP 连接并行 |
| agent_core/job/（新） | JobManager worker、panel job client（kinds/submit/status，授权错误翻译同 MCP host）、builtin 执行器（§8.4）、再入通道 |
| agent_core/run/queue.py | RunManager.submit 暴露给 JobManager 做完成入队（绕过 queue_max 的入口）；detached run 不占 one-run-per-session 槽位；子代理 run 抑制 message.completed |
| mock_internal | 加任务 API（submit/status + 用户 token 校验，sleep 式模拟长任务）——首个 internal 接入方，只被 panel 调用 |
| docs/05、docs/07 | 回写：run 启动流程增 kinds 发现；tool 注册表增 create_job/delegate；control plane 增 job router |