# 多系统支持与按需绑定设计（10-multi-system）

状态：**设计稿，待 review**。评审通过后按 §11 顺序实施，落地后把变更
回写 00/01/05/07/08 对应章节，本文归档为决策记录。

## 1. 背景与目标

schema 早已为多系统留位（`identity_map_b.system`、`vault_tokens` 主键
`(agent_user_id, system)`，docs/03 §3），但绑定流程、vault、MCP、内部
client 全部硬编码单系统（`SYSTEM = "internal"`，一组 OAuth 凭证）。

目标：

1. 控制面支持**多个外部业务系统**，每个系统独立的用户授权（OAuth）、
   独立的 token 保管、独立的账号映射；
2. mock_internal 逻辑拆分为 **OA**（审批/文档）与 **HR**（人员信息）两
   个系统，提供真实的多系统测试场景；
3. **按需绑定**：用户只在 agent 工具真正需要某系统数据、且尚无该系统
   有效授权时，才收到该系统的绑定引导（已确认的 UX 决策）；
4. 全部现有单系统流程（首次绑定、reauth、禁用级联）回归无损。
   **配置必须切换**：旧 env（`INTERNAL_API_URL`/`INTERNAL_PUBLIC_URL`/
   `OAUTH_CLIENT_ID`/`OAUTH_CLIENT_SECRET`/`OAUTH_SCOPES`/
   `K_INTERNAL_TO_HUB`）全部删除，不做兼容合成；未配置
   `OAUTH_SYSTEMS_JSON` 时服务启动失败（fail fast，§3）。

## 2. 术语与命名决策

- 外部系统一律称 **system**，不叫 service（"service" 在本仓库指四个微
  服务；schema/文档/代码已统一用 system）。
- 两个映射维持既有命名：**A 映射** = 渠道账号 ↔ agent_user（gateway
  侧 `conversations`）；**B 映射** = 系统账号 ↔ agent_user
  （控制面 `identity_map_b`）。本设计只动 B 映射侧。
- 系统 key 用短字符串：`oa`、`hr`。现有 `internal` 废弃，dev 库
  删库重建（§5，不做数据迁移）。

## 3. 系统注册与配置

**决策：env 配置，不做配置表。** 接入新系统是低频工程行为（需开发对
接、发放 OAuth client），非运行时运营行为；`client_secret` 不落 DB，
避免备份/导出/查询泄密。

新增 env `OAUTH_SYSTEMS_JSON`（JSON 数组）：

```json
[
  {"key": "oa", "display_name": "OA 系统",
   "api_url": "http://localhost:8001/oa",
   "public_url": "http://localhost:8001/oa",
   "client_id": "enterprise-agent-hub-oa", "client_secret": "...",
   "webhook_secret": "...",
   "scopes": "profile approvals:read approvals:write docs:read"},
  {"key": "hr", "display_name": "HR 系统",
   "api_url": "http://localhost:8001/hr",
   "public_url": "http://localhost:8001/hr",
   "client_id": "enterprise-agent-hub-hr", "client_secret": "...",
   "webhook_secret": "...",
   "scopes": "profile employees:read"}
]
```

解析为 `Settings.systems: dict[str, SystemConfig]`（key →
key/display_name/api_url/public_url/client_id/client_secret/
webhook_secret/scopes）。`api_url` 服务端调用地址、`public_url`
浏览器跳转地址（授权页），沿用现有语义：`public_url` 缺省时取
`api_url`（mock 单进程两者相同；真实部署可不同）。**两者都是完整
基址，含路径命名空间**（如 mock 的 `/{system}` 前缀）：代码只在
基址后拼业务 path（`/oauth/token`、`/api/me`…），不拼 `/{system}`
——前缀属于"系统在哪"的部署信息，真实系统可以是独立域名根路径。

OAuth 回调地址**全局唯一**（hub 级 env `OAUTH_REDIRECT_URI`，
默认 `{hub_public_url}/oauth/callback`），不进 SystemConfig：
所有系统的回调都打到同一端点，system 由 ticket 携带（§6），
无需按系统区分。

