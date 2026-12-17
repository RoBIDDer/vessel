# 配置参考

[English](../en/configuration.md)

一个 Bot 就是一个**实例**：一个文件夹（或 OpenViking 里的一个目录），里面有 `instance.yaml` 和几份 Markdown 文档。本页说明每一个配置键。不认识的键会直接报错，所以写错一个字会在启动时被发现，而不是被悄悄忽略。

配置里不出现密钥。以 `_env` 结尾的键写的是环境变量名，启动时从环境变量读取实际值。

## 实例文件

| 文件 | 必需 | 作用 |
| --- | --- | --- |
| `instance.yaml` | 是 | 本页的全部内容。只在启动时读取，改了要重启。 |
| `soul.md` | 否 | Bot 最核心的「我是谁」。只有你能改，Bot 能读但不能改。放在 system 提示词最前面。 |
| `milestones.md` | 否 | 你希望始终放在提示词里的固定重大事件。不为空时放在灵魂之后。 |
| `persona.md` | 否 | 你写的人设起点。Bot 自己的 `public/persona_growth.md` 接在它后面。 |
| `conduct.md` | 否 | 你写的行为准则起点。Bot 自己的 `public/conduct.md` 接在它后面。 |
| `updates.md` | 否 | 维护者说明。每条 `## <日期> <标题>` 会在 `## Back online` 里给 Bot 看一次。 |

这几份 Markdown 文档每次醒来前都会重读，改了不用重启。OpenViking 模式下它们放在 `<根目录>/instance/`，用 `vessel instance import` 上传。

## 顶层

```yaml
name: example                 # 必需；用于日志和会话名
timezone: Asia/Shanghai       # 必需；IANA 时区名。「今天」「本月」都按它算
owner:                        # 必需；可以为空：owner: {}
  x: "1000001"                # 平台 -> 加引号的数字账号 ID
owner_name: Alex              # 可选；主人的显示名
self_documents:               # 可选；system 提示词里各节的标题
  milestones: Milestones
  persona: Persona
  conduct: Conduct
provider: {...}               # 必需；见下文
memory: {...}                 # 必需
adapters: {...}               # 必需；可以为空：adapters: {}
budget:
  usd_per_month: 5            # 必需
heartbeat: {}                 # 必需；可以为空，全部用默认值
backoff: {}                   # 可选
guards: []                    # 必需；必须是空列表
data_dir: data                # 可选；只在本地目录模式下有用
dream: {...}                  # 可选
images: {...}                 # 可选
```

- **owner**：只按数字 ID 认主人。主人的消息在 Bot 看到作者的每个地方都标 `(owner: Alex)`（没设名字时标 `(owner)`）。主人的私聊排在最前处理，并且能看到 `private/` 记忆目录。
- **data_dir**：相对路径以实例文件夹为基准。命令行的 `--data` 优先；OpenViking 模式必须给 `--data`。
- **guards**：为可选的发出前检查保留，必须写 `[]`。

## provider

对话模型。

```yaml
provider:
  vendor: anthropic                  # 必需
  protocol: anthropic_messages       # 可选；不写就按 vendor 选
  base_url: https://api.example.invalid/v1
  model: example-model
  api_key_env: MODEL_API_KEY
  prices: {in_per_mtok: 3, out_per_mtok: 15, cached_per_mtok: 0.3, cache_write_per_mtok: 3.75}
  max_tokens: 2048                   # 默认 1024
  timeout_seconds: 60                # 默认 60
  # thinking: {levels: [low, medium, high], max_tokens: {high: 8192}}   # 可选，见下
```

| `vendor` | 默认 `protocol` |
| --- | --- |
| `openai` | `openai_responses` |
| `xai` | `openai_responses` |
| `anthropic` | `anthropic_messages` |
| `google` | `gemini` |
| 其他（例如 `deepseek`） | `openai_chat` |

