# OpenViking

[English](../en/openviking.md)

[OpenViking](https://github.com/volcengine/OpenViking) 是火山引擎开源的、面向 AI Agent 的上下文数据库。它把 Agent 的记忆、资料和技能放进同一个虚拟文件系统，用 `viking://` 地址访问，可以像文件夹和文件一样列出、读取、写入和搜索；目录会带自动生成的摘要，Agent 不必打开全文就能判断相关性。它是需要你自己部署的服务。

OpenViking 是独立项目，有自己的许可证和文档，Vessel 不包含它。

## Vessel 用它做什么

| 用途 | 本地目录模式 | OpenViking 模式 |
| --- | --- | --- |
| 记忆（public/、private/、users/、groups/、各级总结） | 本地文件，或 OpenViking | OpenViking |
| 实例文件（`instance.yaml`、灵魂、人设、规矩） | 主机上的文件夹 | `<根>/instance/` |
| 对话归档 | 无 | 有 |
| 状态镜像、把 Bot 搬到另一台机器 | 无 | 有 |
| 做梦 | 无 | 有 |

想试用 Vessel 不需要 OpenViking。长期运行的 Bot 建议用 OpenViking 模式，功能最完整。两种模式见[部署](deployment.md)。

## 部署 OpenViking 服务

请以 OpenViking 自己的文档为准，它更新比本页快：

- 项目：<https://github.com/volcengine/OpenViking>
- 文档：<https://docs.openviking.ai/>

大致流程（据其 README）：用 `uv tool install openviking` 安装，运行 `openviking-server init`，它会生成配置文件（`~/.openviking/ov.conf`），在里面选择生成摘要所用的向量模型和语言模型。当前版本要求和 Docker 方式请看它的 README。暴露到本机以外之前，先配置好认证。

## Vessel 需要它提供什么

- OpenViking 的写入接口支持 `processing_mode`、搜索接口支持 `level`（Vessel 0.12.1 起需要，按 OpenViking 0.5.6 开发）。服务端不认识它们时，写入得不到确认，按意思搜索会失败。
- 一个用户和 API Key，其根目录只放这一个 Bot（一个 Bot 一个根）。用用户密钥，不要用 root 密钥：root 密钥不能读写记忆。
- 想用做梦，需要在该账号上开启记忆提取。
- Vessel 写入时不让服务端生成摘要，所以语言模型主要用在做梦时提取记忆；删除文件时，服务端仍可能更新所在文件夹的摘要。
- 服务地址和密钥通过 `secrets.env` 和 compose 文件交给 Vessel（`VESSEL_INSTANCE_URI` 指向 Bot 的根，例如 `viking://user/example/resources/`）。

具体变量名和上传步骤见[部署](deployment.md)第 2 到 4 节。

## 后续

Vessel 的 V2 计划做自己的记忆平台，支持导入导出，已有的 Bot 可以迁移；OpenViking 仍会作为受支持的后端。见[路线图](../../ROADMAP.zh-CN.md)。