**配置必须切换（无兼容合成）**：旧 env
（`INTERNAL_API_URL`/`INTERNAL_PUBLIC_URL`/`OAUTH_CLIENT_ID`/
`OAUTH_CLIENT_SECRET`/`OAUTH_SCOPES`/`K_INTERNAL_TO_HUB`）与
Settings 上的单数命名字段（`internal_api_url`/`internal_public_url`/
`oauth_client_id`/`oauth_client_secret`/`oauth_scopes`/
`k_internal_to_hub`）**全部删除**；`OAUTH_SYSTEMS_JSON` 为唯一系统
配置来源，缺失或为空时服务启动失败（fail fast）。

新增 env `DEFAULT_BIND_SYSTEM`（默认 `hr`）：**首绑引导链接的默认
系统**——`/oauth/bind` 缺省 `system` 参数时取该值（显式参数优先）。
gateway 引导链接不带 system，由 hub 决定默认值（gateway 无需感知
系统概念）。取值必须在已配置系统集合内；未配置或不在集合内时回退
到唯一/首个系统。

`SystemConfig` 校验：key 非空、唯一、`[a-z0-9_]+`；display_name 用于
用户可见文案（绑定链接、提示语）。

## 4. mock_internal 拆分（逻辑拆，不物理拆）

**决策：一个进程承载两个逻辑系统**（路径前缀命名空间）。要验证的是
hub 侧多系统处理，与 mock 进程数无关；拆两进程维护量翻倍、验证覆盖
不增加。

### 4.1 端点命名空间

| 前缀 | 系统 | 端点 |
|---|---|---|
| `/oa/*` | OA（现有业务） | `/oa/oauth/authorize|token|revoke`、`/oa/api/me`、`/oa/approvals/*`、`/oa/documents/*`、`/oa/search`、`/oa/users/*` |
| `/hr/*` | HR（新增） | `/hr/oauth/authorize|token|revoke`、`/hr/api/me`、`/hr/employees/{uid}`、`/hr/employees?query=` |

旧无前缀路径**硬切**删除（dev 阶段，hub 配置同步更新；不做别名过渡）。
前缀是 mock 单进程模拟多系统的服务端命名空间，**由 hub 的
`api_url`/`public_url` 配置携带**（§3），control_plane 代码不拼前缀。
webhook 外发（`/webhooks/internal`）与 idempotency 机制不变。

### 4.2 用户目录：按系统分账号，uid 不要求相同

**不同系统的账号 uid 没有理由相同**（真实系统各自为政），mock 如实
建模：同一自然人在 OA、HR 各有一个账号，uid 不同。

- `users` 表加 `system`、`emp_no` 列，一行 = 一个系统账号（uid 全局
  唯一，形如 `oa_1001` / `hr_2001`）；登录/授权按系统选账号；
- `emp_no`（工号）模拟真实企业形态：**HR 入职时生成，同步到各系统**
  ——seed 为每个员工造两个系统的账号，uid 不同但 **emp_no 相同**；
  `hr_profiles(emp_no, position, hire_date)` 挂 HR 数据；
- **emp_no 是两系统公开的人员属性**：`/oa|hr/api/me` 都返回 emp_no
  （真实系统如飞书 employee_id、钉钉 job_number、SCIM
  enterpriseUser.employeeNumber 均如此），hub 用它做追加绑定的
  **身份核验锚点**（§5.1）；uid 仍不做跨系统比较。

### 4.3 OAuth 按系统注册

`oauth_clients` 表加 `system` 列，seed 两个 client（oa/hr 各一，不同
client_secret）。`auth_codes`/`tokens`/`sessions` 加 `system` 列；
`/oa|hr/oauth/token` 只签发/校验本系统 token；`/oa|hr/api/me` 返回
`{uid, name, emp_no, department, system}`。scopes 按系统校验（hr client 换不到
approvals scope）。

### 4.4 业务 API 权限

