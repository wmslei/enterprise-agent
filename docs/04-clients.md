# 04 · 客户端（CLI 与 Web）

> 前置阅读：`02-gateway.md` §9（simple_chat 协议）、`00-contracts.md` §4（`Message`）。
> 两个客户端只是 simple_chat adapter 的"皮肤"：**只和 adapter 通信，不知道核心与内部系统的存在**。

## 1. 职责与边界

| 做 | 不做 |
|----|------|
| 注册/登录渠道账号（与内部账号无关） | 不接触内部系统令牌、不发起 OAuth（绑定链接由核心经 adapter 发来，作为文本消息展示） |
| 通过 WS 收发消息、渲染 `Message` | 不判断点击者是否有权处理确认（核心的职责） |
| 断线重连与补发 | 不做业务逻辑、不缓存审批数据 |
| 把 `confirm_request` 渲染成按钮/提示 | 不解释消息里的标记或链接 |

## 2. 共享协议行为（两端一致）

### 2.1 连接生命周期

1. 登录得到 `token`（`POST /chat/login`），保存在本地（CLI：`~/.enterprise-agent/cli.json`，权限 0600；Web：`localStorage`）。登出：先调 `POST /chat/logout` 使服务端会话失效（尽力而为），再清本地令牌；CLI 为 `--logout`
2. 连 `WS /chat/ws`，5 秒内发 `hello{token, last_seen_id}`
3. 收到 `ready{bound}`：`bound=false` 时界面提示"首次使用请发任意消息，机器人会给你绑定链接"
4. 心跳每 30 秒 `ping`；60 秒收不到任何帧视为断线
5. 断线重连：指数退避 `1s→2s→4s→…→30s` 封顶，成功后带最新 `last_seen_id`
6. 收到 `error(unauthorized)`：清除本地 token，回登录

### 2.2 本地状态

- `last_seen_id`：已处理的最大出站消息 id，**每处理完一条再推进**
- 按 `id` 去重：补发与实时可能重叠，已展示的 id 直接丢弃
- `message_ref → 消息视图` 的映射：用于 `update` 帧原地替换
- 待确认的用户消息：`client_msg_id → 本地占位`，收到 `ack` 后标记"已送达"；重连后未 ack 的消息**不自动重发**，标记"发送失败，点击重试"（避免重复触发 agent）

### 2.3 发送

- `client_msg_id` 为客户端生成的 UUID，仅用于匹配 `ack`
- 超过 16 KB 在本地拦截，不发出
- 发送中连接断开：占位标记失败，不排队

### 2.4 渲染 `Message`

| type | 渲染 |
|------|------|
| `text` | 纯文本。绑定链接（`http(s)://`）可点击，其余不做 markdown/HTML 解释 |
| `confirm_request` | 标题、摘要、`details` 键值表、`actions` 按钮；有 `expires_at` 时显示剩余时间 |
| `action_result` | 通过 `update` 帧替换原 `confirm_request`：按钮消失，显示结果文本与状态 |
| `deleted` | 通过 `update` 帧撤回原消息（simple_chat 对应 `message_deleted` 帧）：客户端将该消息从列表中移除 |

不可信内容规则（00 文档 §4.2）：`title`、`summary`、`details[].value` 一律按纯文本，Web 端用文本节点，**禁止 `innerHTML` / `dangerouslySetInnerHTML`**；CLI 端过滤控制字符与 ANSI 转义序列（`\x1b` 及 C0 控制字符，保留换行和制表符），防止终端注入。

### 2.5 点击确认

- 点击发 `action{message_ref, action_token, action_id}`，点击后**立刻禁用该卡片全部按钮**，避免重复点击
- 之后等待 `update` 帧：成功/失败/过期都由它给出最终状态
- 超时（15 秒无 `update`）：恢复按钮并提示"未收到结果，可再试一次"；重复点击由核心幂等处理
- 客户端不判断 `expires_at` 是否已过：只做倒计时展示，过期与否以核心为准

## 3. CLI 客户端

### 3.1 形态

`clients/cli/`，用 `httpx` + `websockets`，逐行交互（不做全屏 TUI，避免引入额外依赖）。

```
uv run python -m clients.cli --server http://localhost:8002
```

| 参数/环境变量 | 说明 |
|---|---|
| `--server` / `CHAT_SERVER` | adapter 地址，默认 `http://localhost:8002` |
| `--user` | 渠道账号，缺省时交互式询问 |
| `--logout` | 删除本地 token 后退出 |

