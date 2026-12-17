# Configuration reference

[中文](../zh-CN/configuration.md)

A bot is one **instance**: a folder (or an OpenViking directory) holding `instance.yaml` and a few Markdown documents. This page describes every key. Unknown keys are rejected, so a typo stops the bot at startup instead of being silently ignored.

Secrets never appear in the configuration. Keys ending in `_env` name an environment variable; the value is read from the environment at startup.

## Instance files

| File | Required | Purpose |
| --- | --- | --- |
| `instance.yaml` | yes | Everything on this page. Read once at startup; restart to apply changes. |
| `soul.md` | no | Who the bot is at its core. Only you edit it; the bot can read but never change it. First in the system prompt. |
| `milestones.md` | no | Fixed important events you want always in the prompt. Placed after the soul when not empty. |
| `persona.md` | no | Your starting description of the bot's personality. The bot's own `public/persona_growth.md` is appended after it. |
| `conduct.md` | no | Your starting rules of conduct. The bot's own `public/conduct.md` is appended after it. |
| `updates.md` | no | Maintainer notes. Each `## <date> <title>` entry is shown to the bot once, under `## Back online`. |

The Markdown documents are re-read before every wake, so edits take effect without a restart. In OpenViking mode they live under `<root>/instance/` and are uploaded with `vessel instance import`.

## Top level

```yaml
name: example                 # required; used in logs and session names
timezone: Asia/Shanghai       # required; IANA name. "Today" and "this month" use it.
owner:                        # required; may be empty: owner: {}
  x: "1000001"                # platform -> quoted numeric account ID
owner_name: Alex              # optional; display name for the owner
self_documents:               # optional; section titles in the system prompt
  milestones: Milestones
  persona: Persona
  conduct: Conduct
provider: {...}               # required; see below
memory: {...}                 # required
adapters: {...}               # required; may be empty: adapters: {}
budget:
  usd_per_month: 5            # required
heartbeat: {}                 # required; may be empty to use defaults
backoff: {}                   # optional
guards: []                    # required; must be an empty list
data_dir: data                # optional; local directory mode only
dream: {...}                  # optional
images: {...}                 # optional
```

- **owner** — the owner is recognised only by numeric ID. Their messages are marked `(owner: Alex)` (or `(owner)` without a name) everywhere the bot sees an author. The owner's private conversations are handled first and also see the `private/` memory folder.
- **data_dir** — relative paths are resolved against the instance folder. `--data` on the command line overrides it, and OpenViking mode always requires `--data`.
- **guards** — reserved for optional outbound checks. Must be `[]`.

## provider

The chat model.

```yaml
provider:
  vendor: anthropic                  # required
  protocol: anthropic_messages       # optional; chosen from vendor when omitted
  base_url: https://api.example.invalid/v1
  model: example-model
  api_key_env: MODEL_API_KEY
  prices: {in_per_mtok: 3, out_per_mtok: 15, cached_per_mtok: 0.3, cache_write_per_mtok: 3.75}
  max_tokens: 2048                   # default 1024
  timeout_seconds: 60                # default 60
  # thinking: {levels: [low, medium, high], max_tokens: {high: 8192}}   # optional; see below
```

| `vendor` | Default `protocol` |
| --- | --- |
| `openai` | `openai_responses` |
| `xai` | `openai_responses` |
| `anthropic` | `anthropic_messages` |
| `google` | `gemini` |
| anything else (for example `deepseek`) | `openai_chat` |