- OA：审批、文档、检索——沿用现有实现与 vault token 校验（scope）。
- HR：`GET /hr/employees/{uid}`（本人信息）、`GET /hr/employees?query=`
  （按姓名/部门搜索，top_k 同 search 风格）——校验 `employees:read`
  scope。
- 审批事件外发（approvals 状态变化 → event_outbox → hub webhook）只
  发生在 OA，现状不变。

## 5. 数据模型变更（control_plane）

| 表 | 变更 |
|---|---|
| `agent_users` | 加 `emp_no TEXT`（可空，工号）+ **部分唯一索引** `UNIQUE(emp_no) WHERE emp_no IS NOT NULL`——归并语义即"一个工号至多对应一个 agent_user"，由 DB 强制（NULL 不限：无工号账号可多行） |
| `bind_sessions` | **更名 `oauth_tickets`**（一次性 OAuth 授权流转记录，TTL + used_at 核销；与 `user_sessions`——agent_user↔对话 session 的持久映射——彻底区分，"session" 一词只保留对话语义）。主键 `oauth_state_hash` → `ticket_hash`；加 `system TEXT NOT NULL DEFAULT 'oa'`；`kind` 不变（bind/reauth）。service 方法同步：`create_bind_session`→`create_ticket` 等 |
| `identity_map_b` | 无结构变更 |
| `vault_tokens` | 无结构变更 |

**不做数据迁移**：现有数据不保留，dev 环境直接删库重建（各服务
sqlite 文件删除后按新 schema 重新建表、mock 重新 seed）。旧库中
`system='internal'` 的行随库一起消失，无需 `internal → oa` 数据
迁移，也无需去重逻辑。

gateway 侧（gateway/db.py）：`channel_bindings` 加部分唯一索引
`(channel, agent_user_id) WHERE status='active'`（建表即带，无
迁移去重）；`confirm()` 对"该 agent_user 在本渠道已有 active
绑定"返回 409（提示先解绑）。

### 5.1 归并规则：绑定上下文 + 工号核验，不靠 uid 相等

hub **没有**跨系统按 uid 识别"同一人"的机制（各系统 uid 空间互不相
干），也不应该有。同一人多系统的归并由绑定流程的上下文保证，工号
（emp_no）用于**核验**归并的确实是本人：

- **身份锚点是 B 映射，与渠道无关**：agent_user 由"授权了哪个内部系统
  账号"决定——`identity.ensure(system, uid)` 按 `(system, external_uid)`
  复用已有 agent_user。同一内部账号无论从几个渠道、经什么路径发起绑定，
  都落到同一个 agent_user——"同一用户"的判据就是是否对应到同一个
  agent_user；
- **A 映射是访问路由（跨渠道 N:1，渠道内双射）**：
  `channel_bindings(channel, channel_user_id) → agent_user`。唯一索引
  在 `(channel, channel_user_id)`（一个渠道账号同一时刻只绑一个
  agent_user，改绑不同身份 → 409 冲突）；**新增**
  `(channel, agent_user_id) WHERE status='active'` 唯一索引——一个
  agent_user 在一个渠道只挂一个渠道账号（对齐 `identity_map_b` 每系统
  双向唯一的模式；账号轮换需先解绑再绑）。跨渠道不受限：一个
  agent_user 可挂多个渠道绑定，绑定生效时通知该用户的全部渠道
  （现状 `_notify_other_channels`）。session 路由、配额、通知都以
  agent_user 为准，渠道只是入口；
- **首次绑定**（gateway 发起）：渠道 state 确认时经 `ensure` 复用或创建
  agent_user 并落 `(system, uid)` 映射。`ensure` 在 `(system, uid)` 未
  命中时**再按 emp_no 查**已有 agent_user：命中 → attach（复用该
  agent_user、插新映射，杜绝"新渠道首绑授权本人另一系统账号"造成
  一人两身份；唯一索引保证至多命中一行）；无命中 → 新建；
  `/api/me` 返回的 emp_no 写入 `agent_users.emp_no`（为空则留空）；
  写入撞唯一索引（并发绑定竞态）→ 重查并 attach，不再新建；
