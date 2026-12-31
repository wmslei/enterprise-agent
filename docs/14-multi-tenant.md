# 14 · 多租户：MCP/Jobs 按租户动态加载（计划，待 docs/13 完成后实施）

> 日期：2026-12-30 ｜ 状态：方案（**依赖 `docs/13` gateway-back 拆分先行落地**）｜ 关联：`07`（tool plane）、`10`（agent_core ↔ panel）、`12`（Jobs）、`13`（gateway-back 拆分）
>
> 核心变化：**MCP/Jobs 不再分 server，改为分租户**；agent_core 删除 server 注册表（`mcp_servers.json`/`jobs_servers.json`、ToolPlane/JobPlane、定时刷新），改为 env 单端点 + **每 run 动态加载**；panel 的工具/job kinds 从硬编码代码改为**配置驱动（分租户）**，按租户 + 用户权限返回工具列表并在调用时二次校验。

---

## 1. 现状 → 目标

| 现状 | 改后 |
|---|---|
| `config/mcp_servers.json` / `jobs_servers.json` 文件注册表；`ToolPlane`/`JobPlane` 启动加载 + 定时刷新（`MCP_REFRESH_INTERVAL`/`JOBS_REFRESH_INTERVAL`） | **删除**。agent_core 只剩 env：`MCP_URL`、`MCP_TOKEN`、`JOB_URL`、`JOB_TOKEN`、`JOB_WEBHOOK_SECRET` |
| 每 run `open_tool_plane` 并行打开所有 server，各自 `initialize` + `tools/list`（`agent_core/tools/router.py`） | 每 run 连唯一 panel 端点；`tools/list` 返回**该租户 + 该用户**可用的工具集 |
| panel 工具硬编码（`control_plane/mcp_server/tools/hr.py`、`oa.py`）；job kinds 硬编码（`control_plane/jobs/registry.py` 的 `JOB_KINDS`） | **配置驱动、分租户**（声明式为主 + code 插件兜底，见 §4） |
| 无租户概念 | 租户（tenant）是一等公民，贯穿 front → back → agent_core → panel |

> per-run 动态加载的成本几乎为零：agent_core 本来就是每 run 新建 MCP 连接并 `initialize` + `tools/list`（`agent_core/mcp/host.py`），只是 server 列表来源从文件换成 env 单端点。

---

## 2. 租户来源与透传链（已定）

**租户 = 渠道应用配置**：一个飞书 bot（gateway-front 的 adapter 配置）属于一家公司 = 一个租户。租户在**最上游**确定，不查存储：

```
adapter 配置（front，静态）
  → front 归一化消息时附 tenant_id
  → back 落库：agent_users.tenant_id / conversations.tenant_id
      （绑定时校验：内部系统账号必须属于该租户，防跨租户绑错）
  → back post_message 附 tenant_id → 进 run context_json
  → agent_core 调 panel 时附 header：X-Tenant-Id（与 X-Agent-User-Id 同构、同信任锚）
  → panel 按 tenant_id 解析工具/kind 配置，绝不自行反查租户
```

- 与 `docs/13` 的 `agent_user_id` 透传链完全同构，复用同一机制（context_json → header）。
- **建议**：docs/13 的 P0 顺手把 `tenant_id` 一并放进 `AgentMessageIn`/context/header（成本极低，省一次改造）；若不做，多租户阶段补一次同样的改造。

## 3. agent_core 侧改动

- 删除：`mcp/plane.py`（ToolPlane）、`jobs/plane.py`（JobPlane）、`mcp/config.py` 的文件加载、`MCP_SERVERS_CONFIG`/`JOBS_SERVERS_CONFIG`/refresh 相关 env 与定时任务。
- 新增 env：`MCP_URL`、`MCP_TOKEN`、`JOB_URL`、`JOB_TOKEN`、`JOB_WEBHOOK_SECRET`（单端点，即 panel）。
- `open_tool_plane`：单连接，`tools/list` 动态返回；模型侧工具命名从 `{server}_{tool}` 改为 **`{system}_{tool}`**（租户内唯一即可，跨租户天然隔离）。
- `discover_kinds`：每 run 调 `JOB_URL` 动态拉外部 kinds；**builtin subagent job 保留在 agent_core**，discover 结果 = builtin + 动态外部 kinds 合并。
- job 回调路由不变（correlation-id 机制已解决寻址，`docs/12`）；回调验签用单一 `JOB_WEBHOOK_SECRET`。
- **jobs 表 unique 键**：`(server, kind, out_job_id)` → **`(tenant_id, kind, out_job_id)`**。`server` 概念消失，由 `tenant_id`（submit 时从 run context 取）替代；`out_job_id` 源自各租户自己的外部系统（常为租户内自增 ID），跨租户必然撞号，租户作用域缺一不可。webhook 回调查找仍 `job_id` 优先、fallback 三元组（tenant 从行记录取，回调契约不变）；builtin 行继续 partial index 豁免。

