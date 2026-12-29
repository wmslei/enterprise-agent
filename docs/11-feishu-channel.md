# 11. 飞书渠道（gateway/adapters/feishu）

第三个第三方渠道的首个实现：在 simple_chat 之后，验证 adapter 抽象
（docs/02 §2.2"adapter 只做协议转换"）能否不动核心地接入真实 IM。
设计依据 docs/architecture.md §5（以飞书为例）。

## 1. v1 范围

做：

- 私聊文本收发；群聊只处理 @bot 的消息（剥掉 mention 占位符后作为正文）；
- 确认卡片（ConfirmRequest → 交互卡片按钮；点击后 ActionResult → patch
  卡片为结果态）；
- 撤回（DeletedMessage → 撤回原消息）；
- 未绑定用户首条消息 → 既有 BindingFlow 绑定引导（channel=`feishu`，
  open_id 作为 channel_user_id 进映射 A）。

不做（后续）：富文本/图片消息、卡片流式更新、绑定引导做成卡片、
群聊多轮上下文区分的进一步打磨。

## 2. 平台侧配置（管理员一次）

1. 飞书开放平台建**自建应用**，记录 App ID / App Secret；
2. 开通权限：`im:message`（获取与发送单聊、群聊消息）；
3. 事件订阅：`im.message.receive_v1`（接收消息）与
   `p2.card.action.trigger`（卡片回传交互）；**订阅方式选"长连接"**
   ——无需公网 HTTPS 回调地址，开发/内网/生产皆可（architecture §5.2）；
4. 发布启用应用，员工在可用范围内即可搜到 bot。

## 3. 配置与启用

`.env`（gateway 读取）：

```
FEISHU_APP_ID=
FEISHU_APP_SECRET=
```

两项都配置时 gateway 启动即注册 `feishu` adapter 并建立长连接；
留空则完全不启用（simple_chat 不受影响）。

## 4. 实现要点（gateway/adapters/feishu/adapter.py）

- **长连接线程模型**：SDK 的 `ws.Client.start()` 自带 asyncio loop 且
  阻塞，放在守护线程里跑；事件处理器是同步回调，入站工作用
  `run_coroutine_threadsafe` 调度回 gateway 主 loop（`hub.on_inbound` /
  `hub.on_action`），adapter 自身不碰身份映射与路由。
- **入站规则**（`parse_inbound`，纯函数）：只处理 text；`sender_type !=
  "user"` 一律忽略（防 bot 消息回环）；群聊必须有 @bot mention 才处理，
  正文剥掉 `@_user_1` 类占位符；`conversation_ref` = chat_id（`oc_` 前缀
  → 出站用 chat_id 投递，否则用 open_id 私聊投递）。
- **卡片**（`build_confirm_card` / `build_result_card`，纯函数）：经典
  卡片 JSON；按钮 `value` 携带 `{channel, action_id, action_token,
  message_ref}`，飞书在 `p2.card.action.trigger` 里原样回传，
  `parse_card_action` 还原为 `ChannelAction`（点击者 open_id 取自
  operator，不信卡片内容——与 base.py 的约定一致）。
- **update 语义**：ActionResult → patch 卡片为结果态（状态色 header +
  文本，去掉按钮）；DeletedMessage → 撤回消息；TextMessage 更新无卡片
  可 patch，降级为追加发送。
- **失败语义**：飞书 API 返回非 success → `SendResult(ok=False)`，由
  router 记录 delivery failed（与其他渠道一致）。

## 5. 测试

- 单测（tests/gateway/test_feishu_adapter.py）：入站/卡片动作解析、
  mention 剥离、卡片构建与按钮 value 回环、send/update 对 fake SDK
  client 的请求形状、app 注册开关；
- 真机联调清单：私聊首条消息收到绑定链接 → 绑定后对话 → 触发审批卡片
  → 点击后卡片变结果态 → 群聊 @bot 提问、不 @ 不响应。