- **追加绑定**（按需触发，hub 发起）：ticket 创建时就带着当前
  用户的 agent_user_id（与 reauth 同构），回调成功后按序校验：
  1. **工号核验**——调新系统 `/api/me` 拿 emp_no，与 agent_user 比对：
     - `agent_users.emp_no` 为空且新系统返回 emp_no → **采纳**，写入；
       若该 emp_no 已被**别的** agent_user 持有（唯一索引会拦）→
       不采纳、保持为空并记日志（无法证明是同一人）；
     - 两者**一致** → **核验通过**；
     - 两者**不一致** → **拒绝**（`identity_conflict`，"工号不匹配，
       疑似绑定了他人账号"），防冒绑；
     - 新系统**不返回** emp_no（老系统/外包账号无工号）→ 回退绑定
       上下文信任，记录日志（v1 不做人工审核）；
  2. **账号冲突检查**——查 `(system, external_uid)` 是否已映射到
     **别的** agent_user——是则拒绝（"该账号已绑定到其他用户"）；
  3. 两关都过 → 插 `(system, uid)` 映射 + 存 vault，不新建 agent_user。
- **reauth 校验不变**：同一 `(system, uid)` 必须复现（现状 `uid_mismatch`
  检查），因为 reauth 是对已有映射续期，有锚点可比。

推论：两系统 uid 相同还是不同，hub 行为完全一致——uid 只是该系统内
的账号标识，B 映射的本质是"agent_user 调用某系统 API 的凭证"，不是
身份同一性证明；身份同一性由绑定上下文（谁发起的追加）+ 工号核验
（是不是本人）共同保证。

## 6. 绑定流程系统化（control_plane/identity）

### 6.1 入口

- `/oauth/bind?state=<gateway_state>`：gateway 发起的首绑，`system`
  可选，缺省取 env `DEFAULT_BIND_SYSTEM`（默认 `hr`，§3），显式参数
  优先。
- `/oauth/bind?ticket=<ticket>&system=X`：hub 发起的**追加系统绑定**
  （按需触发用，§7），ticket 即预创建的 `oauth_tickets` 行（与
  reauth 的 ticket 同构）。state 与 ticket 互斥，同时给则拒绝。
- `/oauth/reauth?ticket=`：不变；reauth ticket 自带 system，链接里
  不再需要 system 参数。

### 6.2 跳转与回调

- `_redirect_to_system(hub, system, ...)`：按 SystemConfig 跳
  `{public_url}/oauth/authorize`（public_url 已含命名空间前缀，§3）；
  nonce cookie 机制不变
  （path=/oauth，单 cookie 足够——nonce 与 ticket 通过 state/
  ticket 绑定）。
- `/oauth/callback`：consume_ticket 后从 ticket 行取 system，
  用该系统的 OAuthClient 换 token、调该系统的 `/api/me`。其余校验
  （status=active、reauth 时 uid 一致）不变。
- `_finish_bind` 按 ticket 的来源分两路（§5.1）：
  - ticket 带 `agent_user_id`（hub 发起的追加绑定）→ **attach**：
    先做工号核验、再过 `(system, uid)` 账号冲突检查（§5.1 顺序），
    通过后插 `(system, uid)` 映射 + 存 vault，不新建 agent_user；
  - ticket 不带 `agent_user_id`（gateway 发起的首绑）→ `identity.ensure(system, uid,
    name)`：先按 `(system, uid)` 查（现状逻辑），未命中再按 emp_no
    归并（§5.1），emp_no 写入 `agent_users.emp_no`。
  `agent_users.display_name` 仅首绑创建时写入，追加绑定不覆盖（各系统
  叫法可能不同）。gateway `confirm_binding` payload 增加 `system` 字段
  （gateway 存入 conversation metadata，仅记录用途）。

### 6.3 vault / internal client / MCP 按系统化

- `Vault`：所有方法加 system 参数（`status(uid, system)`、`store`、
  `revoke`、`refresh`…）；刷新锁 key 从 uid 改为 `(uid, system)`。