## 4. panel 侧改动

### 4.1 配置驱动（已定：声明式为主 + code 插件兜底）

租户配置（建议 `config/tenants/<tenant_id>.json` 或库表）声明：

```jsonc
{
  "tenant_id": "acme",
  "systems": [
    { "name": "hr",  "base_url": "...", "auth": "...",
      "tools": [ { "name": "search_employees", "desc": "...", "args_schema": {...},
                   "risk": "read", "endpoint": "GET /hr/employees?query={query}" } ] },
    { "name": "oa",  "...": "..." }
  ],
  "job_kinds": [ { "kind": "video", "submit_path": "...", "args_schema": {...}, "mode": "webhook" } ],
  "acl": { "search_employees": ["*"], "create_approval": ["role:manager"] }
}
```

- **薄转发工具**（现状全部如此：`Tool → SystemHandler`）纯声明式即可覆盖：name/desc/args_schema/risk/endpoint 模板。
- **带编排逻辑的工具**（如 `get_employee_info` 需先查 external_uid 映射）声明式表达不了 → 配置里可引用**内置 code handler 名**兜底（保留现有 Python Tool 实现作为插件库）。

### 4.2 权限两层（调用时二次校验）

1. **租户 ACL**（配置声明）：该租户内哪些工具/kind 对谁可见（`*` / role / 用户列表）。
2. **vault 绑定门禁**（现有机制）：用户是否已授权该系统（`authorization_required` 流程不变）。

- `tools/list` / `discover_kinds`：按租户 + 两层过滤后返回。
- tool call / job submit：先按租户解析 name 存在性（不存在 → 拒绝，不泄露其他租户信息）→ ACL → vault → 执行。

### 4.3 数据隔离

- panel 业务表全部加 `tenant_id` 列：`identity_map_b`、`vault_tokens`/`vault_auth_states`、`oauth_states`、`pending_actions`/`pending_approvals`、`usage_records`（迁走后在 gateway-back，同样加）。
- gateway-back：`agent_users`/`conversations`/`channel_bindings` 加 `tenant_id`。
- 配额/用量按租户独立计算。

## 5. 安全重点

- 单端点服务所有租户后，**panel 的租户过滤 bug = 跨租户泄露**。测试必须覆盖：A 租户用户调 B 租户工具名/kind → 拒绝且报错不区分「不存在」与「无权」。
- `X-Tenant-Id` header 与 `X-Agent-User-Id` 同信任锚（agent_core + Bearer），不新增攻击面；租户归属的最终权威在 back 的落库数据，header 只是透传。
- 绑定时校验内部系统账号与租户匹配（§2），防止用户把 A 公司工号绑到 B 公司租户。

## 6. 实施顺序（依赖 docs/13）

1. **前置**：docs/13 P0–P4 完成（header 透传机制、back 落库 agent_users/conversations 就绪）。
2. T1：`tenant_id` 进 adapter 配置 + front 归一化 + back 落库 + post_message/context/header 透传（若 P0 已带则跳过）。**✅ 已完成**：
   - front：`Settings.feishu_tenant_id`/`chat_tenant_id`（env `FEISHU_TENANT_ID`/`CHAT_TENANT_ID`，默认 `default`）；归一化时从 adapter 盖章进 `InboundMessage.tenant_id`。
   - back：`agent_users`/`channel_bindings`/`binding_states` 三表加 `tenant_id` 列（含 `_migrate`）；租户在 state 铸造时固定，`ensure`/`confirm` 沿 state 落库；`find_or_create_by_emp_no` 跨租户守卫 → `409 tenant_mismatch`（§2 的用户级实现，账号-租户成员校验留 T4）。
   - agent_core：`AgentMessageIn.tenant_id` → run context（与 `agent_user_id` 同机制）→ `MCPConnection`/`JobClient` 的 `X-Tenant-Id` header；`SendContext` 加 `tenant_id` 使回复链路端到端携带。
   - 已知取舍：~~jobs poller 暂不带 tenant（jobs 表 T3 加列后补）~~（T3 已补：jobs 表 `tenant_id`，poll/webhook 回调整链携带）；detached run context 为空时 tenant=None。
