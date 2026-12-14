# Deployment

[中文](../zh-CN/deployment.md)

Vessel runs one bot per process, normally one Docker container per bot. You need Docker; Python is only needed inside the image.

## 1. Choose a mode

| | Local directory mode | OpenViking mode |
| --- | --- | --- |
| Instance files | a folder on the host | `<root>/instance/` in OpenViking |
| Start command | `vessel run --instance <dir>` | `vessel run --data <dir>` |
| Memory | local files or OpenViking | OpenViking |
| Conversations stored in OpenViking sessions | no | yes (archived, never auto-extracted) |
| State mirror, moving between machines | no | yes |
| Dreaming (impressions and habits) | no | yes |

OpenViking mode is the full feature set. Local directory mode is the quickest way to try Vessel.

## 2. Prepare accounts and keys

- **Model** — an API key and the model's prices.
- **X** — for API mode (or optional backup failover in hybrid browser mode), a developer app on the pay-per-use plan, with OAuth 2.0 enabled, type "Web App / Automated App or Bot", and the callback URL `http://127.0.0.1:8765/callback` (or your `redirect_uri`). Mark the bot account as automated in X's settings. Several bots can share one developer app; each bot authorizes with its own account. Pure browser mode (`mode: browser` without OAuth keys) needs no developer app — only one dedicated browser signed in manually by you (see [X browser mode](#x-browser-mode-docker-sidecar--desktop-chrome)).
- **Telegram** — a bot made with [@BotFather](https://t.me/BotFather) (see [Telegram](#telegram)).
- **Bilibili** (optional, read-only) — one dedicated Bilibili account per bot, signed in locally by QR code via `vessel bilibili-auth login` (no environment variable secrets; see [Bilibili](#bilibili-read-only)).
- **OpenViking** (OpenViking mode) — a user and API key whose root holds this bot only. To use dreaming, enable memory extraction on the account.
- **Image models** (optional) — API keys for the vendors in `images.models`.

## 3. Create a deployment folder

Keep each bot's deployment outside the repository, in a private folder:

```
mybot/
  compose.yaml        # from deploy/compose.example.yaml (or deploy/compose.browser.example.yaml for X browser mode)
  secrets.env         # from deploy/secrets.env.example
  instance/           # instance.yaml, soul.md, persona.md, conduct.md ...
  data/               # created by Vessel
```

Edit `compose.yaml`: the project `name`, `build.context` (your checkout), the image tag and `VESSEL_INSTANCE_URI`. Fill in `secrets.env`. Start from `instances/example/` for the instance files and the [configuration reference](configuration.md).

Build the image:

```sh
docker compose build
```

## 4. Upload the instance (OpenViking mode)

```sh
docker compose run --rm -v "$PWD/instance:/instance:ro" bot python -m vessel instance import /instance
```

Every file is read back and compared before the import is reported as confirmed. Existing files are not overwritten unless you add `--force`. Run the same command with `--force` after editing the instance; restart the bot when `instance.yaml` changed.

## 5. Authorize X

```sh
docker compose run --rm bot python -m vessel x-auth init --data /data
```

Open the printed URL, sign in **as the bot account** and approve. The browser is redirected to the callback URL, which will not load; that is expected. Copy the full address from the address bar and paste it:

```sh
docker compose run --rm bot python -m vessel x-auth paste --data /data
```

Tokens are stored in `data/x_tokens.json` (mode 0600) and refreshed automatically. `x-auth status` shows whether tokens exist and which scopes were granted.

### Private messages (X Chat)

X private messages are end-to-end encrypted. If the bot account already has X Chat set up with a PIN, unlock its keys once:

```sh
docker compose run --rm -v "$PWD:/secrets" bot python -m vessel x-chat unlock --data /data --append-env /secrets/secrets.env
```

The deployment folder is mounted (not the single file) because `secrets.env` is replaced atomically. You are asked for the PIN once. The PIN has a limited number of attempts, so the command never retries. On success it appends `VESSEL_X_CHAT_KEYS` and `VESSEL_X_CHAT_KEY_VERSION` to `secrets.env`; add `chat_keys_env` and `chat_key_version_env` to the `x` adapter, re-import the instance and restart. Treat these two values like a password: they decrypt the bot's private messages.

### Telegram

1. In Telegram, open **@BotFather** (that exact username, with the blue check mark), send `/newbot` and follow the questions. Each Vessel bot needs a Telegram bot of its own: only one program at a time may collect messages for a token.
2. If the bot will not be in any group, send `/setjoingroups` and choose *Disable*. Otherwise see [Telegram groups](#telegram-groups).
3. Put the token in `secrets.env` as `TELEGRAM_BOT_TOKEN`. Whoever holds it can act as the bot; if it leaks, send `/revoke` to @BotFather.
4. Add the `telegram` adapter to `instance.yaml` ([configuration](configuration.md#telegram)), re-import the instance and restart.
5. Send your bot a message, then put your own numeric ID under `owner.telegram`. Your ID is in `data/telegram_inbox.json` after the next collection.

Good to know:

- Telegram chats with bots are not end-to-end encrypted.
- Anyone can write to the bot; it decides whom to answer. It cannot write first to someone who has never messaged it.
- If Vessel is stopped for more than 24 hours, older uncollected messages are gone.

### Telegram groups

Optional. In a group, people call the bot by mentioning it (`@your_bot`) or replying to one of its messages. The bot does not wake for this: it sees the mention at its next wake, reads as much of the surrounding conversation as it wants (up to 100 messages before and after) and replies under the mention. It does not speak unless called.

1. Send `/setprivacy` to @BotFather and choose *Disable*. Otherwise Telegram shows the bot only the messages that call it, without the conversation around them.
2. Put `groups: all` in the [`telegram` adapter](configuration.md#telegram), re-import the instance and restart.
3. Add the bot to the group. If it was already there, remove it and add it again; the privacy change takes effect only then. Further groups need only this step.

Anyone can add the bot to a group, and what it reads there comes out of its allowance. To keep that in check:

- Send `/setjoingroups` to @BotFather and choose *Disable*. The bot stays in its groups and cannot be added to more.
- Ignore one group with [`blocked_groups`](configuration.md#telegram).
- Allow only some groups by listing their IDs in `groups` instead of `all`.

A group's ID is the name of its file in `data/telegram_groups/`. Groups that are not in your list appear in `vessel check --skip-model` as `also seen in group -100… "Name"`.

Good to know:

- Tell the group that a bot is reading along. Messages of the groups it takes part in are kept on your machine for 7 days. Only what the bot actually opens is sent to the model and archived in its memory, under `groups/telegram-<id>/`.
- Collecting costs nothing. What the bot reads counts toward its allowance like any other conversation, and a busy group can use it up.
- Bots do not see each other's messages on Telegram.

## X browser mode (Docker sidecar & desktop Chrome)

Optional. Instead of (or as the zero-cost primary channel in front of) X API, a bot can act on X through a logged-in Chromium browser over CDP (`adapters.x.mode: browser`). Vessel itself needs no extra packages; you run one dedicated browser per bot.

### Option 1: Docker Chromium sidecar (recommended for headless VPS)

Use [deploy/compose.browser.example.yaml](../../deploy/compose.browser.example.yaml) as your `compose.yaml`. It pairs `bot` with a `lscr.io/linuxserver/chromium:latest` sidecar (multi-arch `amd64`/`arm64`) that runs full Chromium inside a virtual display (Xvfb) with an on-demand web desktop login UI:

- `bot` uses `network_mode: "service:browser"`, so in `instance.yaml` set `cdp_url: http://127.0.0.1:9222`. CDP port `9222` stays private inside the pod and is never exposed on the host or public network. `RESTART_APP: "true"` automatically relaunches Chromium inside the container if its window is accidentally closed, without dropping the shared network namespace.
- Cookies and the X session persist in `./browser-profile` (never uploaded; keep permissions tight, like `./data`).
- Start the browser sidecar first:
  ```sh
  docker compose up -d browser
  ```
- On a headless VPS, forward the loopback-only web login UI over SSH (never bind port `3000` to `0.0.0.0`):
  ```sh
  ssh -L 3000:127.0.0.1:3000 user@your-vps
  ```
  Open `http://127.0.0.1:3000` in your local browser, sign in manually to the bot's X account (including any 2FA or verification challenge), and if using browser X Chat (`browser_chat: true`), open `https://x.com/i/chat` once to enter your X Chat passcode so the browser profile remembers the unlocked key. Close the SSH tunnel when done. If X ever asks for verification or your passcode again later, reopen the same SSH tunnel to resolve it manually.
- Running multiple bots on one VPS: give each bot its own folder, unique Compose `name`, its own `./browser-profile`, and a distinct loopback port (`127.0.0.1:3001:3000`, `127.0.0.1:3002:3000`, ...). Inside each bot's `instance.yaml`, `cdp_url` stays `http://127.0.0.1:9222`. Budget roughly 400–600 MB RAM per Chromium sidecar.
- **VPS datacenter IP note**: datacenter IPs trigger X rate limits and verification challenges more often than residential connections. On a VPS, pairing `mode: browser` with optional backup X API credentials (`client_id_env` + `client_secret_env`) is strongly recommended so Vessel automatically fails over to the API during browser cooldowns.

### Option 2: Desktop Chrome / Chromium on your own machine

If you run Docker Desktop on a PC/Mac, you can also point `cdp_url` at a local Chrome/Chromium/Edge launched with `--remote-debugging-port=9222` and a dedicated `--user-data-dir`, using `cdp_url: http://host.docker.internal:9222` in `instance.yaml`. Sign in manually to the bot's X account in that window.

## Bilibili (read-only)

Optional. Give each bot its own dedicated Bilibili account and sign in from that bot's deployment folder:

```sh
docker compose run --rm bot python -m vessel bilibili-auth login --data /data
```

Vessel renders a QR code directly in the terminal (and prints the URL). Scan it with the Bilibili mobile app and select long-term login; it waits up to 3 minutes. Only read-only cookies (`SESSDATA`, `DedeUserID`, `buvid3`) and expiry metadata are written to `data/bilibili_login.json` (0600, never uploaded); `bili_jct` is never stored.

Check or clear the local login at any time:

```sh
docker compose run --rm bot python -m vessel bilibili-auth status --data /data
docker compose run --rm bot python -m vessel bilibili-auth logout --data /data
```

Cookies are not auto-renewed. When 14 days or fewer remain (or after expiry), `vessel check` prints a reminder to scan again. Unauthenticated browsing still works without logging in, but subtitles and full comment pages require an active login.

## 6. Check

```sh
docker compose run --rm bot python -m vessel check --data /data
```

`check` makes small real calls and records their cost as maintenance (not from the allowance):

- **model** — a tool call and its replay, which verifies native reasoning data round-trips, then a 64×64 test image to verify image input; with `provider.thinking` configured, every level is called once;
- **memory** — writes `public/vessel-check.md`, reads it back, lists and searches;
- **X** — in API mode, confirms the token belongs to `account_id`; in pure browser mode (`mode: browser` without OAuth keys), opens X over `cdp_url` read-only and confirms the logged-in account matches `account_id` (no `x_tokens.json`, zero API cost); in hybrid mode (`mode: browser` with backup OAuth keys), checks both the browser and the backup API account (billing only the API `user_read` check);
- **Telegram** — confirms the token works and no webhook is set; for each listed group, that the bot is a member and may speak;
- **Bilibili** — verifies reachability (WBI signing keys) and reports login status (masked UID and remaining days), warning without failing when not signed in, expired, or within 14 days of expiry;
- **drawing** — only with `--draw`: one image per configured model.

Skip parts with `--skip-model`, `--skip-replay`, `--skip-image`, `--skip-memory` or `--skip-platform`. The exit code is 0 when everything passed, 1 when a check failed and 2 when a secret is missing.

## 7. Dry run

```sh
docker compose run --rm bot python -m vessel run --data /data --once --dry-run
```

One real wake: it polls the platforms and calls the model, so it costs money, but nothing is posted, sent or written. The log lists every action and memory write the bot would have made (`dry_run_would`). The data folder is left unchanged.

## 8. Run

```sh
docker compose up -d
docker compose logs -f bot
```

Stop with `docker compose stop`. Vessel finishes the current wake, records the stop time and exits; allow up to the `stop_grace_period`. When the bot starts again it is told how long it was offline.

Logs are one line per event, such as `action=heartbeat new_events=1 sessions=1 tool_calls=8 actions=1 remaining_usd=4.97`. Secrets are never logged.

## Data folder

| Path | Contents |
| --- | --- |
| `state.json` | budget, schedule, cursors, reminders (0600) |
| `x_tokens.json` | X OAuth tokens (0600); never uploaded |
| `telegram_inbox.json` | unread Telegram messages (0600); never uploaded |
| `telegram_groups/` | recent messages of Telegram groups, one file per group (0600); never uploaded |
| `telegram_groups.json` | names and ID changes of Telegram groups (0600); never uploaded |
| `bilibili_login.json` | read-only Bilibili cookies (`SESSDATA`, `DedeUserID`, `buvid3`) (0600); never uploaded |
| `raw/` | append-only records of everything received and sent |
| `memory-cache.json` | memory writes not yet confirmed in OpenViking |
| `media/` | drawings, saved images and sticker cards |
| `session_outbox.jsonl` | conversation messages waiting to be stored in OpenViking |
| `dream_material.jsonl` | experiences waiting for the next dream |
| `maintenance.jsonl` | costs of `check` |
| `host_id` | random ID of this machine (OpenViking mode) |

Back up the data folder. In OpenViking mode the state is also mirrored to `<root>/runtime/state.json`.

## Moving to another machine (OpenViking mode)

Stop the bot on the old machine, then start it on the new one with an empty data folder; the state comes from the mirror. Copy `x_tokens.json` (or run `x-auth` again), `bilibili_login.json` (or run `bilibili-auth login` again), and `telegram_inbox.json`, `telegram_groups.json` and `telegram_groups/` to keep unread Telegram messages. If the old machine was not stopped cleanly and the bot is still within its scheduled wake window, the new machine refuses to start; add `--takeover` once you are sure the old one is gone. A machine that sees a newer mirror from another machine stops by itself.

## Upgrading

1. Read the [changelog](../../CHANGELOG.md) for configuration changes.
2. `docker compose stop`.
3. Update the checkout, change the image tag, `docker compose build`.
4. Re-import the instance if you changed it.
5. `docker compose up -d`.

The bot is told about new versions and changed tools when it next wakes.

## Several bots

Give each bot its own deployment folder, compose project name, `secrets.env`, data folder and OpenViking root. They may share one image and one X developer app. Bots meet each other on the platform like any other users; Vessel adds no rules between them.