- `OAuthClient`：每系统一实例（`dict[system, OAuthClient]`）。
- `InternalClient.for_user(uid, system)`：返回绑定该系统的
  UserInternal；token 取 `vault.get(uid, system)`。
  各系统的业务端点不放在通用 `SystemHandler` 上，而是按系统子类化
  （`systems/oa.py` 的 `OaSystemHandler`、`systems/hr.py` 的
  `HrSystemHandler`），`SystemClient.for_user` 按配置 key 分发；
  新增系统只需新增一个子类模块。
- `IdentityService`：`external_uid(uid, system)`、`by_external_uid`
  不变语义加 system；`should_notify` 的 kind 增加
  `bind_required_<system>`（notices 限流按系统隔离）。

## 7. 按需绑定触发（核心新流程）

**复刻既有"授权失效"模式**（-32001 → run.authorization_lost →
notify_reauth 发卡），保证确定性、无模型参与：

```
agent 调工具(需 system=X)
  → hub MCP router: resolve(user) 通过（身份 active）
  → vault.status(uid, X) 检查：
      active            → 正常执行（过期先刷新，现状逻辑）
      无行/pending_bind → 返回 -32002 authorization_required
                           {system, bind_url}
      revoked           → 维持 -32001 AuthorizationLost（reauth 链路）
  → agent host.py: MCPAuthorizationRequired（gate data 原样持有，不解析字段）
  → queue.py: run 以新终态事件 run.authorization_required 结束
              payload {panel_data, context, usage}（无模型反馈，同 authorization_lost）
  → hub consumer: notify_bind(uid, system)
      创建 ticket（kind=bind, system, hub 发起）
      notices 限流 kind=bind_required_<system>
      回复："使用 HR 系统还需要一次授权，请点击链接完成：{bind_url}"
  → 用户点链接完成绑定 → 下一条消息重试即可
```

要点：

- `-32002` 与 `-32001` 的区分：**revoked = 曾有授权，走 reauth**；
  **从未绑过该系统，走新绑**。用户禁用时 `on_disabled` 的 revoke 级
  联不变（届时 identity.status 门禁先生效）。
- `bind_url` 由 hub 在 -32002 响应中给出（含 ticket），agent 不拼 URL。
- run 终止语义与 authorization_lost 完全一致：不向模型回喂、不计
  模型重试；usage 照常随终态事件上报（§12.4 台账不变）。
- 同一次 run 里后续工具调用自然消失（run 已终止）；用户绑定后重发
  消息即恢复。不做"绑定完成自动重放原 run"（v1 不做，§12）。
- **绑定/重新授权流程失败时清除对应 notices 记录**（bind 失败清
  `bind_required_<system>`，reauth 失败清 `reauth`）：用户手里没有
  有效链接，不应被 notice_interval 锁死静默期；下一次触发立即重发。
  典型场景：工号不匹配（拿别人账号授权）后用户再问业务问题。

## 8. MCP 工具与系统声明（control_plane/mcp_server）

- 工具注册元数据加 `system` 字段：现有全部工具（search_docs、
  get_doc、审批系列）声明 `oa`；新增 HR 工具声明 `hr`。
- router 分发前校验 `vault.status(uid, tool.system)`，按 §7 分派
  -32001/-32002/放行。
- 新增 HR 工具（agent 侧工具注册经 hub MCP，agent_core 无改动）：
  - `get_employee_info`：本人 HR 信息（职务、入职日期、部门）；
  - `search_employees`：按姓名/部门搜同事，返回 uid/姓名/部门/职务。
- resolver 的 user 级门禁（identity.status）不变；**vault 检查从
  resolve 移到工具分发处**（resolve 不再查单一系统的 vault）。
- 系统 key 常量收敛：业务代码（审批 service、工具模块的 handler 与
  注册元数据）不再散布 `"oa"`/`"hr"` 字面量，统一引用
  `control_plane/systems/keys.py` 的 `SYSTEM_OA`/`SYSTEM_HR`（仅剩
  SYSTEM_EVENTS（common/models.py）、config 默认值与 mock fixture
  保持字面量）。control_plane 启动时校验工具声明的系统都在
  OAUTH_SYSTEMS_JSON 注册，缺失即 fail-fast（ValueError），
  不再等到调用时才报迷惑的绑定提示。