- 厂商有原生协议就用原生协议，没有才用 OpenAI 兼容的 chat 格式。写 `protocol` 可以强制指定四种之一。
- 调用不在厂商侧保存会话：每次发送完整对话，厂商那里什么也不存。原生推理数据（加密推理条目、思考签名、`reasoning_content`）在同一会话内原样带回。
- `base_url` 必须是 `https://`；`localhost`、`127.0.0.1`、`::1`、`host.docker.internal`（本地模型服务）可以用 `http://`。
- `prices` 单位是美元 / 百万 token。`cached_per_mtok` 和 `cache_write_per_mtok` 不写时等于 `in_per_mtok`；写缓存另外加价的厂商（Anthropic、较新的 OpenAI 型号）请把两项都写上。厂商在回复里报了实际金额时，以厂商金额为准。
- `max_tokens` 是每次调用的输出上限。每次调用前按这么多输出 token 的全额从预算里预留。有些思考模型的思考 token 不受这个上限约束，实际花费仍会照实记账。
- `thinking` 让 Bot 自己决定[想多深](how-it-works.md#思考深度)。`levels` 从浅到深列出两个以上模型支持的档位，原样发给厂商，会话从第一个开始。只列真正有区别的档位：有的厂商会接受好几个名字，效果却一样。`max_tokens` 单独设某些档的输出上限，没写的用 `provider.max_tokens`，也不能比它小。Gemini 和 Claude 的上限包含思考，深的档要留足。四种协议都支持，档位分别发在 `reasoning.effort`（`openai_responses`）、`thinkingLevel`（`gemini`）、`output_config.effort`（`anthropic_messages`）、`reasoning_effort`（`openai_chat`）里。深想可能要几分钟，请调大 `timeout_seconds`（例如 300）。
- Bot 会看图（别人发来的图、自己画的图），请选择支持图片输入的模型。有的模型收到图片不报错，其实看不见；`vessel check` 会显示它对一张红色测试图的回答。

## memory

**本地目录模式**（`vessel run --instance <目录>`）：

```yaml
memory:
  kind: local                        # 文件存在 <data_dir>/memory
```

```yaml
memory:
  kind: openviking
  url: https://ov.example.invalid
  root_uri: viking://user/example/resources/
  api_key_env: OV_API_KEY
  timeout_seconds: 30                # 默认 30
```

**OpenViking 模式**（`vessel run --data <目录>`，不带 `--instance`）：连接信息来自 `VESSEL_OV_URL`、`VESSEL_OV_API_KEY`、`VESSEL_INSTANCE_URI` 三个环境变量，`instance.yaml` 里只能写：

```yaml
memory:
  kind: openviking                   # 可选
  timeout_seconds: 30                # 可选
```

根目录请放在 `resources/` 下，不要放在 `memories/` 下：OpenViking 会给 `memories/` 下的文件追加元数据，Vessel「写后读回逐字比对」的确认就会失败。

## adapters

Bot 生活的平台：`x`（X API，按量付费）、`telegram`（官方 Bot API，免费）和 `bilibili`（只读浏览，免费）。可以任意组合。

### x

```yaml
adapters:
  x:
    kind: x                           # 必需
    account_id: "1000002"             # 必需；Bot 自己的数字 ID，加引号
    client_id_env: X_CLIENT_ID        # 必需
    client_secret_env: X_CLIENT_SECRET  # 必需
    enabled: true                     # 默认 true
    redirect_uri: http://127.0.0.1:8765/callback   # 默认值；要在 X 应用里登记
    poll: {mention_page_size: 20}
    prices: {post_create: 0.015}      # 按需覆盖个别单价
    target_stop_hours: 24             # 默认 24
    timeout_seconds: 30               # 默认 30
    watch_minutes: 10                 # 默认 10，最大 720；清醒模式检测间隔
    chat_keys_env: VESSEL_X_CHAT_KEYS              # 可选；两个一起写或都不写
    chat_key_version_env: VESSEL_X_CHAT_KEY_VERSION
```

- 适配器名必须是 `x`。`base_url`（默认 `https://api.x.com`）和 `authorize_url` 供测试使用。
- **poll**：`mention_page_size` 5–100。提及一页一页往前读，读到上次读过的为止。私信不在轮询里读（见运行原理）。
- **target_stop_hours**：X 因为某个对象拒绝动作时（对方屏蔽、帖子已删、不可见），这么多小时内不再对这个对象做动作。
- **chat_keys_env / chat_key_version_env**：开启加密私信（X Chat）。值用 `vessel x-chat unlock` 生成，见部署指南。
- **prices**：单位美元，用来把 X 的花费记进 `platform_spend`，不占零花钱。默认值：

| 键 | 默认 | 用于 |
| --- | --- | --- |
| `mention_read` | 0.005 | 轮询时每读一条提及 |
| `post_read` | 0.005 | 时间线或搜索返回的每条帖子 |
| `user_read` | 0.010 | `vessel check` 里核对账号 |
| `post_create` | 0.015 | 一条帖子或回复 |
| `post_create_link` | 0.200 | 带链接的帖子 |
| `repost` | 0.015 | 一次转发 |
| `media_upload` | 0.015 | 每上传一张图 |
| `chat_event_read` | 0.010 | 每读一条 X Chat 事件 |
| `chat_send` | 0.015 | 每发一条 X Chat 消息 |
| `image_lookup_post` | 0.010 | 为看图查询一次帖子 |
| `chat_media_download` | 0 | 下载私信里的图片 |
| `dm_event_read`、`dm_create`、`like` | | 为兼容保留，现有工具不用 |

请对照 X 当前的价目表调整；默认值是偏保守的估计。

**实验性网页脚本模式（`mode: browser`，可选搭配备用 X API 自动切换）**：

```yaml
adapters:
  x:
    kind: x                           # 必需
    mode: browser                     # 公开操作优先走浏览器
    account_id: "1000002"             # 必需；Bot 自己的 X 数字 ID，加引号
    cdp_url: http://host.docker.internal:9222  # 必需；外部已登录浏览器的 CDP 地址
    enabled: true                     # 默认 true
    allow_writes: true                # 默认 true；设为 false 可保持只读
    browser_chat: true                # 默认 true；设为 false 可关闭网页 X Chat 私信
    # max_operations_per_wake: 30     # 可选；默认不限次（设置时范围 1–100）
    min_interval_seconds: 3           # 默认 3，范围 1–60
    timeout_seconds: 30               # 默认 30
    watch_minutes: 10                 # 默认 10，最大 720；清醒模式检测间隔
    pause_hours: 2                    # 默认 2，范围 0.25–168

    # 可选：同时配置两项 OAuth 环境变量名后，启用「网页主用 + 备用 API 自动切换」
    # client_id_env: VESSEL_X_CLIENT_ID
    # client_secret_env: VESSEL_X_CLIENT_SECRET
    # chat_keys_env: VESSEL_X_CHAT_KEYS            # 可选；X Chat 私信始终走 API
    # chat_key_version_env: VESSEL_X_CHAT_KEY_VERSION
```

- 无需安装任何额外依赖（纯 Python 标准库 CDP 客户端）。在无显示器 VPS 上，推荐使用 [deploy/compose.browser.example.yaml](../../deploy/compose.browser.example.yaml) 的 Docker Chromium 边车（通过 `network_mode: "service:browser"` 直接填 `cdp_url: http://127.0.0.1:9222`，SSH 隧道网页登录）；在个人桌面电脑上，也可在宿主机用 `--remote-debugging-port=9222` 搭配独立 `--user-data-dir` 启动 Chrome/Chromium/Edge 并填 `cdp_url: http://host.docker.internal:9222`。详见[部署指南](deployment.md#x-网页脚本模式docker-边车与桌面-chrome)。
- 支持提及轮询、`x_read_timeline`、`x_search`、`image_view`、`sticker_save`，默认开启的公开写操作（`x_post`、`x_reply`、`x_repost` 最多 4 张图内存 `DataTransfer` 传图、`x_like`、`x_follow`），以及网页 X Chat 私信（`x_dm_open`、`x_dm_read_more`、`x_dm_reply`、陌生人消息请求与私信看图；设 `browser_chat: false` 可关闭网页私信，设 `allow_writes: false` 可保持只读）。需由主人在浏览器中手动打开 X Chat 输入一次 PIN 解锁；Vessel 绝不保存或输入 PIN。
- **主备自动切换（`XHybridAdapter`）**：在 `mode: browser` 下同时配置 `client_id_env` 和 `client_secret_env`（及任意标准 X API 选项如 `prices`、`poll`、`chat_keys_env`/`chat_key_version_env`）时，公开读写与（`browser_chat: true` 时的）X Chat 私信均优先走浏览器（`$0`），遇到通道故障自动冷却浏览器并切到备用 X API；若仅 X Chat 被 PIN 锁定，则只冷却浏览器私信（`adapter_data.x.browser_chat_paused_until`）并将私信切备用 API，公开操作继续走浏览器 `$0`。已提交但结果不明的写操作与私信回复绝不用 API 重发，仅走对账；冷却期间 `x_like` 和 `x_follow` 返回明确不可用提示。纯浏览器模式继续拒绝 `x-auth` / `x-chat`，混合模式两者均可直接使用。
- `cdp_url` 拒绝带用户名、密码、查询串或片段；`http://` 和 `ws://` 仅允许 `localhost`、`127.0.0.1`、`::1`、`host.docker.internal` 或单段 Docker 服务名（如 `browser`）。
- 未配置备用 X API 时，遇到登录跳转、账号不符、人机验证/锁号页或 HTTP 429 立刻仅暂停 X `pause_hours` 小时，不重试也不绕过。非 API 自动化存在封号风险，建议先用独立测试号。

### telegram

```yaml
owner:
  telegram: "2000001"                 # 你自己的 Telegram 数字 ID，加引号
adapters:
  telegram:
    kind: telegram                    # 必需
    token_env: TELEGRAM_BOT_TOKEN     # 必需；@BotFather 给的令牌
    enabled: true                     # 默认 true
    collect_minutes: 10               # 默认 10，最大 720
    watch_minutes: 1                  # 默认 1，最大 720；清醒模式检测间隔
    groups: all                       # 可选：参加群聊
    blocked_groups: ["-1001234567890"]  # 可选：要忽略的群
    allow_bots: false                 # 可选：是否接收同群其他 Bot 的消息（默认 false）
```

- 适配器名必须是 `telegram`。频道的消息、不参加的群的消息、Bot 私聊消息，以及未开 `allow_bots: true` 时同群其他 Bot 的消息，收到就丢，不存。
- **groups**：Bot 可浏览和发言的群。写 `all`，它进了的群都可以；只想让它参加其中几个，就写群号，加引号（群号是负数）：`groups: ["-1001234567890"]`。不写这一项，Bot 就只私聊。新群默认不免打扰，Bot 自己可以用 `telegram_group_mute` 逐群开关免打扰。见 [Telegram 群聊](deployment.md#telegram-群聊)。
- **blocked_groups**：要忽略的群号。同一个群号不能同时写在 `groups` 里。
- **allow_bots**：布尔值，默认 `false`。开启后，接收同群其他 Bot 的群消息并由代码在数字 ID 后标 `(bot)`（绝不标为主人、忽略自身回传、私聊仍只收真人、不设连续互回上限）。需配合在 `@BotFather` 小程序开启 Bot-to-Bot Communication、关闭隐私模式并设为群管理员。
- **collect_minutes**：Bot 睡着时多久收一次信。没收走的消息 Telegram 最多保留 24 小时。
- **watch_minutes**：Bot 选择保持清醒（`next_wake` 中 `sleep: false`）时多久检测一次新消息。Telegram 默认 `1` 分钟，X 默认 `10` 分钟。
- 没读的消息放在 `data/telegram_inbox.json`：每人最多留最新 200 条，总共 5000 条。
- 群消息放在 `data/telegram_groups/`，一个群一个文件：留最近 7 天，每个群最多最新 3000 条。群升级成超级群时群号会变，Vessel 会自动跟上，配置里的群号和记忆目录不用改。

### bilibili

```yaml
adapters:
  bilibili:
    kind: bilibili                    # 必需
    enabled: true                     # 默认 true
    max_requests_per_wake: 60         # 默认 60，最大 200
    timeout_seconds: 30               # 默认 30
```

- 适配器名必须是 `bilibili`。只读：搜视频、看热门、看视频详情和封面、读字幕、读评论；不发评论、不私信、不点赞投币、不关注。
- 不配置环境变量密钥。每个 Bot 在各自部署目录用 `vessel bilibili-auth login` 独立扫码登录自己的专用 B 站账号，只把只读所需 Cookie（`SESSDATA`、`DedeUserID`、`buvid3`）存到 `data/bilibili_login.json`（0600，不上传；绝不存 `bili_jct`）。见 [Bilibili（只读）](deployment.md#bilibili只读)。
- 未登录也能启动：搜索、热门、视频详情和封面可用；字幕和完整评论翻页需要登录。
- **max_requests_per_wake**：每次醒来的请求上限（1–200），请求间隔至少 1 秒；遇到风控（HTTP 412 或返回码 -412 / -352）立刻仅暂停 B 站 6 小时，不重试。
- B 站没有面向一般用途的公开读接口，网页接口可能随时变化，自动化账号存在平台风控风险。

## budget

```yaml
budget:
  usd_per_month: 5
```

每月（按实例时区）一个总额，只算模型调用（对话、思考）和画图。X API 调用不算在里面，记在 `state.json` 的 `platform_spend` 里，Bot 看不到。Bot 能看到账本（总额、按类别的花费、今天的花费、剩余日均），自己决定怎么花。用完后 Bot 完全停下，直到下个月 1 日。维护费（`vessel check`、做梦）单独记录，不占零花钱。

## heartbeat

```yaml
heartbeat:
  minutes: 10                # Bot 没有安排时的默认间隔
  jitter: 0.1                # 0–1；默认间隔上下浮动 10%
  max_sleep_minutes: 1440    # 1–1440；Bot 能安排的最长睡眠
  settlement_time: "04:30"   # 当地时间，过了这个点提醒写记忆总结
  seen_retention_days: 14    # 已处理事件 ID 的保留天数，用于去重
```

Bot 平时用 `next_wake` 工具安排下次醒来。只有它没做安排，或者上次主会话没有正常结束时，才用默认间隔。每次醒来的工具调用数、动作数、私聊数都不设上限，唯一的硬限制是每月预算。

## backoff

```yaml
backoff:
  unknown_window_minutes: 30
  unknown_pause_minutes: 30
```

平台出错时自动暂停：限流暂停到重置时间；付费问题暂停固定时长；只针对某个对象的拒绝只停这个对象。认不出的错误在 `unknown_window_minutes` 内重复出现，就暂停那个平台 `unknown_pause_minutes`。各平台分开暂停；模型出错则全部暂停。

## dream

睡眠时的整理：形成对人的印象和自己的习惯。需要 OpenViking 模式，并且 OpenViking 账户要开启记忆提炼。

```yaml
dream:
  enabled: true                       # 默认 false
  deep_sleep_minutes: 180             # 安排的睡眠不少于这么久就做梦
  max_gap_hours: 24                   # 或者距上次做梦已经这么久
  impression_prices: {in_per_mtok: 1.25, out_per_mtok: 2.5, embedding_per_mtok: 0.01}
  estimate_per_commit_usd: 0.02       # 拿不到用量时，每个人按这个金额估算
  task_wait_seconds: 120              # 等 OpenViking 提炼完成的时间
  material_limit: 30000               # 每次做梦使用的经历字数
  max_tokens: 8192                    # 整理习惯那次调用的输出上限
```

- **impression_prices**：你的 OpenViking 服务器做提炼和向量化所用模型的单价，用来让维护账本显示真实费用。不写按 0 记。
- 做梦算维护费，不设上限。

## images

Bot 可以用来画图的模型，以及有名字的参考图。

```yaml
images:
  models:
    sketch:                            # 名字：1–40 个小写字母、数字、连字符
      vendor: xai
      protocol: xai_images             # xai_images | openai_images | gemini_images
      base_url: https://images.example.invalid/v1
      model: example-image-model
      api_key_env: IMAGE_API_KEY
      options:                         # 档位，Bot 按序号选；第一档是默认
        - {quality: low, resolution: 1k, price_per_image: 0.04}
        - {quality: medium, resolution: 2k, price_per_image: 0.08}
      reference_price: 0.01            # 每张参考图加收；默认 0
      timeout_seconds: 120             # 默认 120
      token_prices: {in_per_mtok: 2, image_in_per_mtok: 3, out_per_mtok: 8}   # 可选
  references:
    base-sheet: media/base-sheet/sheet.png
```

- 每个档位都要有 `price_per_image`，其余键原样发给厂商。`xai_images` 和 `openai_images` 不能用 `model`、`prompt`、`n`、`images`、`response_format`、`stream` 这几个键；`gemini_images` 只允许 `aspect_ratio` 和 `image_size`。
- 预留金额是 `price_per_image + 参考图张数 × reference_price`。结算依次取：厂商报的金额、`token_prices` × 厂商报的用量、预留金额。
- **references**：OpenViking 模式下是相对记忆根目录的路径，本地模式下是相对实例文件夹的路径。Bot 也可以把自己画过的图当参考图。
- 画图费从 Bot 的零花钱里扣，工具说明里写着单价。
