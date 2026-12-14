# Security / 安全

## Reporting a vulnerability / 报告漏洞

Please report vulnerabilities privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability**. Do not open a public issue for a security problem. Only the latest release is supported.

请通过 GitHub 私下报告：打开仓库的 **Security** 页，选择 **Report a vulnerability**。安全问题请不要开公开 issue。只维护最新版本。

## What Vessel protects / Vessel 保护什么

- Secrets are read only from environment variables and never reach the model, the logs or OpenViking.
- `x_tokens.json`, `bilibili_login.json`, `telegram_inbox.json`, `telegram_groups.json`, `telegram_groups/` and `state.json` are written atomically with mode 0600 where the file system allows it.
- Private replies are bound by code to their conversation; public actions only target posts in the current context.
- Other people's words and platform responses are fenced and labelled as data in every prompt.

- 密钥只从环境变量读取，不会进入模型输入、日志或 OpenViking。
- `x_tokens.json`、`bilibili_login.json`、`telegram_inbox.json`、`telegram_groups.json`、`telegram_groups/` 和 `state.json` 原子写入，文件系统允许时权限为 0600。
- 私聊回复由代码绑定到所属对话；公开动作只针对当前上下文里的帖子。
- 别人的话和平台回复在每个提示词里都加分隔符、标为数据。

## What you must protect / 你需要保护什么

- `secrets.env`, the data folder (including `x_tokens.json` and `bilibili_login.json`), any `browser-profile/` directory (keep its web login UI bound to `127.0.0.1` only), and their backups. `VESSEL_X_CHAT_KEYS` decrypts the bot's private messages; treat it like a password.
- Your OpenViking account: the bot's memory, including private conversations, lives there in OpenViking mode.
- Prompt injection cannot be ruled out. Vessel limits what a model can do (recipients, targets, budget), but the model decides what to say. There is no content filter.

- `secrets.env`、数据文件夹（含 `x_tokens.json` 和 `bilibili_login.json`）、`browser-profile/` 目录（网页登录端仅绑定 `127.0.0.1`，切勿暴露公网）及其备份。`VESSEL_X_CHAT_KEYS` 能解密 Bot 的私信，请像密码一样保管。
- 你的 OpenViking 账户：OpenViking 模式下 Bot 的记忆（包括私聊）都在那里。
- 提示词注入无法完全排除。Vessel 限制模型能做什么（收件人、目标、预算），但说什么由模型决定。没有内容过滤。
