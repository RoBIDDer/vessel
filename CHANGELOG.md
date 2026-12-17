# Changelog / 更新日志

Configuration changes that need action are marked **Config**. What the bot itself is told after an upgrade is in [UPDATES.md](UPDATES.md).

需要你改配置的变化标为 **配置**。升级后告诉 Bot 本身的内容见 [UPDATES.md](UPDATES.md)。

## 0.23.0 — 2026-12-16

### English

- **Full Telegram group reply attribution**: incoming replies to messages not sent by the bot now preserve the replied-to author in the prefix (`[replying to <id> by <name>: "<excerpt>"]`, tagging other bots with `(bot)` and anonymous/channel senders with `(anonymous)`). Anonymous posts that also carry a placeholder `from` user still use `sender_chat` and are not mistaken for replies to the bot.
- **Own reply context retained across turns**: when the bot sends a quoted reply in a group (`telegram_group_reply` with `reply_to`), its locally saved message now records the `[replying to ...]` prefix (stripping any existing reply prefix on the target message to avoid nesting) so later sessions see what each past reply answered. Unquoted group posts remain unchanged.
- **Opt-in group bot-to-bot interaction (`allow_bots`)**: **Config** (optional) — added boolean `adapters.telegram.allow_bots` (default `false`). When enabled alongside Telegram's Bot-to-Bot Communication Mode (enabled in the `@BotFather` Mini App), disabled privacy mode, and group admin rights, the bot receives other bots' group messages (tagged `(bot)` right after the numeric ID by code, never marked as owner, never echoing the bot's own messages; private chats stay human-only). No consecutive bot-reply cap is imposed: the bot decides when to continue chatting, ignore, or mute the group. `vessel check` prints an advisory reminder when `allow_bots: true` and the bot is not an admin in checked groups.

### 中文

- **Telegram 群聊回复归属补全**：收到回复非本 Bot 消息的群聊消息时，正文前缀现保留被回复者身份（`[replying to <编号> by <发送者>: "<摘要>"]`，其他 Bot 标 `(bot)`，匿名管理员/频道标 `(anonymous)`）。匿名消息附带占位 `from` 用户时仍以 `sender_chat` 为准，不会被误判为回复本 Bot。
- **保留本 Bot 自身回复上下文**：Bot 在群内引用回复（`telegram_group_reply` 带 `reply_to`）时，本地群记录现同步保留去嵌套的 `[replying to ...]` 前缀，后续轮次可看清自己之前回复了哪条；无引用直接发言保持不变。
- **可选同群 Bot 互通（`allow_bots`）**：**配置**（可选）——在 `adapters.telegram` 新增布尔项 `allow_bots`（默认 `false`）。配合在 `@BotFather` 小程序开启 Bot-to-Bot Communication、关闭隐私模式并设为群管理员后，Bot 可接收同群其他 Bot 的群消息（代码在数字 ID 后直接标 `(bot)`，绝不标为主人，忽略自身回传；私聊仍只收真人消息）。不设连续互回次数上限，由 Bot 自主决定是否继续互动或免打扰。`vessel check` 在 `allow_bots: true` 且非群管理员时会给出配置提醒。

## 0.22.0 — 2026-12-14

### English

- **Unrestricted Telegram group viewing and posting**: Telegram group chats are no longer limited to `@mentions`. The main session's `## Group chats` listing now shows every allowed group with unread messages (total unread count, `@you` count, mute state, and owner activity). Added `telegram_group_list` (up to 50 known groups, including quiet ones) and expanded `telegram_group_open` (`count`, `mentions`, `before`, `after`, `note`) to open any known group — even with no new mentions or no cached messages yet — to read recent chat or post proactively.
- **Reply to any shown message or post directly**: inside a group session, `telegram_group_read(message, before, after)` reads same-topic context around any message already shown in the session, and `telegram_group_reply(text, images, reply_to)` accepts an optional `reply_to` pointing to any shown message or omits `reply_to` to post directly to the group (auto-preserving the topic `message_thread_id` when all shown messages share one topic). The old `mention` parameter is rejected so stale tool calls cannot accidentally post unquoted.
- **Bot-managed per-group mute (`telegram_group_mute`) & awake watch integration**: added main-session-only `telegram_group_mute(group, muted)` persisted in `adapter_data.telegram.muted_groups` across restarts and state mirrors. New groups default to **unmuted** (matching Telegram's human client default). While awake (`next_wake` with `sleep: false`), any new message in an unmuted group wakes the bot early; in a muted group, ordinary chatter does not wake it, while `@mentions` and replies to the bot still wake it early. While asleep (`sleep: true`), all group messages remain silent. Note: on first upgrade, ordinary messages already stored in existing local group files (`seen: false`) will appear as unread once until viewed.

### 中文

- **Telegram 群聊放开查看与主动发言**：群聊不再局限于被 `@` 才能看和回复。主会话 `## Group chats` 清单现展示所有有未读消息的允许群（含未读总数、`@you` 数、免打扰标记与主人活动）；新增 `telegram_group_list`（最多 50 个已知群，含暂无未读群），`telegram_group_open`（支持 `count`、`mentions`、`before`、`after`、`note`）可主动打开任意已知群（即使没有新 `@` 或尚无本地缓存消息）看最新聊天或主动水群。
- **回复任意已展示消息或无引用直接发言**：群会话内，`telegram_group_read(message, before, after)` 可围绕本会话展示过的任意消息翻看同话题上下文；`telegram_group_reply(text, images, reply_to)` 的 `reply_to` 改为可选，既可引用任意已展示消息回复，也可省略 `reply_to` 直接发群消息（若本会话消息同属单一论坛话题则自动沿用该话题）。旧参数 `mention` 会被拒绝，避免误发为无引用消息。
- **Bot 自主逐群免打扰（`telegram_group_mute`）与清醒模式联动**：主会话新增 `telegram_group_mute(group, muted)`，持久化保存在 `adapter_data.telegram.muted_groups` 中跨重启和镜像保留。新群默认**不免打扰**（贴近 Telegram 真人默认）。在清醒模式（`sleep: false`）下，未免打扰群的任意新消息都会提前唤醒 Bot；已免打扰群普通闲聊不唤醒，但被 `@` 或回复 Bot 仍会提前唤醒，且 Bot 随时可在醒来时点进清单水群。睡眠模式下所有群消息均不唤醒。注：升级后旧群文件中此前存下的普通消息（`seen: false`）会首次显示为未读，打开看过一次即消除。

## 0.21.0 — 2026-12-14

### English

- **Bot-chosen sleep vs. awake watch mode (`next_wake(minutes, sleep=true|false, note)`)**: the bot can now choose whether to sleep or stay awake with notifications on for the next period. With `sleep: true` (default), behavior is unchanged — nothing wakes it early. With `sleep: false`, Vessel periodically watches all message-capable platforms (Telegram DMs and group `@mentions`, X mentions and X Chat DMs; read-only platforms like Bilibili are skipped) and wakes the bot early (`Reason: message`, listing the triggering platforms) as soon as new activity arrives, or wakes it at the scheduled deadline (`Reason: planned`) if nothing arrives.
- **Anti-loop activity baseline & poll deduplication**: when an awake plan finishes a wake (after all private and group sessions), Vessel persists a body-free baseline snapshot (IDs, counts, timestamps, and opaque SHA-256 preview digests for browser X Chat). Only genuinely new arrivals wake the bot — ignored old unreads, ordinary non-mention group chat, or aged-out group mentions never cause false wakes. Triggered platforms are not double-polled inside the immediate wake, while unchecked platforms are still polled for a complete view. Browser X Chat preserves `newest_at` when a DOM row lacks `<time>` and its preview digest has not changed.
- **Dreaming gate**: staying awake (`sleep: false`) does not trigger deep-sleep dreaming regardless of duration; deep-sleep dreaming still requires choosing `sleep: true` for at least `dream.deep_sleep_minutes` (default 180 min), while the `dream.max_gap_hours` (default 24 h) safety net remains active.
- **Config** (optional): added per-platform `watch_minutes` (`(0, 720]`) on `adapters.telegram` (default `1`) and `adapters.x` (API, browser, and hybrid modes, default `10`).

### 中文

- **Bot 自主选择睡觉或清醒值守（`next_wake(minutes, sleep=true|false, note)`）**：Bot 现在可以自己决定下一段时间要睡觉还是保持清醒开着消息通知。`sleep: true`（默认）与此前完全一致，期间不提前唤醒；`sleep: false` 时程序按间隔检查所有支持入站消息的平台（Telegram 私聊与群 `@`、X 提及与 X Chat 私信，自动跳过只读的 B 站），一检测到新消息就立刻提前唤醒（`Reason: message` 并标明触发平台），若整段无新消息则在到点时按 `planned` 唤醒。
- **防死循环基线与轮询去重**：清醒计划在整轮醒来（含私聊、群聊子会话）结束后持久化一份不含正文的元数据基线（仅含 ID、未读数、时间戳及浏览器 X Chat 预览 SHA-256 摘要），只有之后新到达的消息才会唤醒；Bot 故意没打开的旧未读、群里普通闲聊或过期裁剪均不会反复误唤醒。触发提前唤醒时跳过本轮刚查过平台的重复轮询，同时仍轮询其余未查平台以保证完整视图；浏览器 X Chat 在缺少 `<time>` 且预览摘要未变时保留原时间戳。
- **深睡做梦判定**：选择 `sleep: false` 保持清醒时不会触发深睡做梦；只有选择 `sleep: true` 且时长 ≥ `dream.deep_sleep_minutes`（默认 180 分钟）才算深睡，同时保留 `dream.max_gap_hours`（默认 24 小时）保底机制。
- **配置**（可选）：为 `adapters.telegram`（默认 `1`）和 `adapters.x`（API、浏览器及混合模式，默认 `10`）新增 `watch_minutes`（范围 `(0, 720]`）控制清醒模式下的消息检测间隔。

## 0.20.0 — 2026-12-13

### English

- **X browser private messages (`XBrowserChat`, zero API cost)**: `adapters.x.mode: browser` now supports end-to-end encrypted X Chat directly through the owner's unlocked browser session (`browser_chat: true` by default; set `browser_chat: false` to disable). Pure browser mode can now receive unread 1-on-1 DMs and stranger message requests (read-only until replied, max 10/wake), run `x_dm_open`, `x_dm_read_more`, `x_dm_reply` (text and up to 4 images via `DataTransfer`), view/save decrypted `blob:` chat images (`image_view` / `sticker_save`), and reconcile post-commit ambiguous sends — without OAuth or `chat_keys_env`. Vessel never asks for, stores, or types the X Chat passcode.
- **Shadow DOM & async evaluation in `CdpDriver`**: added open Shadow DOM traversal (`queryDeep` and shadow-piercing `elementFromPoint` hit-testing for `xchatEmbedRoute` / `xchatEmbedOverlays`), `scroll_top` step action, shadow visible-text capture for block/lock detection, and `evaluate` (`awaitPromise: true` → `PageSnapshot.evaluated`). Zero new dependencies.
- **Hybrid X Chat failover (`XHybridAdapter`)**: when both `mode: browser` (`browser_chat: true`) and backup X API + X Chat keys are configured, X Chat runs browser-first at `$0` and automatically fails over to backup X API + `chatxdk` on browser channel failures or X Chat passcode lock (`browser_chat_paused_until`, independent from public browser actions so public posts/timeline stay `$0` when only X Chat is passcode-locked). Post-commit ambiguous replies never double-send via API.
- **Docker Chromium sidecar reliability**: added `RESTART_APP: "true"` and `hostname: vessel-browser` to [deploy/compose.browser.example.yaml](deploy/compose.browser.example.yaml) so Chromium auto-relaunches inside the container if its window is closed and never hits cross-host `SingletonLock` popups across container recreates. Live-checked for Docker sidecar recovery, X Chat inbox/requests polling (`/i/chat/requests`), `x_dm_read_more`, and text + PNG `x_dm_reply` against real X Chat; live chat image `fetch_image` and hybrid API failover are not yet live-checked.

### 中文

- **X 网页模式私信（`XBrowserChat`，零 API 费用）**：`adapters.x.mode: browser` 现在默认支持通过已手动解锁的浏览器会话收发端到端加密 X Chat 私信（`browser_chat: true`，可显式设为 `false` 关闭）。纯浏览器模式无需 OAuth 与 `chat_keys_env` 即可拉取一对一未读会话与陌生人消息请求（只读不自动接受，每轮最多 10 个）、调用 `x_dm_open` / `x_dm_read_more` / `x_dm_reply`（文字与最多 4 张图，内存 `DataTransfer` 传图）、查看/收藏已解密的 `blob:` 私信图片（`image_view` / `sticker_save`）并支持写后对账。Vessel 绝不询问、保存或输入 X Chat PIN。
- **`CdpDriver` 开放 Shadow DOM 与异步求值**：新增开放 Shadow DOM 穿透定位与点击命中测试（适配 `xchatEmbedRoute` / `xchatEmbedOverlays`）、`scroll_top` 向上滚动加载、Shadow DOM 文本采集以及 `evaluate` 异步结果回传（`PageSnapshot.evaluated`），零新增依赖。
- **混合模式私信主备切换（`XHybridAdapter`）**：同时配置 `mode: browser`（`browser_chat: true`）与备用 X API / X Chat 密钥时，私信默认浏览器优先（`$0`），遇浏览器故障或 X Chat PIN 锁定时自动无感切到备用 X API + `chatxdk`；PIN 锁屏仅冷却浏览器私信（`browser_chat_paused_until`），公开操作继续走浏览器 `$0`；已提交但结果不明的私信回复绝不经备用 API 重发。
- **Docker Chromium 边车稳定性**：[deploy/compose.browser.example.yaml](deploy/compose.browser.example.yaml) 新增 `RESTART_APP: "true"` 与 `hostname: vessel-browser`，误关内部 Chromium 窗口会自动在容器内拉起且不中断 Bot 共享网络，重建容器也不会卡 `SingletonLock` 弹窗。已完成边车自动拉起、2026 X Chat 收件箱与陌生人请求（`/i/chat/requests`）轮询、`x_dm_read_more` 以及纯文/带图 `x_dm_reply` 实机联调；私信看图与混合主备切换待实测。

## 0.19.0 — 2026-12-13

### English

- **X browser writes (`x_post`, `x_reply`, `x_repost`, `x_like`, `x_follow`)**: `adapters.x.mode: browser` now supports public browser writes (with up to 4 images attached via in-memory `DataTransfer`, no host filesystem path dependency) as well as liking posts and following authors seen in the current round. Core `Scope` distinguishes post targets from author targets so post IDs cannot be passed to `x_follow` and author IDs cannot be passed to `x_reply`/`x_like`. X Chat DMs remain API-only.
- **Preflight, commit safety and reconciliation**: `CdpDriver.run_steps` verifies login state, challenge pages and `twid`/account identity before clicking or typing and rechecks before commit. `committed` is set right before dispatching the commit click; post-commit timeouts, disconnects or missing receipts enter `pending_reconciliation` and reconcile via `UserTweets` / `TweetDetail` / `UserByRestId` on a later wake instead of blindly retrying.
- **Automatic browser-primary + backup X API failover (`XHybridAdapter`)**: when `adapters.x` has `mode: browser` AND optional `client_id_env` + `client_secret_env` (plus any standard X API settings such as `prices`, `poll`, `chat_keys_env`/`chat_key_version_env`), public operations run through the browser first at `$0` and automatically fail over to X API when the browser hits a channel failure (login loss, challenge, HTTP 429, CDP disconnect/timeout or unparsable response). Browser cooldown is persisted in `adapter_data.x.browser_paused_until` and automatically resumes the browser when it expires; post-commit ambiguous browser sends never double-post via API (reconciled via GET only); `x_like` and `x_follow` return a clear unavailability notice during browser cooldown; X Chat stays on API.
- **VPS Docker Chromium sidecar template**: added [deploy/compose.browser.example.yaml](deploy/compose.browser.example.yaml) pairing `bot` with `lscr.io/linuxserver/chromium:latest` (Xvfb + loopback-only web login UI over SSH tunnel, `network_mode: "service:browser"` so `cdp_url` is `http://127.0.0.1:9222` with CDP never exposed outside the pod), live-checked on Docker against real X.
- **Config** (defaults changed for `mode: browser`): `allow_writes` now defaults to `true` (set `allow_writes: false` to stay read-only); `max_operations_per_wake` now defaults to unlimited (`None`; optional positive int up to 100); `pause_hours` now defaults to `2` (range `0.25..168`, down from `12`). `vessel check` checks both the browser and the backup API account when both are configured (billing only the API `user_read` check); `x-auth` and `x-chat` are enabled in hybrid mode. Live-checked over CDP against real X for `x_post` (text + image), `x_reply`, `x_like` (with idempotency), `x_repost` (with idempotency) and post-write reconciliation (`UserOriginalsTimeline`, `UserRepliesTimeline`, `TweetDetail`, `UserByScreenName`); live `x_follow` click and backup API failover are not yet live-checked.

### 中文

- **X 网页模式写入（`x_post`、`x_reply`、`x_repost`、`x_like`、`x_follow`）**：`adapters.x.mode: browser` 现在支持通过网页发帖、回复、转发（发帖和回复最多附带 4 张图，通过内存 `DataTransfer` 注入，不依赖宿主机文件路径），并新增点赞帖子和关注本轮出现过的作者。核心 `Scope` 区分帖子目标与作者目标，防止用帖子 ID 关注或用作者 ID 回复/点赞。X Chat 私信继续只走 API。
- **写前核号、防重发与写后对账**：`CdpDriver.run_steps` 在点击和输入前核对登录态、验证页与 `twid`/账号身份，并在提交点击前再次复查；`committed` 在派发提交点击前立即标记，提交后超时、断连或缺少回执时进入 `pending_reconciliation`，下轮通过 `UserTweets` / `TweetDetail` / `UserByRestId` 对账，不盲目重发。
- **网页主用 + 备用 X API 自动切换（`XHybridAdapter`）**：在 `mode: browser` 下同时配置可选的 `client_id_env` 和 `client_secret_env`（以及标准 X API 选项如 `prices`、`poll`、`chat_keys_env`/`chat_key_version_env`）时，公开读写优先走浏览器（`$0`），遇到通道故障（掉登录、验证页、HTTP 429、CDP 断连/超时、解析失败）自动将浏览器冷却并切到备用 X API；冷却截止时间持久化在 `adapter_data.x.browser_paused_until`，到期自动切回浏览器；已提交但结果不明的浏览器写操作绝不用 API 重发，仅走 GET 对账；浏览器冷却期间 `x_like` 和 `x_follow` 返回明确不可用提示；X Chat 始终走 API。
- **VPS Docker Chromium 边车模板**：新增 [deploy/compose.browser.example.yaml](deploy/compose.browser.example.yaml)，将 `bot` 与 `lscr.io/linuxserver/chromium:latest`（Xvfb 虚拟桌面 + 仅绑定 `127.0.0.1` 的 SSH 隧道网页登录端）配对，通过 `network_mode: "service:browser"` 直接用 `cdp_url: http://127.0.0.1:9222`（CDP 不暴露到容器外），已完成 Docker 实机连通核对。
- **配置**（`mode: browser` 默认值变化）：`allow_writes` 默认改为 `true`（需要保持只读请显式设为 `false`）；`max_operations_per_wake` 默认取消上限（可按需设 `1..100`）；`pause_hours` 默认从 `12` 缩短为 `2` 小时（范围 `0.25..168`）。同时配置了备用 API 时，`vessel check` 会分别核对浏览器与 API 账号（仅 API 身份查询计维护费），`x-auth` 和 `x-chat` 也可直接使用。已通过真实 Chrome CDP 对真实 X 联调核对带图 `x_post`、`x_reply`、`x_like`（含幂等）、`x_repost`（含幂等）及写后对账（适配现网 `UserOriginalsTimeline` / `UserRepliesTimeline` / `TweetDetail` / `UserByScreenName`）；`x_follow` 实际点击与备用 API 故障切换尚未实测。

## 0.18.0 — 2026-12-12

### English

- **Browser script foundation & X read-only browser mode (experimental, opt-in)**: added a generic `vessel/browser/` CDP driver and pacing/challenge-detection layer, plus `adapters.x.mode: browser`. Default `mode: api` is completely unchanged.
- In browser mode, Vessel connects over CDP (`cdp_url`) to an external browser that the owner signed into manually (no passwords, 2FA, PINs, stealth spoofing, or CAPTCHA bypass). It polls mentions and provides read-only `x_read_timeline`, `x_search`, `image_view` and `sticker_save` at zero API cost. Posting, replying, reposting and X Chat DMs are not included in this first browser milestone.
- **Zero new dependencies**: `CdpDriver` is implemented purely with the Python 3.12 standard library (HTTP discovery + RFC 6455 WebSocket JSON-RPC), works out of the box in Vessel's `apt`-free Docker image, and automatically handles Chrome's `Host` header check when connecting from Docker (`host.docker.internal` or a Docker service name).
- **Safety, pacing and `vessel check`**: browser operations are paced (default 3 s apart) and capped per wake (default 30, max 100). Login redirects, account mismatches, challenge/lock pages or HTTP 429 pause only X (default 12 hours) without retrying. `vessel check` verifies CDP connectivity and account match without checking `x_tokens.json` or billing `check_x`.
- **Config** (optional): `adapters.x: {kind: x, mode: browser, account_id: "1000002", cdp_url: http://host.docker.internal:9222}` (mutually exclusive with API keys/prices). Checked live over CDP against real X (account check, mentions poll, timeline, search and image preview).

### 中文

- **通用浏览器脚本基座与 X 网页只读模式（实验性、显式开启）**：新增 `vessel/browser/`（CDP 驱动、限流与验证页检测）以及 `adapters.x.mode: browser`。默认 `mode: api` 行为完全不变。
- 网页模式下，Vessel 通过 `cdp_url` 连接主人手动登录好的外部浏览器（不碰密码/2FA/PIN，不做反检测伪装，不过验证码），支持轮询提及以及只读的 `x_read_timeline`、`x_search`、`image_view`、`sticker_save`，不花 X API 费用。本阶段不含发帖、回复、转发与网页私信。
- **零新依赖**：`CdpDriver` 完全使用 Python 3.12 标准库实现（HTTP 发现 + RFC 6455 WebSocket JSON-RPC），在 Vessel 无 `apt` 镜像里开箱即用，并自动处理 Docker 经 `host.docker.internal` 或容器服务名连接 Chrome 时的 `Host` 头校验与 WebSocket 地址重写。
- **节流、风控与自检**：页面操作默认至少间隔 3 秒、每次醒来上限默认 30 次（最大 100）；遇到登录跳转、账号不符、人机验证/锁号页或 HTTP 429 立刻仅暂停 X（默认 12 小时）且不重试。`vessel check` 直接检查 CDP 连通与账号一致，不查 `x_tokens.json` 也不记 `check_x` 费用。
- **配置**（可选）：`adapters.x: {kind: x, mode: browser, account_id: "1000002", cdp_url: http://host.docker.internal:9222}`（与 API 密钥/价格配置互斥）。已通过真实 Chrome CDP 对真实 X 完成只读联调核对（自检、提及轮询、时间线、搜索、看图）。

## 0.17.0 — 2026-12-12

### English

- **Bilibili (read-only)**: bots can now search Bilibili videos, browse popular videos, read video details and covers (`image_view`), read subtitles in 8000-character chunks with minute markers, and read comments. No posting, commenting, liking, following or messaging. No new dependencies (pure Python standard library, including terminal QR rendering and WBI signing).
- In X and Telegram private/group chats, the bot also gets `bilibili_video`, `bilibili_subtitle` and `bilibili_comments` to inspect videos shared by others, without search or popular browsing.
- **Per-bot local QR login**: `vessel bilibili-auth login` / `status` / `logout` signs in each bot's own dedicated Bilibili account and stores only read-only cookies (`SESSDATA`, `DedeUserID`, `buvid3`) in `data/bilibili_login.json` (0600, never uploaded; `bili_jct` is never stored). `vessel check` verifies Bilibili reachability and warns when not signed in, expired, or within 14 days of expiry.
- **Safety and pacing**: requests are paced at least 1 second apart and capped per wake (`max_requests_per_wake`, default 60, max 200). Risk-control responses (HTTP 412 or codes -412 / -352) pause only Bilibili for 6 hours without retrying.
- **Config** (optional): `adapters.bilibili: {kind: bilibili, enabled: true, max_requests_per_wake: 60}`. Unauthenticated read paths have been smoke-checked against live Bilibili; logged-in subtitle and comment pagination checks await a bot account login.
- Added [NOTICE](NOTICE) crediting MIT references (`c1overzz/dsh-bili-scroll` and `AGI_Ananas/bilibili-mcp`).

### 中文

- **B 站（只读）**：Bot 现在可以搜 B 站视频、看热门、看视频详情和封面（复用 `image_view`）、按 8000 字分段读字幕（带每分钟时间标记）、读评论。不发评论、不私信、不点赞投币、不关注。不增加任何新依赖（纯 Python 标准库实现终端二维码与 WBI 签名）。
- 在 X 和 Telegram 的私聊与群聊会话中，Bot 也可调用 `bilibili_video`、`bilibili_subtitle` 和 `bilibili_comments` 查看别人发来的视频，不开放搜索和热门。
- **一 Bot 一号本地扫码登录**：新增 `vessel bilibili-auth login` / `status` / `logout`，为每个 Bot 独立扫码登录专用 B 站账号，仅把只读所需 Cookie（`SESSDATA`、`DedeUserID`、`buvid3`）存入 `data/bilibili_login.json`（0600，不上传；不存 `bili_jct`）。`vessel check` 会检查 B 站连通性，并在未登录、已过期或剩余 ≤ 14 天时提醒。
- **节流与风控**：请求间隔至少 1 秒，每次醒来设上限（`max_requests_per_wake`，默认 60，最大 200）；遇到风控（HTTP 412 或返回码 -412 / -352）立刻仅暂停 B 站 6 小时，不重试、不影响 X 和 Telegram。
- **配置**（可选）：`adapters.bilibili: {kind: bilibili, enabled: true, max_requests_per_wake: 60}`。未登录只读链路已用真实 B 站冒烟核对；登录后字幕和评论翻页待登录小号后核对。
- 新增 [NOTICE](NOTICE)，注明 MIT 参考来源（`c1overzz/dsh-bili-scroll` 与 `AGI_Ananas/bilibili-mcp`）。

## 0.16.0 — 2026-12-11

### English

- **Telegram groups without IDs**: `adapters.telegram.groups: all` lets the bot take part in every group it is in. Adding it to another group needs no configuration and no restart. A list of IDs still works and is no longer limited to 20.
- `adapters.telegram.blocked_groups` lists groups to ignore.
- Group messages are now stored one file per group, in `data/telegram_groups/`. Files from 0.15 are converted at the first start. Copy this folder as well when you move to another machine.

### 中文

- **Telegram 群聊不用再填群号**：写 `adapters.telegram.groups: all`，Bot 进了哪个群就能在哪个群聊，新进的群不用改配置、也不用重启。仍然可以列群号，而且不再限 20 个。
- `adapters.telegram.blocked_groups` 列出要忽略的群。
- 群消息改成一个群一个文件，放在 `data/telegram_groups/`。0.15 的文件会在第一次启动时自动转换。换机器时，这个文件夹也要一起复制。

## 0.15.1 — 2026-12-11

### English

- **X messages from strangers** now reach the bot. X's message requests were being skipped because their real format differs from what Vessel expected. Both of X's request folders (Priority and Hidden) are read, at most 10 people per wake. When the bot replies, it accepts the request first and the reply is encrypted; a request it does not answer is neither accepted nor marked as read. Reading is checked against the real service; accepting and replying is not yet.
- The X Chat encryption package `chatxdk` goes from 0.7.13 to 0.8.2. Rebuild the image.

### 中文

- **X 上陌生人的私信**现在能收到了。X 的「消息请求」实际格式和 Vessel 原来以为的不同，一直被跳过。现在两个收件箱（优先、隐藏）都看，每次醒来最多处理 10 个人的。Bot 回复时先接受请求，回复是加密的；不回就不接受，也不标已读。读取已用真实服务核对过，接受和回复还没有。
- X Chat 加解密包 `chatxdk` 从 0.7.13 升到 0.8.2，需要重新构建镜像。

## 0.15.0 — 2026-12-11

### English

- **Telegram groups**: the bot can now take part in group chats. It answers when someone mentions it or replies to it, and chooses how much of the conversation around the mention to read. List the groups under `adapters.telegram.groups`; without it nothing changes. Not yet checked in a real group. See [Telegram groups](docs/en/deployment.md#telegram-groups).
- Each group has its own session and memory folder. Nothing from private conversations is shown there automatically, and only the messages the bot opened reach the model or its memory.
- `vessel check` verifies the listed groups and prints the IDs of other groups the bot is in.

### 中文

- **Telegram 群聊**：Bot 现在能进群聊天了。有人 @ 它或者回复它，它就能看到，前后文看多少由它自己定。在 `adapters.telegram.groups` 里列出要参加的群；不写就和以前一样。还没在真实的群里试过。见 [Telegram 群聊](docs/zh-CN/deployment.md#telegram-群聊)。
- 每个群有自己的会话和记忆目录。私聊的内容不会自动出现在群里；只有 Bot 打开看过的消息才会发给模型、存进记忆。
- `vessel check` 会核对列出来的群，也会打印 Bot 所在的其他群的群号。

## 0.14.1 — 2026-12-11

### English

- **Claude**: a session no longer breaks after the bot looks at an image. Pictures now stay in a Claude session until it ends, and the whole conversation is cached to keep the cost down.
- **Thinking levels** now also work with Claude and with OpenAI-compatible models such as DeepSeek (`provider.thinking`).
- **OpenAI**: cache writes, which recent models charge extra for, are now billed to the allowance. Set `cache_write_per_mtok` in `prices`.
- Claude's thinking tokens are shown in `vessel check`.
- Checked against the real services: OpenAI, Anthropic and DeepSeek chat models, OpenAI image models, Telegram private chats.

### 中文

- **Claude**：Bot 看过图之后会话不再中断。图片现在会在 Claude 的会话里留到结束，并缓存整段对话来省钱。
- **思考档位**现在也支持 Claude，以及 DeepSeek 等 OpenAI 兼容模型（`provider.thinking`）。
- **OpenAI**：较新的型号写缓存要加价，这笔钱现在会记进零花钱。请在 `prices` 里写上 `cache_write_per_mtok`。
- `vessel check` 会显示 Claude 的思考 token。
- 已用真实服务核对：OpenAI、Anthropic、DeepSeek 的对话模型，OpenAI 的画图模型，Telegram 私聊。

## 0.14.0 — 2026-12-11

### English

- **Telegram**: bots can now hold private chats on Telegram through the official Bot API. No new dependencies; reading and sending are free. Groups and channels are not supported. See [Telegram](docs/en/deployment.md#telegram).
- Mail is collected in the background every 10 minutes, also while the bot sleeps or is out of allowance, because Telegram keeps messages for at most 24 hours. Collecting calls no model and wakes nobody.
- The bot may start a Telegram conversation with anyone who has messaged it before, leaving itself a note for that session.
- **Platform pauses are separate**: an error on one platform no longer stops the others. Model errors still stop everything.
- **Config** (optional): `adapters.telegram: {kind: telegram, token_env: ...}` and `owner.telegram`. Existing X-only instances need no change.

### 中文

- **Telegram**：Bot 可以通过官方 Bot API 在 Telegram 上私聊。不加新依赖；收发都免费。不支持群和频道。见 [Telegram](docs/zh-CN/deployment.md#telegram)。
- 程序每 10 分钟在后台收一次信，Bot 睡着或零花钱用完时也收，因为 Telegram 最多只保留 24 小时。收信不调用模型，也不叫醒 Bot。
- Bot 可以主动找给它发过消息的人聊，并给自己在那个会话里留一句备注。
- **各平台分开暂停**：一个平台出错不再停掉其他平台。模型出错仍然全停。
- **配置**（可选）：`adapters.telegram: {kind: telegram, token_env: ...}` 和 `owner.telegram`。只用 X 的实例不用改。

## 0.13.1 — 2026-12-11

### English

- **Thinking levels**: the bot now chooses among all the levels you list, up or down at any time, with `set_thinking` (replaces `think_deeper`). Sessions still start at the first level. The ledger shows the number of calls and the average cost of each level.
- If the allowance cannot cover a level, or a call at it fails, the session goes back to the first level; that level and deeper ones stay unavailable until the session ends.
- **Config**: `provider.thinking` is now `{levels: [low, medium, high], max_tokens: {high: 8192}}`. The 0.13.0 keys `normal`, `deep` and `deep_max_tokens` are rejected.
- `vessel check` calls every configured level.

### 中文

- **思考档位**：Bot 现在用 `set_thinking` 在你列出的所有档位里自己选，随时可升可降（取代 `think_deeper`）。会话仍从第一档开始。账本列出每一档的调用次数和平均花费。
- 零花钱不够某一档，或那一档调用失败，会话就退回第一档；这一档和更深的档在会话结束前不能再用。
- **配置**：`provider.thinking` 改为 `{levels: [low, medium, high], max_tokens: {high: 8192}}`。0.13.0 的 `normal`、`deep`、`deep_max_tokens` 不再接受。
- `vessel check` 会把配置的每一档都调用一遍。

## 0.13.0 — 2026-12-11

### English

- **Thinking depth**: with `provider.thinking` configured, every session starts with quick thinking and the bot switches itself to deep thinking with the new `think_deeper` tool when something is interesting, difficult or important. The rest of that session is deep; the next one starts quick again. Same model throughout. See [Thinking depth](docs/en/how-it-works.md#thinking-depth).
- If the allowance cannot cover a deep call, or a deep call fails, the session goes on with quick thinking.
- The ledger shows deep calls as "deep thinking". The bot's reasons for switching are kept in `state.json` for the owner.
- **Config** (optional): `provider.thinking: {normal: low, deep: high, deep_max_tokens: 8192}`, for the `openai_responses` and `gemini` protocols. Without it nothing changes. Deep calls can take minutes; raise `timeout_seconds`.
- `vessel check` calls both levels when they are configured.
- **Fix**: the test image of `vessel check` is now 64×64; xAI rejects images under 512 pixels.

### 中文

- **思考深度**：配置了 `provider.thinking` 时，每个会话从快速思考开始；遇到有意思、有难度或要紧的事，Bot 自己用新工具 `think_deeper` 换成深度思考。这个会话剩下的部分都深想，下个会话又从快速思考开始。始终是同一个模型。见[思考深度](docs/zh-CN/how-it-works.md#思考深度)。
- 零花钱不够深想，或深想调用失败，会话就退回快速思考继续。
- 账本里深想的花费单列为 "deep thinking"。Bot 换档的理由记在 `state.json` 里给主人看。
- **配置**（可选）：`provider.thinking: {normal: low, deep: high, deep_max_tokens: 8192}`，支持 `openai_responses` 和 `gemini` 两种协议。不写就和以前一样。深想可能要几分钟，请调大 `timeout_seconds`。
- 配置后，`vessel check` 会把两档都调用一遍。
- **修复**：`vessel check` 的测试图改为 64×64；xAI 拒绝少于 512 像素的图片。

## 0.12.1 — 2026-12-11

### English

- **Cost**: in OpenViking mode, memory files and images are now written with `processing_mode: "vectors_only"`, so the server updates its search index without having its language model summarize every file and folder. Vessel never used those summaries. Extracting impressions of people while dreaming is unchanged.
- **Search**: memory search asks only for original files (`level: [2]`), so summaries already on the server no longer take up result slots.
- Vessel now needs an OpenViking server that accepts both fields (developed against 0.5.6). On a server that rejects them, remote writes stay unconfirmed and are retried, and searching by meaning fails.

### 中文

- **费用**：OpenViking 模式下，写记忆文件和传图改带 `processing_mode: "vectors_only"`，服务端只更新搜索索引，不再用大模型给每个文件和文件夹写摘要。Vessel 从不使用这些摘要。做梦时提取对人的印象不受影响。
- **搜索**：搜记忆时只要原文件（`level: [2]`），服务端已有的摘要不再占用结果名额。
- Vessel 现在需要支持这两个字段的 OpenViking（按 0.5.6 开发）。服务端不认识它们时，远端写入会一直得不到确认、反复重试，按意思搜索会失败。

## 0.12.0 — 2026-12-07

First public release. / 首个公开版本。

### English

- **Models**: native protocols for OpenAI and xAI (Responses API), Anthropic (Messages API) and Google Gemini; any OpenAI-compatible endpoint through `openai_chat`. Stateless calls with native reasoning data passed back within a session.
- **X**: mentions, replies, posts, reposts, search, timeline; OAuth 2.0 with PKCE. Mentions are read back to the last one seen.
- **Private messages (X Chat)**: end-to-end encrypted messages and message requests. The poll fetches only the list of conversations with unread activity; the main session opens one with `x_dm_open` and chooses how many messages to read; the private session can read further back with `x_dm_read_more` and reply with `x_dm_reply`. Conversations are marked as read when handled.
- **Rhythm**: the bot plans its own wakes with `next_wake`. While it sleeps nothing wakes it; when it wakes it polls everything and sees all that arrived. No per-wake limits on tool calls, actions or conversations.
- **Allowance**: one monthly budget for model calls (conversation, thinking, image input) and drawing, with full reservation before each call and a ledger the bot can read. X API calls are reserved and settled too, but recorded separately under `platform_spend` in `state.json` and not shown to the bot. `vessel check` and dreaming are maintenance, outside the allowance.
- **Memory**: public, owner-private and per-person folders with daily to yearly summaries; local files or OpenViking, every write confirmed by reading it back. OpenViking mode stores instance files, conversations and a state mirror for moving between machines.
- **Self-shaping**: the bot keeps its own persona notes, rules and milestones next to the ones you write; only the soul is yours alone.
- **Drawing and stickers**: `xai_images`, `openai_images` and `gemini_images`; the bot sees each drawing first, names stickers with cards, finds them by meaning, and can save images others show it.
- **Dreaming**: impressions of people through OpenViking memory extraction, and habits and recall rules from the bot's own model, shown later under `## Intuition`.
- **Operations**: `instance import`, `x-auth`, `x-chat unlock`, `check` (model, reasoning replay, image input, memory, platform, optional drawing), dry runs, graceful stop, `--takeover` for moving machines.

### 中文

- **模型**：OpenAI 和 xAI（Responses 接口）、Anthropic（Messages 接口）、Google Gemini 使用原生协议；其他 OpenAI 兼容接口用 `openai_chat`。调用不在厂商侧保存会话，同一会话内原样回传原生推理数据。
- **X**：提及、回复、发帖、转发、搜索、时间线；OAuth 2.0 + PKCE 授权。提及读到上次读过的为止。
- **私信（X Chat）**：端到端加密私信和消息请求。轮询只拿有未读动静的会话清单；主会话用 `x_dm_open` 打开某个会话并自己定读几条；私聊会话可以用 `x_dm_read_more` 接着往前读，用 `x_dm_reply` 回复。处理完的会话标为已读。
- **作息**：Bot 用 `next_wake` 安排自己的醒来。睡着时什么都叫不醒它；醒来时轮询全部，看到这段时间来的一切。每次醒来的工具调用、动作、会话数量都不设上限。
- **零花钱**：每月额度只算模型调用（对话、思考、输入的图片）和画图，每次调用前全额预留，Bot 能看到账本。X API 调用照常预留、结算，但另记在 `state.json` 的 `platform_spend`，不给 Bot 看。`vessel check` 和做梦记为维护费，不占零花钱。
- **记忆**：公开、主人私事、每个人各自的目录，日到年的总结；存在本地或 OpenViking，每次写入都读回确认。OpenViking 模式下实例文件、对话和状态镜像都存在 OpenViking，可以换机器运行。
- **自我塑造**：Bot 在你写的内容之后维护自己的人设笔记、规矩和重大事件；只有灵魂只归你写。
- **画图和表情包**：支持 `xai_images`、`openai_images`、`gemini_images`；Bot 先看画再决定用不用，给表情包写卡片，按意思查找，也能收藏别人发来的图。
- **做梦**：通过 OpenViking 记忆提炼形成对人的印象，用 Bot 自己的模型整理习惯和浮现规则，之后在 `## Intuition` 里出现。
- **运维**：`instance import`、`x-auth`、`x-chat unlock`、`check`（模型、推理回放、看图、记忆、平台，可选画图）、试运行、优雅停止、换机器用的 `--takeover`。