### 8.1 工具模块组织（不同系统的工具不混在同一文件）

`tools.py` 拆为包，按系统分模块：

```
control_plane/mcp_server/
  tools/
    __init__.py  # build_tools()：聚合各系统模块的注册表
    base.py      # Tool dataclass（含 system 字段）、CallRequest、共享 arg models（NoArgs 等）
    oa.py        # 现有 9 个工具（search_docs/get_doc/审批系列）+ 各自的 arg models/handlers
    hr.py        # get_employee_info / search_employees + arg models/handlers
  resolve.py     # 仅 user 级门禁（identity.status），不查 vault
  router.py      # vault.status(uid, tool.system) 校验 + 分发
```

- 每个系统模块声明 `TOOLS: list[Tool]` 注册表（每个 Tool 带
  `system="oa"` / `system="hr"`）；`build_tools()` 聚合。接入新系统
  = 新增一个模块 + 注册表加一行。
- 对 agent 侧契约不变：工具名/description/arg schema 原样迁移，
  只动文件组织与注册元数据。

### 8.2 命名清理（control_plane 内不保留业务系统语义的 "internal"）

原则：**所有按系统的数据与调用一律走 `Settings.systems[key]` /
显式 system 参数，control_plane 代码中不再出现隐含"只有一个系统"
的 internal 命名**。仅两处保留：mock_internal 服务/进程名
（§4：逻辑拆分不物理拆）；`errors.InternalError`（通用 5xx 错误
类目，与业务系统无关）。

| 现状 | 处理 |
|---|---|
| `identity/vault.py: SYSTEM = "internal"` | 删除常量，system 一律作参数传入（SystemConfig 的 key）；旧库删库重建，无 `"internal"` 存量数据（§5） |
| `bind_sessions` 表 | 更名 `oauth_tickets`（一次性授权流转记录，与 `user_sessions` 对话会话区分；§5）；`create_bind_session`→`create_ticket`、`consume_bind_session`→`consume_ticket`、`bind_session_ttl`→`ticket_ttl` |
| `internal/` 包（`InternalClient`/`OAuthClient`） | 更名 `systems/` 包；`SystemClient` 按 SystemConfig + vault 构造、携带 system；`OAuthClient` 同样按系统 |
| `hub.internal` 及全部调用点 `hub.internal.for_user(uid)` | `hub.systems`；调用点改 `hub.systems.for_user(uid, system)`——工具 handler 显式传自身 `tool.system`（与 §8.1 注册表一致，OA 工具传 `"oa"`） |
| `bind_oauth._redirect_to_internal`（读 `internal_public_url`） | 按 system 跳转，读 `systems[key].public_url` |
| `Settings.internal_api_url / internal_public_url` 等单数字段 | **全部删除**（§3：无兼容合成）；系统配置唯一来源为 `Settings.systems[key]` |
| webhook 链路：`/webhooks/internal`、`k_internal_to_hub`（env `K_INTERNAL_TO_HUB`）、`INTERNAL_EVENTS`（common）、audit `internal_event.ignored`、`source="internal"` | 按系统拆分，见 §8.3 |

### 8.3 Webhook 按系统拆分

**必须拆的实质原因**（不只是命名）：事件 Envelope 没有 system
字段，payload 里是裸 uid（`applicant_uid`/`approver_uid`/`uid`），
而 `by_external_uid` 的反查是 `WHERE system=? AND external_uid=?`
——多系统后收到 `uid="1001"` 无法判定属于哪个系统，会串人。
事件必须能确定来源系统。

方案：**动态路由 + 每系统独立密钥**（优于两个静态端点）：

- 端点 `/webhooks/systems/{system}`：校验 system 在已配置集合内
  （否则 404）；`source` 记为该系统 key，audit 事件名
  `system_event.ignored`。