3. T2：panel 租户配置化（systems/job_kinds 声明式 + code 插件引用），硬编码 `tools/hr.py`/`oa.py`/`registry.py` 迁移为配置。**✅ 已完成**：
   - `tenants` 表 + TenantStore（updated_at 缓存、validate-then-write upsert）；`default` 租户由内置定义播种（幂等，每次启动重校验）。
   - 声明式优先：thin forwarder 携带 endpoint 模板通用渲染；编排类工具经 PLUGINS code 插件库引用 Python handler。
   - `/mcp` 与 `/jobs/*` 按请求解析 `X-Tenant-Id`（缺省 = default）；未知租户/非法配置收敛为空面，过滤 bug 不会泄漏他租户工具（§5）。
   - `tools/list` 每条工具携带所属 system（T3 命名输入）。
4. T3：agent_core 删注册表/Plane，切 env 单端点；工具命名改 `mcp__{system}__{tool}`（见 §7 决策 4）；discover_kinds 合并 builtin。**✅ 已完成**：
   - agent_core：删 mcp/jobs 注册表与 Plane 层；env 单端点 `MCP_URL/MCP_TOKEN/JOB_URL/JOB_TOKEN`（空 URL 即禁用该面）；`JOB_WEBHOOK_SECRET` 有无派生 webhook/poll 模式；工具命名 `mcp__{system}__{tool}`（无 system tag 跳过 + warn；撞名跳过）。
   - jobs 表 `server` 列 → `tenant_id`（含 `_migrate`），唯一索引改 `(tenant_id, kind, out_job_id)`；poll/webhook 回调整链带 tenant。
   - panel：`/webhooks/jobs` 单端点单密钥（`JOBS_WEBHOOK_SECRET`）；discover_kinds 合并 builtin（裸名）。
5. T4：ACL + 调用时二次校验；panel 表加 `tenant_id`；配额按租户。**✅ 已完成**：
   - `tenants.acl_allows`：精确条目 > `"*"` 条目 > fail-closed；规则支持 `"*"` 与 `user:<agent_user_id>`，`role:` 规则 v1 无角色来源恒拒（fail-closed）。
   - `/mcp`：`tools/list` 按 ACL 过滤（denied 不可见）；`tools/call` 解析后二次校验，拒绝与"未知工具"响应同形（audit 内部区分 `acl_denied`/`unknown_tool`）。`/jobs/*`：kinds 按 ACL 过滤，submit/status 拒绝同形 `unknown job kind`。
   - panel 四表（`identity_map_b`/`vault_tokens`/`oauth_tickets`/`pending_actions`）加 `tenant_id`（含迁移）；mcp/jobs gate 的 `create_ticket` 带请求租户，OAuth 回调把 ticket 的租户写进 vault/mapping。取舍：`pending_actions`（审批卡）与 hub 主动通知（notify_reauth/notify_bind）、state 首绑的 ticket 无租户来源，落 `default`。
   - back：`usage_records` 加 `tenant_id`（record 从 `agent_users` 取权威租户，不信事件 payload）；`exceeded` 双重配额 = 按用户 `DAILY_TOKEN_QUOTA` + 按租户 `TENANT_DAILY_TOKEN_QUOTA_JSON`（back 本地 env，整租户日消耗）。
6. T5：跨租户隔离测试 + 全量回归。**✅ 已完成**：`tests/control_plane/test_tenant_acl.py`（acl_allows 单元 + tools/kinds 按用户过滤 + call/submit 同形拒绝 + ticket/vault/mapping 租户落库 + 双自定义租户互不可见）+ `tests/gateway_back/test_usage_tenant.py`（usage 租户归属 + 租户配额只影响本租户）；全量 428 passed。

> T2 与 T3 可并行（契约先行：先定 tools/list 返回形状与 header）。T1 是其余一切的前提。

## 7. 决策记录（2026-12-30）

1. **租户来源**：已定——渠道应用（adapter）配置即租户，最上游静态确定，不查存储。
2. **配置化边界**：已定——声明式配置为主 + code 插件兜底（编排型工具可引用内置 handler）。
3. **实施时机**：已定——**docs/13 gateway-back 拆分完成后**再做；透传机制（context → header）复用 P0 成果，建议 P0 顺手带 `tenant_id`。
4. **工具命名**：已定——保留 `mcp__` 前缀，即 `mcp__{system}__{tool}`（system 为内部业务系统名，如 `hr`/`oa`；示例 `mcp__hr__search_employees`）。
5. **租户配置存储**：已定——上库表（不用 JSON 文件）；表里预建一行默认租户（`tenant_id='default'`）。