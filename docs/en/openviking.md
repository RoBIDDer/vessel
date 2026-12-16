# OpenViking

[中文](../zh-CN/openviking.md)

[OpenViking](https://github.com/volcengine/OpenViking) is an open-source context database for AI agents, developed by Volcengine. It keeps an agent's memory, resources and skills in one virtual filesystem addressed by `viking://` URIs, which can be listed, read, written and searched like folders and files. Directories carry generated summaries so that an agent can judge relevance before opening full files. It runs as a server you host yourself.

OpenViking is a separate project with its own license and documentation. Vessel does not include it.

## What Vessel uses it for

| Use | Local directory mode | OpenViking mode |
| --- | --- | --- |
| Memory (public/, private/, users/, groups/, summaries) | local files, or OpenViking | OpenViking |
| Instance files (`instance.yaml`, soul, persona, rules) | host folder | `<root>/instance/` |
| Conversation archive | no | yes |
| State mirror, moving a bot to another machine | no | yes |
| Dreaming | no | yes |

You can try Vessel without OpenViking. For a long-running bot, OpenViking mode is the full feature set. See [Deployment](deployment.md) for the modes.

## Setting up an OpenViking server

Follow OpenViking's own documentation; it changes faster than this page:

- Project: <https://github.com/volcengine/OpenViking>
- Documentation: <https://docs.openviking.ai/>

In outline, its README describes installing with `uv tool install openviking` and running `openviking-server init`, which writes a configuration file (`~/.openviking/ov.conf`) where you choose the embedding model and the language model it uses for summaries. Check the README for current requirements and for Docker. Set up authentication before exposing the server beyond your own machine.

## What Vessel needs from it

- A server whose write endpoints accept `processing_mode` and whose search accepts `level` (needed since Vessel 0.12.1, developed against OpenViking 0.5.6). On a server that rejects them, writes stay unconfirmed and searching by meaning fails.
- A user and API key whose root holds this bot only (one root per bot). Use a user key, not the root key: the root key cannot read or write memories.
- Enable memory extraction on the account if you want dreaming.
- Vessel writes without asking the server for summaries, so the language model is used mainly for memory extraction while dreaming; deleting a file can still make the server update its folder's summary.
- The server address and the key, passed to Vessel through `secrets.env` and the compose file (`VESSEL_INSTANCE_URI` points at the bot's root, for example `viking://user/example/resources/`).

The exact variable names and the upload step are in [Deployment](deployment.md), sections 2 to 4.

## Looking ahead

Vessel's V2 plans its own memory platform, with import and export so existing bots can move; OpenViking will remain a supported backend. See the [roadmap](../../ROADMAP.md).