- `SystemConfig` 加 `webhook_secret` 字段：各系统用自己的密钥
  HMAC 签名，泄密半径按系统隔离（旧 env `K_INTERNAL_TO_HUB`
  删除，无兼容读取，§3）。
- 事件类型注册表按系统拆分（common）：`SYSTEM_EVENTS:
  dict[str, dict[str, type]]`——`oa`: approval.created/changed、
  user.disabled；`hr`: v1 为空（HR 工具只读查询，无事件源），
  结构预留。
- `identity.by_external_uid(uid)` → `by_external_uid(system, uid)`，
  所有调用点（webhook 处理、绑定流程）显式传 system。
- mock 侧：同一进程按系统分别签名发送（成本极低）；配置项
  `internal_webhook`/`k_internal_to_hub` 对应更名为每系统
  webhook_secret（mock 从自身系统配置读取）。

## 9. 各服务改动清单

| 服务 | 改动 |
|---|---|
| mock_internal | 路径前缀拆分、users 加 system/emp_no、oauth_clients/tokens 等加 system、hr_profiles、HR API、/api/me 返回 emp_no、seed 更新（同工号不同 uid）；webhook 按系统签名发送（§8.3） |
| control_plane | SystemConfig（含 api_url/public_url/webhook_secret）+ 解析（**无兼容合成**，旧 env 与单数字段全删、缺失即启动失败；`oauth_redirect_uri` 保留为 hub 级全局配置）+ DEFAULT_BIND_SYSTEM；agent_users 加 emp_no + 唯一索引；vault/identity/systems client/OAuthClient 按系统；bind 流程 system 化 + 工号核验；-32002；notify_bind；notices kind；tools/ 按系统拆模块（§8.1）；命名清理（§8.2：删 vault.SYSTEM、internal/→systems/、hub.systems）；webhook 按系统拆分（§8.3）；HR 工具（dev 库删库重建，无数据迁移） |
| agent_core | host.py 识别 -32002；queue.py 新终态事件 run.authorization_required（payload 带 panel_data，原样中转不解析）；事件文案表加一项 |
| gateway | confirm_binding 接收并记录 system（conversation metadata）；channel_bindings 加 (channel, agent_user_id) active 唯一索引 + confirm 409 |
| common | models.py：AgentEvent 类型表加 run.authorization_required；事件注册表按系统拆分 `SYSTEM_EVENTS`（§8.3）；contracts（docs/00）同步 |

## 10. 测试计划

- **mock**：oa/hr 两套 OAuth 互不通用（oa client 换 hr token 失败）；
  scope 校验；/hr/employees 本人/搜索；同一 emp_no 在两系统账号 uid
  不同、/api/me 各返回本系统 uid + 相同 emp_no。
- **hub 绑定**：state 首绑带 system；ticket 追加绑定；reauth 按
  session 的 system 走；**跨系统归并（两系统 uid 不同、emp_no 相同 →
  经绑定上下文 attach 到同一 agent_user、两条映射、两行 vault）**；
  工号核验四分支（一致通过/为空采纳/不一致拒绝/无工号回退信任）；
  uid 冲突拒绝（`(system, uid)` 已映射到其他 agent_user）；
  display_name 不覆盖；首绑 emp_no 写入 agent_users；
  **首绑 emp_no 归并**（`(system,uid)` 未命中但 emp_no 唯一命中已有
  agent_user → attach 不新建）。
- **gateway 绑定**：同渠道第二个账号绑同一 agent_user → 409。
- **按需触发**：无 hr 授权调 HR 工具 → -32002 → run.authorization_required
  → 收到含链接消息（二次触发被 notices 限流）；绑定后重试成功；
  revoked → 仍走 -32001 reauth。
- **emp_no 唯一索引**：向已有工号的 agent_user 再写入相同工号 →
  唯一索引拦截；首绑写入撞索引 → 重查 attach 不新建；采纳分支中
  工号已被他人持有 → 不采纳、保持为空。
