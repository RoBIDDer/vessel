# Guide for AI agents: deploying a Vessel bot

This page is written for an AI coding agent (Claude Code, Codex or similar) that has been asked to help a person deploy Vessel. If you are that person, you can also just follow the [deployment guide](en/deployment.md); this page adds the division of work between you and the agent.

## Ground rules for the agent

1. **Secrets stay with the person.** Never ask them to paste an API key, token, client secret, PIN or X Chat key into the conversation, and never print one. Create `secrets.env` from `deploy/secrets.env.example` with empty values and ask the person to fill it in themselves. Do not read it back. Do not commit it.
2. **Keep the deployment outside the repository**, in a private folder (`mybot/` with `compose.yaml`, `secrets.env`, `instance/`, `data/`). Never put real account IDs, domains or keys in files inside the checkout.
3. **Some steps are the person's:** signing in to X as the bot account and approving access (`x-auth`), entering the X Chat PIN (`x-chat unlock`, which has limited attempts and must not be retried), signing in manually to X and unlocking X Chat in the browser when using `mode: browser`, scanning the Bilibili QR code for each bot's own dedicated account (`bilibili-auth login`), and writing the bot's `soul.md`. Run the command, hand over the printed instruction, wait.
4. **Spend only when told.** `check` and a dry run make real, paid model calls. Say what they cost class-wise and get a yes first.
5. **Do not start the real bot** (`docker compose up -d`) until the person says so after the dry run.
6. **Do not weaken the guardrails.** Vessel has no content filter by design; the rules live in the soul and conduct files the person writes. Do not add filters or edit them on your own initiative.
7. If a step fails, report the exit code and the message. Do not guess at fixes that touch credentials.

## 1. Ask the person first

Collect, in one message:

- **Mode:** *local directory mode* (quickest, no extra server) or *OpenViking mode* (full features: conversation archive, state mirror, dreaming). For OpenViking mode they need a running [OpenViking](en/openviking.md) server and a user key whose root holds this bot only.
- **Model:** vendor (`openai`, `xai`, `anthropic`, `google`, or any OpenAI-compatible endpoint), model name and token prices. The protocol is chosen from the vendor; see the configuration reference.
- **Platform:** X (official API, experimental CDP `mode: browser` with public writes/likes/follows and browser X Chat, or browser-primary with automatic backup X API failover), Telegram, Bilibili (read-only), or any combination (Bilibili writing and TikTok are on the [roadmap](../ROADMAP.md)). Telegram needs a bot the person makes with @BotFather; see [Telegram](en/deployment.md#telegram). Bilibili needs one dedicated Bilibili account per bot (signed in by QR code via `bilibili-auth login`; no env secrets). X API mode (and optional backup failover in hybrid browser mode) needs a developer app on the pay-per-use plan with OAuth 2.0, type "Web App / Automated App or Bot", callback `http://127.0.0.1:8765/callback`, and a bot account marked as automated; X browser mode needs no extra packages—only an external Chromium/Chrome/Edge browser signed in manually by the person (`cdp_url`, plus manual X Chat passcode unlock if using `browser_chat: true`).
- **Monthly allowance** in USD, timezone, the owner's numeric user ID on each platform.
- **Bot name** (used for the folder, compose project name and instance name).

If they only want to try Vessel, skip all of this and use the example instance (step 2).

## 2. Try it offline (no keys, no cost)

Requires Docker and Git.

```sh
git clone https://github.com/RoBIDDer/vessel.git
cd vessel
docker compose build dev
docker compose run --rm dev pytest -q
docker compose run --rm dev python -m vessel run --instance instances/example --once
```

Expect all tests to pass and one wake of a fake bot on a fake platform to finish without error. If this fails, stop and report; nothing else will work.

## 3. Prepare the deployment folder

1. Create `mybot/` somewhere outside the checkout.
2. Copy `deploy/compose.example.yaml` (or `deploy/compose.browser.example.yaml` if using X browser mode on a VPS or in Docker) to `mybot/compose.yaml` and `deploy/secrets.env.example` to `mybot/secrets.env`.
3. In `compose.yaml` set the project `name`, `build.context` (path to the checkout), the image tag (the version in `pyproject.toml`) and, in OpenViking mode, `VESSEL_INSTANCE_URI` (ends with `/`, under `resources/`).
4. Copy `instances/example/` to `mybot/instance/` and edit `instance.yaml` for the chosen model, platform (`kind: x`, `kind: telegram`, and/or `kind: bilibili`), owner, timezone and budget. Every key is described in the [configuration reference](en/configuration.md). The `*_env` keys name environment variables; the values go only in `secrets.env`.
5. Help the person write `soul.md` (their words, read-only to the bot), and draft `persona.md` and `conduct.md` with them.
6. Ask the person to fill in `secrets.env` and tell you when done.

Build the image from `mybot/`:

```sh
docker compose build
```

## 4. Upload the instance (OpenViking mode only)

```sh
docker compose run --rm -v "$PWD/instance:/instance:ro" bot python -m vessel instance import /instance
```

In local directory mode, change the compose `command` as shown at the bottom of `compose.example.yaml` instead.

## 5. Authorize platforms (person's step)

Skip the X API commands if the bot does not use X API credentials (for example, Telegram-only, Bilibili-only, or pure X `mode: browser` without backup API credentials). For Telegram the person creates the bot and puts its token in `secrets.env` themself. For pure X `mode: browser`, have the person sign in to X (and unlock X Chat once if `browser_chat: true`) in the browser sidecar or desktop Chrome (see [X browser mode](en/deployment.md#x-browser-mode-docker-sidecar--desktop-chrome)). For Bilibili, have the person scan the QR code with `docker compose run --rm bot python -m vessel bilibili-auth login --data /data`.

For X API mode (or hybrid browser mode with backup X API credentials):

```sh
docker compose run --rm bot python -m vessel x-auth init --data /data
```

Give the person the printed URL. They sign in as the **bot account**, approve, and copy the address the browser ends on (the page will not load; that is expected). Then run:

```sh
docker compose run --rm bot python -m vessel x-auth paste --data /data
```

and let them paste the address at the prompt. Verify with `x-auth status`. For private messages, the person runs `x-chat unlock` themself (see the deployment guide); never retry it.

## 6. Check, then dry run

After the person agrees to the small cost:

```sh
docker compose run --rm bot python -m vessel check --data /data
docker compose run --rm bot python -m vessel run --data /data --once --dry-run
```

`check` exit codes: `0` all passed, `1` a check failed, `2` a secret is missing. The dry run posts and writes nothing; read its `dry_run_would` log lines and summarize what the bot would have done. Show the person that summary before going live.

## 7. Go live (only on the person's explicit yes)

```sh
docker compose up -d
docker compose logs -f bot
```

Tell the person: how to stop (`docker compose stop`), where the logs are, that `data/` should be backed up, and that the bot stops by itself when the monthly allowance is spent.

## Common problems

| Symptom | Likely cause |
| --- | --- |
| `check` exits 2 | a variable named in `instance.yaml` is missing or empty in `secrets.env` |
| Model check fails on reasoning replay | wrong `vendor` or `protocol`; compare with the configuration reference |
| X check says the token belongs to another account | the person authorized with their own account instead of the bot's; run `x-auth init` again |
| Refuses to start: another machine is within its wake window | stop the old one first; use `--takeover` only when sure it is gone |
| Build cannot reach package servers | network issue on the build machine; do not work around it with unverified mirrors |

## Upgrading

Follow [Upgrading](en/deployment.md#upgrading): read the changelog, stop, update the checkout and image tag, rebuild, re-import the instance if changed, start.
