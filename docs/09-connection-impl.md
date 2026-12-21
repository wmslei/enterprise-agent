# 09 · Connection 实现文档（v1 改造）

> 对应 [05-target-architecture.md](05-target-architecture.md) §4.2 与
> [06-implementation-plan.md](06-implementation-plan.md) Phase C
> （connection 退化为纯渠道网关）。包名 `connection` 不变，端口 8002。
> 整理日期：2026-12-21。

---

## 1. v1 定位

**纯渠道网关**：渠道身份（open_id↔agent_user 映射 A）、入站归一化
（限流/去重/绑定引导）、出站投递（send/update）、卡片动作回调。
**不再认识 agent_core**——所有上下游流量改指控制面（hub）。

与现状的唯一结构变化是"对端改名"：core → hub；外加两处行为变更
（绑定链接指向、转发失败兜底）。

## 2. 保留不动

| 组件 | 说明 |
|---|---|
| `channel_bindings`、`binding_states`、`bind_throttle`、`conversations`、`inbound_dedupe` | 映射 A 与本地引导全部保留（05 §4.2：不经控制面，避免每条消息多一跳） |
| `Inbound`（inbound.py） | 限流、去重、映射 A 查询、未绑定引导——逻辑不变，仅下游 enqueue 目标改名 |
| `Router`（router.py） | 出站 send/update、渠道选择、message_refs/deliveries——不变 |
| `adapters/simple_chat` | v1 唯一 adapter；Web 客户端（clients/web）继续同源挂载 |
| `message_refs` / `message_deliveries` / `outbound_log` | 不变 |

## 3. 变更一：core_outbox → hub_outbox

`connection/core_client.py` 改名 `hub_client.py`（CoreOutbox → HubOutbox）：

- 投递目标：`POST {HUB_API_URL}/webhooks/connection`，HMAC
  `K_CONN_TO_HUB`；
- 事件与信封**不变**：`message.received` / `action.invoked` /
  `binding.removed`（common/models.py 现有模型直接复用，字段零改动）；
- 重试语义不变：per-agent_user 严格 FIFO、BACKOFF、最多 8 次；
- **新增兜底（05 §4.2）**：重试耗尽标 dead 时，经 adapter 直接给用户
  发"服务暂时不可用，请稍后再试"（限流：同一用户 10 分钟内最多一条，
  复用 bind_throttle 风格的窗口表或内存限流），不静默丢消息。

配置变更：`CORE_API_URL`/`K_CORE_TO_CONN`/`CORE_PUBLIC_URL` →
`HUB_API_URL`/`K_CONN_TO_HUB`/`HUB_PUBLIC_URL`。

## 4. 变更二：绑定流对端切换

`binding_flow.py`：

- 未绑定引导链接从 `{CORE_PUBLIC_URL}/oauth/bind?state=` 改为
  `{HUB_PUBLIC_URL}/oauth/bind?state=`——OAuth 全流程（authorize、
  callback、vault）归控制面（05 §4.2）；
- state 的生成/哈希/限流/链接复用逻辑不变（connection 仍是绑定引导的
  发起方与限流方）；
- **confirm 接口保留在 connection**：`POST /internal/confirm`
  （`BindingConfirmRequest` 形态不变，HMAC 验签密钥换为
  `K_CONN_TO_HUB` 对应的反向密钥或独立 `K_HUB_TO_CONN`——按 05 §5.3
  每方向独立密钥原则，新增 `K_HUB_TO_CONN`，控制面调 connection 用）；
  调用方从 agent_core 变为控制面；
- 解绑（unbind）同理：调用方变控制面。

## 5. 入站链路变化（示意）

```
用户消息 → adapter → Inbound（限流/去重/映射A/引导，不变）
        → hub_outbox.enqueue(agent_user_id, "message.received", ...)   # 原 core_outbox
        → POST hub /webhooks/connection（HMAC）
        → 控制面快速路径校验 + POST agent（控制面职责，见 08 §4.2）

agent 回复/卡片 → 控制面 consumers → POST connection /messages（不变）
用户点卡 → adapter 回调 → action.invoked → hub_outbox → 控制面（原 core）
```

## 6. 配置汇总（config.py）

| 项 | 变更 |
|---|---|
| `hub_api_url` | 新增（原 core_api_url 改值 8003） |
| `hub_public_url` | 新增（绑定链接用） |
| `k_conn_to_hub` | 新增（出站 HMAC） |
| `k_hub_to_conn` | 新增（验控制面调 confirm/unbind/messages 的方向密钥） |
| `core_*`、`k_core_to_conn` | 删除 |
| 其余（限流参数、chat_max_text、chat_static_dir 等） | 不变 |

## 7. 测试要点（tests/connection 改造）

- hub_outbox：dead 兜底文案 + 限流断言；
- 绑定流：链接指向 hub；confirm 用新密钥验签通过/拒绝；
- 回归：限流、去重、映射 A、出站渠道选择、Web 客户端全链路
  （e2e 中 connection↔hub 用 stub）。

## 8. 迁移顺序（配合 06 的 Phase）

1. Phase A：hub_client 目标切换可与控制面骨架同步上（灰度开关
   `HUB_MODE=old|new`，old = 原 core 路径）；
2. Phase C：删除 core 路径代码与配置，`HUB_MODE` 开关退役；
3. Web 客户端与 simple_chat 页面全程零改动。