### 3.2 交互

- 首次：询问"登录/注册" → 输入账号和密码（`getpass`，不回显）
- 进入会话后：每行输入作为一条用户消息；收到的消息异步打印，不打乱正在输入的行（使用 `asyncio` 读 stdin，打印前先换行并重绘提示符 `> `）
- 本地命令（以 `:` 开头，避免与服务端 `/` 命令冲突）：

| 命令 | 作用 |
|---|---|
| `:quit` | 退出 |
| `:help` | 显示本地命令帮助 |
| `:history [n]` | 拉取最近 n 条（`GET /chat/history`） |
| `:y` / `:n` | 对**最近一张未处理**的确认卡片选择第 1 / 第 2 个按钮 |
| `:a <序号>` | 对最近一张卡片选择第 N 个按钮（按钮多于 2 个时使用） |
| `:logout` | 退出登录：调 `POST /chat/logout` 使服务端会话失效并删除本地 token，然后退出 |

服务端命令（如 `/unbind`、`/stop`）原样当普通消息发出。

### 3.3 确认卡片渲染

```
┌ 审批：王五的采购申请 ──────────────
│ 超预算 12%，金额 ¥45,000
│ 申请人：王五（采购部）
│ 金额：¥45,000
│ 剩余 28 分钟
│ [1] 同意   [2] 拒绝
└ 输入 :y 同意 / :n 拒绝（或 :a <序号>）
```

- 同时有多张未处理卡片时，`:y` / `:n` 只作用于**最近一张**，并在执行前回显"将对「审批：王五的采购申请」执行：同意"，避免误点旧卡片；多于一张时回显未处理数量
- 有 `style=danger` 的按钮，二次确认一次（`确认拒绝? [y/N]`）；`primary` 不二次确认（核心侧已有确认卡片这一层）

## 4. Web 客户端

### 4.1 技术与结构

React + Vite + TypeScript，`clients/web/`。不引入状态管理库与 UI 库。

```
clients/web/
  index.html
  vite.config.ts            # dev 代理：/chat → http://localhost:8002（含 ws）
  src/
    main.tsx
    App.tsx                 # 登录态切换
    api.ts                  # register / login / history
    ws.ts                   # 连接、重连、心跳、帧收发（与 UI 无关，可单测）
    store.ts                # 消息列表 reducer：去重、update 替换、ack 状态
    components/
      Login.tsx
      ChatView.tsx          # 消息列表 + 输入框
      MessageView.tsx       # 按 type 分发
      ConfirmCard.tsx       # confirm_request / action_result
```

`ws.ts` 与 `store.ts` 不依赖 React，便于在 vitest 里直接测重连与去重逻辑。

### 4.2 界面

- 单页：登录 → 聊天。右上显示渠道账号、连接状态（已连接/重连中/离线）。绑定状态不由 `ready` 帧携带（front 不感知绑定，docs/13 §4）：未绑定时发一条消息即收到 back 的绑定链接，绑定成功后收到确认消息
- 消息气泡区分用户/机器人；`text` 中的 URL 渲染为 `<a target="_blank" rel="noopener noreferrer">`，仅允许 `http:`/`https:`
- `ConfirmCard`：按钮按 `style` 着色；点击后立刻进入 pending 态（按钮禁用 + 转圈），`update` 到达后替换为结果；过期倒计时用本地时钟，仅展示
- 离线时输入框禁用并提示；重连成功后自动补齐消息并滚动到底部（用户向上翻看时不强制滚动）
- 历史：首次进入调 `GET /chat/history` 拉最近 50 条，上滑加载更多（`before_id`）；历史与实时流按 `id` 合并去重

### 4.3 安全

- token 存 `localStorage`（演示用，生产应换 HttpOnly cookie；已在文档记录为已知取舍）
- 全程不使用 `innerHTML`；链接白名单协议
- 不把 token 放进 URL 与日志；WS 认证走 `hello` 帧而不是 query 参数

### 4.4 构建与托管

- 开发：`npm run dev`（Vite 代理 `/chat` 与 WS 到 adapter）
- 生产演示：`npm run build` 后产物由 adapter 作为静态文件托管于 `/`（`CHAT_STATIC_DIR`，缺省不托管），同源因此无需 CORS

## 5. 不变式