- **webhook 按系统**（§8.3）：`/webhooks/systems/{system}` 未配置
  系统 → 404；用 oa 密钥签名的请求发往 hr 路径 → 验签失败；
  uid 反查按 `(system, uid)`（两系统同 uid 字符串不串人）。
- **默认绑定系统**：首绑缺省 system → 取 DEFAULT_BIND_SYSTEM（默认
  hr）；遗留单系统（仅 oa）模式回退 oa；显式 system 参数优先。
- **配置切换**：无 OAUTH_SYSTEMS_JSON → 启动失败（fail fast）；
  现有测试的 hub 配置改为显式构造 SystemConfig（harness 提供）。
- **回归**：全量现有 271 用例 + 新增用例；dev 环境手工走一遍
  OA 聊天 → HR 查询 → 按需绑定 → 再查询。

## 11. 实施顺序（每步独立可测）

1. mock_internal 拆分（§4）+ mock 测试；
2. hub 配置层：SystemConfig + 解析（无兼容合成）+ schema 重建（§3/§5）；
3. hub 按系统化：vault/identity/internal client/callback（§6）+
   命名清理（§8.2）；
4. tools/ 按系统拆模块（§8.1，纯重组、契约不变，现有工具测试直接
   回归）；
5. 按需触发：-32002 + notify_bind + agent 事件（§7/§8/§9 agent 部分）；
6. HR 工具 + 端到端联调（dev 环境）；
7. 文档回写（00/01/05/07/08）+ 全量测试。

## 12. 明确不做（v1）

- 系统配置表/运行时注册（env 为准，§3）；
- **无锚点账号的机器核验**：有工号时追加绑定做工号核验（§5.1），但
  无工号账号（老系统/外包）仍依赖 OAuth 授权页用户自选账号 + 人工
  信任，v1 不做人工审核流；
- 绑定完成自动重放被终止的 run；
- 按系统维度的配额/台账（usage_records 仍按 agent_user 聚合）；
- A 映射（渠道绑定）按系统区分——渠道与内部系统授权正交；
- mock 双进程部署。
## 13. 实施偏差记录（实现完成后回写）

实现与本文的差异，均为落地时的必要调整：

1. **gateway 记录 system 的方式**：§9 写"confirm_binding 接收并记录
   system（conversation metadata）"。实现为：`channel_bindings` 新增
   `system` 列（绑定的事实来源），首条消息进入时由 gateway 把
   `bound_system` 合并进 conversation metadata（`gateway/inbound.py`，
   `setdefault` 不覆盖已有值）。metadata 仅作透传快照，不可单独作为
   依据。
2. **run.authorization_required 的 payload**：§7 写 `{system,
   display_name}`。实现 payload 为 `{system, context, usage}`——
   display_name 由 hub 在 `notify_bind` 时从 `settings.systems` 解析，
   agent 侧不复制展示名。
3. **reauth 限流粒度**：`notify_reauth(uid, system)` 按系统发卡，但
   notices 限流 kind 仍为 `"reauth"`（每用户一个），未按系统拆分；
   `bind_required_<system>` 按 §7 实现。
4. **-32002 的 ticket 生命周期**：每次被门禁拦截的工具调用都新建
   ticket（run 随即终止，不存在同 run 复用场景）。
5. **测试环境默认系统**：tests/harness 与 tests/control_plane fixtures
   设 `default_bind_system="oa"`（现有用例以 OA 为主）；生产默认仍为
   `hr`。HR 默认/按需绑定由 C-38 专项用例覆盖。
6. **demo LLM**：`agent_core/llm/mock.py` 的 demo_handler 增加
   `查员工…` 关键词规则（调 search_employees），供无 key 演示与 e2e
   使用。
7. **api_url/public_url 为完整基址**：初版实现由代码拼
   `{api_url}/{system}/{业务 path}`；后改为命名空间前缀（mock 的
   `/{system}`）进配置基址，代码只拼业务 path——前缀属部署信息，
   真实系统可为独立域名根路径。§3/§4.1/§6.2 已按此更新，
   `.env.example`/测试 fixtures 同步。
