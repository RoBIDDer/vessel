# 部署

[English](../en/deployment.md)

Vessel 一个进程运行一个 Bot，通常一个 Bot 一个 Docker 容器。主机上只需要 Docker，Python 只在镜像里用。

## 1. 选择模式

| | 本地目录模式 | OpenViking 模式 |
| --- | --- | --- |
| 实例文件 | 主机上的一个文件夹 | OpenViking 里的 `<根目录>/instance/` |
| 启动命令 | `vessel run --instance <目录>` | `vessel run --data <目录>` |
| 记忆 | 本地文件或 OpenViking | OpenViking |
| 对话存进 OpenViking 会话 | 否 | 是（只存档，不自动提炼） |
| 状态镜像、换机器 | 否 | 是 |
| 做梦（印象和习惯） | 否 | 是 |

OpenViking 模式功能最全。本地目录模式适合先试用。

## 2. 准备账号和密钥

- **模型**：API 密钥，以及该模型的单价。
- **X**：API 模式（或混合网页模式的备用 API）需要按量付费的开发者应用，开启 OAuth 2.0，类型选「Web App / Automated App or Bot」，回调地址填 `http://127.0.0.1:8765/callback`（或你配置的 `redirect_uri`）。在 X 设置里把 Bot 账号标为自动化账号。多个 Bot 可以共用一个开发者应用，各自用自己的账号授权。纯网页模式（`mode: browser` 且不配 OAuth）不需要开发者应用，只需为每个 Bot 准备一个手动登录的独立浏览器（见 [X 网页脚本模式](#x-网页脚本模式docker-边车与桌面-chrome)）。
- **Telegram**：用 [@BotFather](https://t.me/BotFather) 建一个机器人（见 [Telegram](#telegram)）。
- **Bilibili**（可选，只读）：每个 Bot 独立准备一个专用 B 站账号，用 `vessel bilibili-auth login` 本地扫码登录，不需要环境变量密钥（见 [Bilibili（只读）](#bilibili只读)）。
- **OpenViking**（OpenViking 模式）：一个用户和 API 密钥，它的根目录只给这个 Bot 用。要做梦的话，在账户上开启记忆提炼。
- **画图模型**（可选）：`images.models` 里各家厂商的 API 密钥。

## 3. 建部署文件夹

每个 Bot 的部署放在仓库外面一个私有文件夹里：

```
mybot/
  compose.yaml        # 来自 deploy/compose.example.yaml（X 网页模式可用 deploy/compose.browser.example.yaml）
  secrets.env         # 来自 deploy/secrets.env.example
  instance/           # instance.yaml、soul.md、persona.md、conduct.md ……
  data/               # Vessel 自动创建
```

编辑 `compose.yaml`：项目名 `name`、`build.context`（你的仓库目录）、镜像标签、`VESSEL_INSTANCE_URI`。填好 `secrets.env`。实例文件可以从 `instances/example/` 和[配置参考](configuration.md)开始写。

构建镜像：

```sh
docker compose build
```

## 4. 上传实例（OpenViking 模式）

```sh
docker compose run --rm -v "$PWD/instance:/instance:ro" bot python -m vessel instance import /instance
```

每个文件写完都会读回比对，全部一致才报告导入已确认。已有的文件不会被覆盖，除非加 `--force`。改了实例后用同一条命令加 `--force` 重新导入；改了 `instance.yaml` 还要重启 Bot。

## 5. X 授权

```sh
docker compose run --rm bot python -m vessel x-auth init --data /data
```

打开打印出来的网址，**用 Bot 的账号**登录并同意授权。浏览器会跳到回调地址，页面打不开是正常的。把地址栏里的完整网址复制下来，粘贴给：

```sh
docker compose run --rm bot python -m vessel x-auth paste --data /data
```

令牌保存在 `data/x_tokens.json`（权限 0600），会自动刷新。`x-auth status` 显示令牌是否存在、授权了哪些权限。

### 私信（X Chat）

X 的私信是端到端加密的。如果 Bot 账号已经开通 X Chat 并设置了 PIN，解锁一次它的密钥：

```sh
docker compose run --rm -v "$PWD:/secrets" bot python -m vessel x-chat unlock --data /data --append-env /secrets/secrets.env
```

这里挂载整个部署文件夹而不是单个文件，因为 `secrets.env` 会被原子替换。PIN 只问一次；PIN 的尝试次数有限，所以命令出错后不会重试。成功后会在 `secrets.env` 末尾追加 `VESSEL_X_CHAT_KEYS` 和 `VESSEL_X_CHAT_KEY_VERSION`；再在 `x` 适配器里加上 `chat_keys_env` 和 `chat_key_version_env`，重新导入实例并重启。这两个值要像密码一样保管：它们能解密 Bot 的私信。

### Telegram

1. 在 Telegram 里打开 **@BotFather**（用户名必须一字不差，带蓝色认证标），发 `/newbot`，按提示建好。每个 Vessel Bot 要有自己的 Telegram 机器人：一个令牌同一时间只能有一个程序收信。
2. 不打算让 Bot 进群的话，发 `/setjoingroups`，选 *Disable*。要进群见 [Telegram 群聊](#telegram-群聊)。
3. 把令牌填进 `secrets.env` 的 `TELEGRAM_BOT_TOKEN`。谁拿到令牌谁就能冒充这个 Bot；万一泄露，给 @BotFather 发 `/revoke` 换新的。
4. 在 `instance.yaml` 里加上 `telegram` 适配器（[配置](configuration.md#telegram)），重新导入实例并重启。
5. 给你的 Bot 发一条消息，再把你自己的数字 ID 填到 `owner.telegram`。下次收信后，`data/telegram_inbox.json` 里能看到你的 ID。

需要知道的：

- 和 Telegram 机器人的聊天不是端到端加密的。
- 谁都能给 Bot 发消息，理不理由它决定。没给它发过消息的人，它没法主动找。
- Vessel 停了超过 24 小时，期间更早的消息会丢。

### Telegram 群聊

可选。在群里，@ 它（`@your_bot`）或者回复它的消息，就是叫它。它不会因此被叫醒：下次醒来看到有人叫它，自己决定往前往后看多少（各最多 100 条），再回复在那条消息下面。没人叫它，它不说话。

1. 给 @BotFather 发 `/setprivacy`，选 *Disable*。不关的话，Telegram 只让 Bot 看到叫它的那几条，看不到前后文。
2. 在 [`telegram` 适配器](configuration.md#telegram)里写上 `groups: all`，重新导入实例并重启。
3. 把 Bot 拉进群。已经在群里的，先移出再拉进来，第 1 步才会生效。以后再进别的群，只做这一步就行。

谁都能把 Bot 拉进群，它在群里看的内容会花零花钱。想管住的话：

- 给 @BotFather 发 `/setjoingroups`，选 *Disable*：已经进的群照常，不能再被拉进新的群。
- 用 [`blocked_groups`](configuration.md#telegram) 忽略某一个群。
- `groups` 不写 `all`，只列允许的群号。

群号就是 `data/telegram_groups/` 里那个群的文件名。用列表时，没列出来的群会在 `vessel check --skip-model` 里显示成 `also seen in group -100… "群名"`。

需要知道的：

- 请告诉群友：群里有个 Bot 能看到消息。它参加的群，消息会在你的机器上留 7 天；只有 Bot 真正打开看过的才会发给模型，并存进它的记忆 `groups/telegram-<群号>/`。
- 收消息不花钱。Bot 看的内容和平时聊天一样算零花钱，群太热闹可能很快用完。
- 在 Telegram 上，Bot 之间互相看不到对方的消息。

## X 网页脚本模式（Docker 边车与桌面 Chrome）

可选。你可以让 Bot 通过已登录的 Chromium 浏览器经 CDP 操作 X（`adapters.x.mode: browser`），既可单独使用，也可作为「网页主用 + 备用 X API 自动切换」的主通道。Vessel 镜像本身不加任何额外依赖；**每个启用网页模式的 Bot 需要各自独立的浏览器**。

### 方式一：Docker Chromium 边车（无显示器 VPS 推荐）

使用 [deploy/compose.browser.example.yaml](../../deploy/compose.browser.example.yaml) 作为该 Bot 的 `compose.yaml`。它把 `bot` 和 `lscr.io/linuxserver/chromium:latest` 边车（支持 `amd64` / `arm64`）配对，在虚拟显示器（Xvfb）里运行完整 Chromium，并提供按需打开的网页登录界面：

- `bot` 使用 `network_mode: "service:browser"` 共享边车网络命名空间，因此在 `instance.yaml` 中直接写 `cdp_url: http://127.0.0.1:9222` 即可，CDP `9222` 端口不会暴露到宿主机或公网。模板已开启 `RESTART_APP: "true"`，即使误点关闭内部 Chromium 窗口，容器内也会自动重新拉起浏览器，且不会中断 `bot` 的共享网络。
- Cookie 与 X 登录态持久化在 `./browser-profile` 目录中（不会上传；请像 `./data` 一样保护目录权限）。
- 先启动浏览器边车：
  ```sh
  docker compose up -d browser
  ```
- 在无显示器的 VPS 上，通过 SSH 端口转发访问仅绑定 `127.0.0.1` 的网页登录端（切勿把 `3000` 端口暴露到 `0.0.0.0`）：
  ```sh
  ssh -L 3000:127.0.0.1:3000 user@your-vps
  ```
  在本机浏览器打开 `http://127.0.0.1:3000`，手动登录该 Bot 的 X 账号（含 2FA 或人机验证）；如使用网页 X Chat 私信（`browser_chat: true`），顺手打开一次 `https://x.com/i/chat` 手动输入一次 X Chat PIN 解锁，登录完成后关闭 SSH 隧道即可。以后万一遇到登录失效、验证页或 PIN 重新锁定，再次用同一条 SSH 隧道连上去手动处理即可。
- 同机运行多个 Bot 时：每个 Bot 独立目录、唯一 Compose `name`、独立 `./browser-profile` 与不同的本机回环登录端口（如 `127.0.0.1:3001:3000`、`127.0.0.1:3002:3000`）；各自 `instance.yaml` 里的 `cdp_url` 统一保持 `http://127.0.0.1:9222`。每个 Chromium 边车约占 400–600 MB 内存。
- **VPS 机房 IP 提示**：数据中心 IP 比家宽更容易触发 X 的 429 或验证页，在 VPS 上强烈建议同时配置备用 X API 凭据（`client_id_env` + `client_secret_env`），浏览器触发冷却时自动切到备用 API，不中断运行。

### 方式二：本机桌面 Chrome / Chromium

如果在个人电脑上用 Docker Desktop，也可以在本机直接用 `--remote-debugging-port=9222` 加独立 `--user-data-dir` 启动 Chrome/Chromium/Edge，手动登录 Bot 的 X 账号，然后在 `instance.yaml` 里填 `cdp_url: http://host.docker.internal:9222`。

## Bilibili（只读）

可选。为每个 Bot 准备各自独立的专用 B 站账号，在该 Bot 的部署文件夹里扫码登录：

```sh
docker compose run --rm bot python -m vessel bilibili-auth login --data /data
```

Vessel 会在终端直接画出二维码（并打印网址）。用手机 B 站扫码并选「长期登录」，最多等待 3 分钟。本地只把只读所需 Cookie（`SESSDATA`、`DedeUserID`、`buvid3`）和到期时间写进 `data/bilibili_login.json`（0600，不上传）；绝不保存 `bili_jct`。

随时可以查看或清除本机登录：

```sh
docker compose run --rm bot python -m vessel bilibili-auth status --data /data
docker compose run --rm bot python -m vessel bilibili-auth logout --data /data
```

不做自动续期。剩余不超过 14 天或已过期时，`vessel check` 会提醒重新扫码。未登录也能启动并搜索、看热门、看视频信息和封面，但读字幕和完整评论翻页需要有效登录。

## 6. 自检

```sh
docker compose run --rm bot python -m vessel check --data /data
```

`check` 会做几次小额的真实调用，费用记为维护费（不占零花钱）：

- **模型**：一次工具调用及其回放，验证原生推理数据能正确往返；再发一张 64×64 的测试图，验证能看图；配置了 `provider.thinking` 时，每一档都调用一次；
- **记忆**：写 `public/vessel-check.md`，读回、列目录、搜索；
- **X**：API 模式下确认令牌属于 `account_id`；纯网页脚本模式（`mode: browser` 且未配 OAuth 凭据）下通过 `cdp_url` 只读检查当前登录账号是否与 `account_id` 一致（不查 `x_tokens.json`，不记 API 费用）；混合模式（`mode: browser` 且配有备用 OAuth 凭据）下同时核对浏览器与备用 API 两个账号（仅 API 身份查询计维护费）；
- **Telegram**：确认令牌可用，并且没有设 webhook；列出来的每个群，确认 Bot 在群里、能说话；
- **Bilibili**：确认能连上 B 站并取得 WBI 密钥，并报告登录状态（昵称、UID 后 4 位、剩余天数）；未登录、快过期（≤ 14 天）或已过期只作提醒，不算失败；
- **画图**：只有加 `--draw` 才做，每个画图模型画一张。

可以用 `--skip-model`、`--skip-replay`、`--skip-image`、`--skip-memory`、`--skip-platform` 跳过部分检查。全部通过退出码为 0，有检查失败为 1，缺少密钥为 2。

## 7. 试运行

```sh
docker compose run --rm bot python -m vessel run --data /data --once --dry-run
```

真实地醒来一次：会轮询平台、调用模型，所以会花钱；但不会发帖、发消息或写入任何东西。日志会列出 Bot 本来要做的每个动作和每次记忆写入（`dry_run_would`）。数据文件夹保持不变。

## 8. 运行

```sh
docker compose up -d
docker compose logs -f bot
```

用 `docker compose stop` 停止。Vessel 会做完当前这次醒来、记下停止时间再退出，最多等 `stop_grace_period`。再次启动时，Bot 会被告知下线了多久。

日志每个事件一行，例如 `action=heartbeat new_events=1 sessions=1 tool_calls=8 actions=1 remaining_usd=4.97`。密钥不会写进日志。

## 数据文件夹

| 路径 | 内容 |
| --- | --- |
| `state.json` | 预算、作息安排、游标、提醒（0600） |
| `x_tokens.json` | X 的 OAuth 令牌（0600）；不会上传 |
| `telegram_inbox.json` | 还没读的 Telegram 消息（0600）；不会上传 |
| `telegram_groups/` | Telegram 群最近的消息，一个群一个文件（0600）；不会上传 |
| `telegram_groups.json` | Telegram 群的名字和群号变化（0600）；不会上传 |
| `bilibili_login.json` | B 站只读 Cookie（`SESSDATA`、`DedeUserID`、`buvid3`）（0600）；不会上传 |
| `raw/` | 收到和发出的一切的只追加记录 |
| `memory-cache.json` | 还没在 OpenViking 确认的记忆写入 |
| `media/` | 画的图、收藏的图和表情包卡片 |
| `session_outbox.jsonl` | 等待存进 OpenViking 会话的对话消息 |
| `dream_material.jsonl` | 等待下次做梦的经历 |
| `maintenance.jsonl` | `check` 的费用 |
| `host_id` | 本机的随机 ID（OpenViking 模式） |

请备份数据文件夹。OpenViking 模式下状态还会镜像到 `<根目录>/runtime/state.json`。

## 换机器（OpenViking 模式）

先在旧机器上停止 Bot，再在新机器上用空的数据文件夹启动，状态会从镜像恢复。把 `x_tokens.json` 拷过去（或者重新运行 `x-auth`），把 `bilibili_login.json` 拷过去（或重新 `bilibili-auth login`）；想保留没读的 Telegram 消息，再拷 `telegram_inbox.json`、`telegram_groups.json` 和 `telegram_groups/`。如果旧机器没有正常停止，而 Bot 还在它安排的醒来时间窗口内，新机器会拒绝启动；确认旧机器已经不在运行后，加一次 `--takeover`。发现别的机器写了更新的镜像时，本机会自己停下。

## 升级

1. 先看[更新日志](../../CHANGELOG.md)里的配置变化。
2. `docker compose stop`。
3. 更新仓库、改镜像标签、`docker compose build`。
4. 如果改了实例，重新导入。
5. `docker compose up -d`。

Bot 下次醒来时会被告知新版本和工具变化。

## 多个 Bot

每个 Bot 各用自己的部署文件夹、compose 项目名、`secrets.env`、数据文件夹和 OpenViking 根目录。它们可以共用一个镜像和一个 X 开发者应用。Bot 之间在平台上像普通用户一样相处，Vessel 不在它们之间另加规则。