1. 客户端不持有、不展示任何内部系统令牌或内部 uid
2. 点击身份只来自服务端已认证的 WS 连接，客户端帧里没有"我是谁"字段
3. 所有消息内容按纯文本渲染（URL 仅 `http/https` 可点击）
4. 重连不自动重发用户消息，避免重复触发 agent
5. 同一 `id` 的消息只展示一次；同一 `message_ref` 的 `update` 只做原地替换，不新增
6. 点击后在得到结果前不允许重复提交同一卡片（超时后才恢复）

## 6. 验收清单

### 6.1 共享行为（`ws.ts`/CLI 核心逻辑的单元测试；用假 WS 服务）

- [ ] C-1 连接后 5 秒内发 `hello`，携带 `last_seen_id`
- [ ] C-2 `ready.bound=false` 时展示绑定引导提示
- [ ] C-3 断线后按 `1→2→4…30s` 退避重连；重连成功后退避复位
- [ ] C-4 重连带上最新 `last_seen_id`，补发消息不重复展示
- [ ] C-5 补发与实时重叠的同一 `id` 只展示一次
- [ ] C-6 `last_seen_id` 只在消息处理完成后推进
- [ ] C-7 `update` 帧按 `message_ref` 原地替换，不新增条目
- [ ] C-8 收到 `error(unauthorized)` 清除 token 并回登录
- [ ] C-9 超过 16 KB 的输入本地拦截，不发帧
- [ ] C-10 断线时发送：标记失败，重连后不自动重发
- [ ] C-11 `ack` 到达后标记已送达；无 `ack` 的消息显示失败可重试
- [ ] C-12 60 秒无任何帧视为断线并重连

### 6.2 确认卡片

- [ ] C-13 `confirm_request` 渲染标题、摘要、details、全部按钮
- [ ] C-14 点击后立即禁用该卡片所有按钮，发出的 `action` 帧字段正确
- [ ] C-15 15 秒无 `update`：恢复按钮并提示
- [ ] C-16 `action_result` 的 `update` 到达后按钮消失、显示结果与状态
- [ ] C-17 重复点击同一卡片（pending 态）不会发出第二个 `action` 帧
- [ ] C-18 `expires_at` 仅用于倒计时展示，过期后仍允许发出点击由核心判定（客户端不自行拦截）

### 6.3 安全

- [ ] C-19 `title`/`summary`/`details` 含 `<script>`、`<img onerror>`、markdown 链接时，Web 端显示为字面文本且不执行
- [ ] C-20 含 ANSI 转义（如 `\x1b[2J`）与控制字符的内容，CLI 输出已被过滤
- [ ] C-21 文本中 `javascript:` / `data:` 链接不可点击；`https://` 链接可点击且带 `rel="noopener noreferrer"`
- [ ] C-22 源码检索无 `innerHTML` / `dangerouslySetInnerHTML`
- [ ] C-23 token 不出现在 URL、日志输出中；CLI 的 token 文件权限为 0600
- [ ] C-24 帧中不含任何"用户身份"字段（`action` 帧仅有 `message_ref/action_token/action_id`）

### 6.4 CLI 专项

- [ ] C-25 密码输入不回显
- [ ] C-26 异步到达的消息不破坏正在输入的行
- [ ] C-27 `:y` / `:n` 只作用于最近一张未处理卡片，执行前回显目标；多张未处理时提示数量
- [ ] C-28 `danger` 按钮需二次确认，回答非 `y` 则不发帧
- [ ] C-29 `/unbind`、`/stop` 作为普通消息原样发送，`:` 前缀命令不发送给服务端

### 6.5 Web 专项

- [ ] C-30 离线时输入框禁用，重连后恢复并补齐消息
- [ ] C-31 用户向上翻看历史时，新消息不强制滚动到底部
- [ ] C-32 首次加载历史 50 条，上滑按 `before_id` 加载更多且与实时流去重
- [ ] C-33 两个浏览器标签（同账号）都能收到同一出站消息；一处点击后，另一处通过 `update` 同步为结果

### 6.6 端到端（需三服务同时运行）

- [ ] C-34 新注册账号 → 发消息 → 收到绑定链接 → 完成授权 → 收到"绑定成功"消息
- [ ] C-35 已绑定账号提问文档问题，收到带权限过滤的回答
- [ ] C-36 在内部系统直接提交审批，已绑定的审批人客户端收到提醒；点击同意后卡片变为结果，内部系统单据状态同步
- [ ] C-37 CLI 与 Web 同时在线，消息两端都收到，卡片在一端处理后另一端同步
