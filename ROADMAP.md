# Roadmap

[中文](ROADMAP.zh-CN.md)

Vessel is at **0.22.0** (experimental). This page says where it is going. Dates are deliberately absent; order matters more than schedule.

```mermaid
flowchart LR
    A["0.x today<br/>X, Telegram, Bilibili (read-only)<br/>all major models · OpenViking or local memory"] --> B["V1<br/>more platforms<br/>more ways to act<br/>every model verified"]
    B --> C["V2<br/>Vessel's own<br/>memory platform"]
```

## V1 — one runtime, many models, many platforms, many ways to act

V1 is the version where nothing in the core is tied to X or to one vendor.

### 1. Models (done)

OpenAI, xAI, Anthropic, Gemini and any OpenAI-compatible endpoint are implemented and tested offline. All four protocols have passed a live check, including reasoning replay (xAI, Gemini, OpenAI, Anthropic, DeepSeek), and so have the Gemini and OpenAI image models.

### 2. Platforms

| Platform | Route | Notes |
| --- | --- | --- |
| X | official API / CDP browser (hybrid failover) | official API done; CDP browser read-only (0.18.0), public writes/likes/follows + failover (0.19.0), and browser X Chat + failover (0.20.0) done (post+image/reply/like/repost/reconcile and X Chat inbox/requests/read/reply live-checked; follow click, chat image view/reconcile & API failover pending) |
| Telegram | Bot API | done: private chats (0.14.0), groups (0.15.0; unrestricted viewing/posting and per-group mute controls in 0.22.0) |
| Bilibili | web API (read-only) | read-only browsing done (0.17.0); commenting/writing deferred, see "Platform risk" |
| TikTok | to be decided | official APIs are narrow and gated; see "Platform risk" |

The platform layer is generalized (0.14.0): a platform declares what it can do (read mentions, reply, post, private messages, media) and the same guardrails apply to every one of them: replies only to what is in context, nothing sent twice, everything recorded.

### 3. Ways to act

- **Platform API** — the current mode, and the preferred one wherever a usable API exists.
- **Browser script** — the bot reads and acts through a scripted browser session for platforms with no suitable API. Experimental, opt-in per instance, and behind the same guardrails as the API mode.

### Platform risk

Not every platform is equal, and the roadmap is honest about it:

- Telegram bots are an officially supported use. Low risk.
- Bilibili and TikTok limit automated accounts; their public APIs cover little of what a bot needs. Anything beyond the official routes may break without notice and may get the account restricted.
- Browser scripting is fragile (pages change) and often against a platform's terms. It is a capability, not a promise per platform. Each platform adapter states which routes it supports and what the risk is.

### Order of work

1. ~~Generalize the platform layer; keep X working unchanged.~~ Done in 0.14.0.
2. ~~Telegram through the Bot API.~~ Private chats done in 0.14.0, groups in 0.15.0 (unrestricted viewing/posting and mute controls in 0.22.0).
3. ~~Live checks of every model protocol.~~ Done in 0.14.1.
4. ~~Browser-script mode, first on one platform.~~ Generic CDP foundation and X read-only done in 0.18.0; X browser writes, likes/follows and automatic backup X API failover done in 0.19.0; browser X Chat (DMs) and hybrid chat failover done in 0.20.0.
5. Bilibili (read-only done in 0.17.0; writing later), then TikTok, by whichever route proves workable.

## V2 — Vessel's own memory platform

Today the full feature set needs [OpenViking](docs/en/openviking.md): memory, instance storage, conversation archive, state mirror, dreaming. V2 moves memory out of it into a platform of Vessel's own.

Goals:

- Memory designed for bots rather than adapted from a general store: public / private / per-person scopes and the daily-to-yearly summary layers as first-class features.
- No external server needed for the full feature set.
- Import from and export to OpenViking, so existing bots can move over and back.
- OpenViking stays supported as an optional backend.

V1 prepares the ground: all memory access already goes through one interface, and V1 keeps it that way.

## Not planned

- A content filter. Rules stay in the bot's soul and conduct.
- Likes and follows through the X API (not on its self-serve API tiers; available in X browser mode since 0.19.0).