- Vessel uses a vendor's native protocol where one exists and falls back to the OpenAI-compatible chat format otherwise. Set `protocol` to force one of the four.
- Calls are stateless: the whole conversation is sent each time and nothing is stored at the vendor. Native reasoning data (encrypted reasoning items, thinking signatures, `reasoning_content`) is passed back unchanged within a session.
- `base_url` must be `https://`, or `http://` for `localhost`, `127.0.0.1`, `::1` and `host.docker.internal` (local model servers).
- `prices` are US dollars per million tokens. `cached_per_mtok` and `cache_write_per_mtok` default to `in_per_mtok`; set both for vendors that charge extra for cache writes (Anthropic, recent OpenAI models). When the vendor reports the actual cost in its response, that amount is used instead.
- `max_tokens` is the output limit per call. Before each call the full cost of that many output tokens is reserved from the budget. Some reasoning models do not count reasoning tokens against the limit; the real cost is still recorded.
- `thinking` lets the bot choose [how deeply to think](how-it-works.md#thinking-depth). `levels` lists two or more levels the model accepts, from quickest to deepest, sent to the vendor as written; sessions start at the first. List only levels that really differ: some vendors accept names that do the same thing. `max_tokens` sets the output limit of individual levels; others use `provider.max_tokens`, which is also the minimum. With Gemini and Claude the limit includes thinking, so give deep levels plenty of room. All four protocols support it: the level is sent as `reasoning.effort` (`openai_responses`), `thinkingLevel` (`gemini`), `output_config.effort` (`anthropic_messages`) or `reasoning_effort` (`openai_chat`). Deep calls can take minutes, so raise `timeout_seconds` (for example to 300).
- The bot sees images (incoming pictures, its own drawings), so choose a model that accepts image input. Some models take an image without an error and simply cannot see it; `vessel check` shows the answer it got for a red test image.

## memory

**Local directory mode** (`vessel run --instance <dir>`):

```yaml
memory:
  kind: local                        # files under <data_dir>/memory
```

```yaml
memory:
  kind: openviking
  url: https://ov.example.invalid
  root_uri: viking://user/example/resources/
  api_key_env: OV_API_KEY
  timeout_seconds: 30                # default 30
```

**OpenViking mode** (`vessel run --data <dir>` without `--instance`): the connection comes from `VESSEL_OV_URL`, `VESSEL_OV_API_KEY` and `VESSEL_INSTANCE_URI`, and `instance.yaml` may only say:

```yaml
memory:
  kind: openviking                   # optional
  timeout_seconds: 30                # optional
```

Put the root under `resources/`, not `memories/`: OpenViking appends metadata to files under `memories/`, so Vessel's write-then-read-back confirmation would fail.

## adapters

Platforms the bot lives on: `x` (the X API, pay-per-use), `telegram` (the official Bot API, free), and `bilibili` (read-only web browsing, free). Configure any combination.

### x

```yaml
adapters:
  x:
    kind: x                           # required
    account_id: "1000002"             # required; the bot's own numeric ID, quoted
    client_id_env: X_CLIENT_ID        # required
    client_secret_env: X_CLIENT_SECRET  # required
    enabled: true                     # default true
    redirect_uri: http://127.0.0.1:8765/callback   # default; register it in your X app
    poll: {mention_page_size: 20}
    prices: {post_create: 0.015}      # override individual prices
    target_stop_hours: 24             # default 24
    timeout_seconds: 30               # default 30
    watch_minutes: 10                 # default 10, at most 720; awake-mode check interval
    chat_keys_env: VESSEL_X_CHAT_KEYS              # optional; both or neither
    chat_key_version_env: VESSEL_X_CHAT_KEY_VERSION
```

- The adapter name must be `x`. `base_url` (default `https://api.x.com`) and `authorize_url` exist for testing.
- **poll** — `mention_page_size` 5–100. Mentions are read page by page until the last one already seen. Private messages are not read in the poll at all (see How it works).
- **target_stop_hours** — when X refuses an action because of one target (blocked, deleted, not visible), Vessel stops acting on that target for this many hours.
- **chat_keys_env / chat_key_version_env** — enable encrypted private messages (X Chat). Fill them with `vessel x-chat unlock`; see the deployment guide.
- **prices** — US dollars, used to record X spending in `platform_spend`; it is outside the allowance. Defaults:

| Key | Default | Used for |
| --- | --- | --- |
| `mention_read` | 0.005 | each mention read while polling |
| `post_read` | 0.005 | each post returned by timeline or search |
| `user_read` | 0.010 | account lookup in `vessel check` |
| `post_create` | 0.015 | a post or reply |
| `post_create_link` | 0.200 | a post containing a link |
| `repost` | 0.015 | a repost |
| `media_upload` | 0.015 | each uploaded image |
| `chat_event_read` | 0.010 | each X Chat event read |
| `chat_send` | 0.015 | each X Chat message sent |
| `image_lookup_post` | 0.010 | looking up a post to view its image |
| `chat_media_download` | 0 | downloading an image from a private message |
| `dm_event_read`, `dm_create`, `like` | | kept for compatibility; not used by current tools |

Check X's current pricing and adjust; the defaults are conservative estimates.

**Experimental browser mode (`mode: browser`, with optional backup X API failover)**:

```yaml
adapters:
  x:
    kind: x                           # required
    mode: browser                     # browser-primary public operations
    account_id: "1000002"             # required; bot's numeric X ID, quoted
    cdp_url: http://host.docker.internal:9222  # required; external logged-in browser CDP endpoint
    enabled: true                     # default true
    allow_writes: true                # default true; set false to stay read-only
    browser_chat: true                # default true; set false to disable browser X Chat (DMs)
    # max_operations_per_wake: 30     # optional; default unlimited (1–100 if set)
    min_interval_seconds: 3           # default 3, range 1–60
    timeout_seconds: 30               # default 30
    watch_minutes: 10                 # default 10, at most 720; awake-mode check interval
    pause_hours: 2                    # default 2, range 0.25–168

    # Optional: configure both OAuth env vars to enable automatic failover to backup X API
    # client_id_env: VESSEL_X_CLIENT_ID
    # client_secret_env: VESSEL_X_CLIENT_SECRET
    # chat_keys_env: VESSEL_X_CHAT_KEYS            # optional; X Chat DMs always use API
    # chat_key_version_env: VESSEL_X_CHAT_KEY_VERSION
```

- Needs no extra dependencies (pure Python standard-library CDP client). On a headless VPS, run the Docker Chromium sidecar from [deploy/compose.browser.example.yaml](../../deploy/compose.browser.example.yaml) (`cdp_url: http://127.0.0.1:9222` via `network_mode: "service:browser"`, sign in over SSH tunnel); on a desktop machine, you can also run Chrome/Chromium/Edge with `--remote-debugging-port=9222` and a dedicated `--user-data-dir` (`cdp_url: http://host.docker.internal:9222`). See [X browser mode](deployment.md#x-browser-mode-docker-sidecar--desktop-chrome).
- Supports mentions polling, `x_read_timeline`, `x_search`, `image_view`, `sticker_save`, public writes (`x_post`, `x_reply`, `x_repost` up to 4 images via in-memory `DataTransfer`, `x_like`, `x_follow`), and browser X Chat (`x_dm_open`, `x_dm_read_more`, `x_dm_reply`, stranger message requests, and decrypted chat images; set `browser_chat: false` to disable browser DMs, or `allow_writes: false` to stay read-only). Unlock X Chat manually once with your passcode in the browser; Vessel never stores or types passcodes.
- **Automatic failover (`XHybridAdapter`)**: if both `client_id_env` and `client_secret_env` (plus any standard X API options like `prices`, `poll`, `chat_keys_env`/`chat_key_version_env`) are configured under `mode: browser`, both public operations and (when `browser_chat: true`) X Chat run through the browser first at `$0` and automatically fail over to X API on browser channel failures (login loss, challenge, HTTP 429, CDP disconnect/timeout or unparsable response). If only X Chat becomes passcode-locked in the browser, only browser chat cools down (`adapter_data.x.browser_chat_paused_until`) and fails over to backup X Chat API while public X actions stay on the browser at `$0`. Post-commit ambiguous writes/replies never double-send via API (reconciled instead); `x_like` and `x_follow` return a clear unavailability notice during browser cooldown. Pure browser mode (without `client_id_env`/`client_secret_env`) rejects `x-auth` and `x-chat`; hybrid mode allows both.
- `cdp_url` rejects credentials, queries and fragments; `http://` and `ws://` allow only `localhost`, `127.0.0.1`, `::1`, `host.docker.internal` or a single-label Docker service name (such as `browser`).
- Without backup X API credentials, login redirects, account mismatches, challenge/lock pages or HTTP 429 pause only X for `pause_hours` without retrying or bypassing. Non-API automation carries X account suspension risk; test on a separate account first.

### telegram

```yaml
owner:
  telegram: "2000001"                 # your own numeric Telegram ID, quoted
adapters:
  telegram:
    kind: telegram                    # required
    token_env: TELEGRAM_BOT_TOKEN     # required; the token from @BotFather
    enabled: true                     # default true
    collect_minutes: 10               # default 10, at most 720
    watch_minutes: 1                  # default 1, at most 720; awake-mode check interval
    groups: all                       # optional: take part in group chats
    blocked_groups: ["-1001234567890"]  # optional: groups to ignore
    allow_bots: false                 # optional: receive other bots' group messages (default false)
```

- The adapter name must be `telegram`. Messages in channels, in groups the bot does not take part in, private messages from bots, and (unless `allow_bots: true`) group messages from other bots are dropped unread.
- **groups** — groups the bot can read and chat in. `all` means every group the bot is in. To allow only some, write their IDs, quoted (they are negative): `groups: ["-1001234567890"]`. Without this key the bot only chats in private. New groups start unmuted; the bot can mute or unmute each group itself (`telegram_group_mute`). See [Telegram groups](deployment.md#telegram-groups).
- **blocked_groups** — IDs of groups to ignore. An ID cannot be both here and in `groups`.
- **allow_bots** — boolean, default `false`. When `true`, group messages from other bots are kept and marked `(bot)` by code (never as owner; own echoes ignored; private chats stay human-only; no consecutive bot-reply cap). Requires Bot-to-Bot Communication enabled in the `@BotFather` Mini App, privacy mode disabled, and group admin rights.
- **collect_minutes** — how often mail is collected while the bot sleeps. Telegram keeps uncollected messages for at most 24 hours.
- **watch_minutes** — how often Vessel checks for new messages when the bot chooses to stay awake (`next_wake` with `sleep: false`). Defaults to `1` minute on Telegram and `10` minutes on X.
- Unread messages wait in `data/telegram_inbox.json`: at most the newest 200 per person and 5000 in all.
- Group messages wait in `data/telegram_groups/`, one file per group: the last 7 days, at most the newest 3000 per group. When a group is upgraded to a supergroup its ID changes; Vessel follows along, and the configured ID and memory folder stay valid.

### bilibili

```yaml
adapters:
  bilibili:
    kind: bilibili                    # required
    enabled: true                     # default true
    max_requests_per_wake: 60         # default 60, at most 200
    timeout_seconds: 30               # default 30
```

- The adapter name must be `bilibili`. Read-only: search, popular videos, video details and covers, subtitles, and comments. No commenting, liking, following, or messaging.
- No environment variable secrets are configured here. Each bot signs in to its own dedicated Bilibili account locally with `vessel bilibili-auth login`, storing only read-only cookies (`SESSDATA`, `DedeUserID`, `buvid3`) in `data/bilibili_login.json` (0600, never uploaded; `bili_jct` is never stored). See [Bilibili](deployment.md#bilibili-read-only).
- The bot can start without signing in: search, popular, video details and covers work unauthenticated, while subtitles and full comment pages require a valid login.
- **max_requests_per_wake** — request ceiling per wake (1–200), paced at least 1 second apart. Risk-control responses (HTTP 412 or codes -412 / -352) pause only Bilibili for 6 hours without retrying.
- Because Bilibili has no general public read API, web endpoints may change and automated accounts carry platform risk.

## budget

```yaml
budget:
  usd_per_month: 5
```

One monthly ceiling, in the instance time zone, covering model calls (conversation and thinking) and drawing. X API calls are not part of it: they are recorded in `state.json` under `platform_spend` and the bot does not see them. The bot sees the ledger (total, spent by category, today, remaining per day) and decides how to spend. When the money runs out, the bot stops completely until the first day of the next month. Maintenance costs (`vessel check`, dreaming) are recorded separately and do not count against the allowance.

## heartbeat

```yaml
heartbeat:
  minutes: 10                # default interval when the bot has no plan
  jitter: 0.1                # 0–1; the default interval varies by ±10 %
  max_sleep_minutes: 1440    # 1–1440; longest sleep the bot may choose
  settlement_time: "04:30"   # local time after which memory summaries are due
  seen_retention_days: 14    # how long processed event IDs are kept for de-duplication
```

The bot normally schedules its own next wake with the `next_wake` tool. The default interval applies only when it has made no plan or the last main session did not finish normally. There is no limit on tool calls, actions or conversations per wake; only the monthly budget is a hard limit.

## backoff

```yaml
backoff:
  unknown_window_minutes: 30
  unknown_pause_minutes: 30
```

Platform errors pause the bot automatically: rate limits until the reset time, payment errors for a fixed time, target-specific refusals only for that target. An unrecognised error that repeats within `unknown_window_minutes` pauses that platform for `unknown_pause_minutes`. Each platform pauses on its own; model errors pause everything.

## dream

Sleep-time processing that gives the bot impressions of people and habits. Requires OpenViking mode, and the OpenViking account must have memory extraction enabled.

```yaml
dream:
  enabled: true                       # default false
  deep_sleep_minutes: 180             # dream after a planned sleep at least this long
  max_gap_hours: 24                   # or when this long has passed since the last dream
  impression_prices: {in_per_mtok: 1.25, out_per_mtok: 2.5, embedding_per_mtok: 0.01}
  estimate_per_commit_usd: 0.02       # fallback cost per person when usage is unknown
  task_wait_seconds: 120              # how long to wait for OpenViking's extraction
  material_limit: 30000               # characters of experience per dream
  max_tokens: 8192                    # output limit of the habit-dreaming call
```

- **impression_prices** — prices of the models your OpenViking server uses for extraction and embedding, so the maintenance ledger shows real costs. Zero when omitted.
- Dreaming is a maintenance cost and has no ceiling.

## images

Image models the bot may draw with, and named reference images.

```yaml
images:
  models:
    sketch:                            # name: 1–40 lowercase letters, digits, hyphens
      vendor: xai
      protocol: xai_images             # xai_images | openai_images | gemini_images
      base_url: https://images.example.invalid/v1
      model: example-image-model
      api_key_env: IMAGE_API_KEY
      options:                         # tiers the bot chooses by index; first is the default
        - {quality: low, resolution: 1k, price_per_image: 0.04}
        - {quality: medium, resolution: 2k, price_per_image: 0.08}
      reference_price: 0.01            # added per reference image; default 0
      timeout_seconds: 120             # default 120
      token_prices: {in_per_mtok: 2, image_in_per_mtok: 3, out_per_mtok: 8}   # optional
  references:
    base-sheet: media/base-sheet/sheet.png
```

- Each option needs `price_per_image`; the other keys are sent to the vendor as they are. For `xai_images` and `openai_images`, `model`, `prompt`, `n`, `images`, `response_format` and `stream` are reserved. For `gemini_images`, only `aspect_ratio` and `image_size` are allowed.
- The reservation is `price_per_image + references × reference_price`. The settled cost uses, in order: the vendor's reported cost, `token_prices` × reported usage, the reservation.
- **references** — paths relative to the memory root in OpenViking mode, or to the instance folder in local mode. The bot can also pass its own drawings as references.
- Drawing costs come out of the bot's allowance. The tool description lists the prices.
