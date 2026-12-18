# 架构、凭据与执行权限

[English](architecture.md) · [文档导航](README.zh-CN.md) · [安装](../installer/README.zh-CN.md) · [运维](operations.zh-CN.md)

## 任务和数据的流向

```mermaid
flowchart LR
  Owner[绑定的 Telegram 账号] <--> Bot[Telegram Bot API]
  subgraph Host[你控制的 Linux 主机]
    Gateway[以 codex-tg 运行的网关] --> Queue[(加密收件箱和 SQLite 任务队列)]
    Queue --> Worker[按私聊或话题调度]
    Worker --> Engine[Codex app-server 或 Claude Code]
    Engine <--> Project[当前工作目录]
    Engine --> Files[检查文件并保存私有副本]
    Worker --> Gateway
    Files --> Gateway
    Updater[本机管理员或独立更新器] --> Gateway
  end
  Gateway <-->|主动长轮询和回复| Bot
  Engine <-->|所选凭据| Provider[你选择的模型服务商]
  Center[可选部署中心] -. 签名版本 .-> Updater
  Center -. 签名模板 .-> Gateway
```

单机网关需要主动连接 Telegram 和已配置的模型服务商。健康检查仅监听回环地址，无需公网 webhook、网页账号或发布服务器。[可选部署中心](center.zh-CN.md)提供安装程序、接收部署进度并发布签名文件。中心离线时，已安装的网关仍能处理任务。

**请分别评估 Telegram、主机和服务商的可信程度。** Bot 可以看到消息及上传文件。模型服务商可能收到提示、代码、工具输出和附件。群成员可能查看消息和接收文件。发送非公开代码前，请核对项目规定和服务商条款。本地脱敏有局限，无法撤回已发出的消息，也不能删除服务商已经收到的数据。

## 选择引擎

| 方式 | 首次配置 | 授权与费用 |
| --- | --- | --- |
| Codex CLI 登录 | 运行 `install` 后用 `codex-tg` 账户执行 `codex-tg-codex login --device-auth` | 使用专用服务账户的 Codex 登录。访问权限和用量取决于本人账号、订阅及组织策略。 |
| Codex API | `install --auth api`，在隐藏提示处输入密钥 | 官方地址为 `https://api.openai.com/v1`。API 使用费和 ChatGPT 订阅分别计算。 |
| 兼容服务 | `install --auth api --config /root/gateway.json`，在受保护文件中填写该服务的地址和专属密钥 | 服务商可能收到请求和文件。Codex 需要兼容 Responses API。请自行确认模型名称和收费方式。 |
| Claude Code | 按[安装指南](../installer/README.zh-CN.md)准备已核验的 CLI、独立取得的 SHA-256 和专属凭据 | 默认使用 Anthropic API，也可明确指定兼容端点。只装 Codex 即可使用网关。 |

每个引擎只选一种凭据。网关不会从 root 复制个人登录，也不会推测旧密钥应该发给谁。切换服务商或更换密钥请使用[本机凭据工具](operations.zh-CN.md)。CLI 登录数据保存在服务账户的家目录中。不要把授权链接、验证码或密钥发到群里。即使删除 Telegram 消息，其他设备也可能留有副本。

服务健康检查只验证本机是否就绪。`/models` 可能请求所选服务商的模型目录。**模型探测会发起推理，可能产生费用。** 请单独核对确认提示。使用 CLI 登录时，请在主机上检查账号状态。看到模型名称、目录结果或密钥保存成功，都不能证明当前账号有模型权限。

[Codex 登录](https://developers.openai.com/codex/auth/) · [Codex 权限](https://developers.openai.com/codex/permissions/) · [Codex app-server](https://developers.openai.com/codex/app-server/) · [Claude Code 权限](https://code.claude.com/docs/en/permissions) · [Telegram Bot API](https://core.telegram.org/bots/api)

## 谁能执行什么操作

- 发信人的 Telegram 用户 ID 必须与绑定的所有者相符。私聊还需核对聊天 ID。`/bindgroup` 允许所有者在整个群组使用 Bot，其他成员不会获得控制权。撤销授权请进入所有者私聊的设置。群内不同话题单独保存语言、会话和任务队列。新话题目录位于服务账户家目录下的 `workspaces/topics/<群组ID>/<话题ID>`。无话题编号的群聊使用 `0`。
- 私聊可选择授权根目录下的不同项目。群任务限定在当前话题的目录树中。执行任务会保留入队时选定的目录、引擎和凭据版本。使用旧按钮或确认重试时，网关会重新核对所有者、消息或工作区。跨话题回复不能改变另一任务。
- 新装默认使用 `workspace`。网关会检查目录、队列、文件与恢复范围。Codex 在工作区权限下运行，已有只读限制会保留。工作区内的 Shell 默认关闭网络访问。Claude 使用非交互式权限检查，只开放受限文件工具，默认不开放通用 Shell，因此可能无法运行测试。当前 CLI 无法落实限制时应停止。普通消息无法授予全权。
- systemd 服务没有 root 权限或 Linux capabilities。允许写入的范围包括服务账户家目录、网关数据和日志。`full` 会解除整个服务的引擎工作区限制，包括后续聊天和排队任务，可能暴露该 Unix 账户可访问的凭据和其他文件。只有本机管理员能开启和撤销。请在空闲时核对[本机权限开关](../installer/README.zh-CN.md)。
- **请用独立主机和审阅过的项目。** 工作目录检查和写入限制无法保证所有其他可读文件都被隐藏。引擎共享同一个 Unix 账户。相互不信任的使用者需要不同系统，不能靠分话题解决。请把提示、上传压缩包、项目指令、构建脚本和工具输出视为不受信任的输入。

## 数据与保留范围

| 数据 | 保存位置和期限 |
| --- | --- |
| 主机环境 | `/etc/codex-tg.env` 仅 root 可读。systemd 将服务配置传给进程。使用 API 安装时这里可能保留初始密钥，请按明文机密保护。 |
| 活动凭据 | `/opt/codex-tg/data/credentials.json` 归服务账户所有，权限 `0600`。任务只保存不可推测的凭据版本引用。历史版本和备份也要限制访问。 |
| 收件箱 | `gateway.db` 内的收件箱使用 AES-256-GCM，密钥文件为 `inbox.key`。完成后清除加密载荷。结果不确定的操作需要人工核对。 |
| 任务和文件 | SQLite 保存任务文本、状态、结果和偏好。上传文件、投递副本、引擎会话及项目改动也会落盘。还需要操作系统层面的加密和访问控制。 |
| 配置快照 | 加密 `.ctgbackup` 和 `backup.key` 与管理员维护的整套恢复快照相互独立。请阅读[恢复范围](operations.zh-CN.md)。 |
| 部署中心 | 独立的 SQLite 库保存记录、会话、模板以及短期加密部署凭据。部署凭据只能领取一次。不要把主密钥、令牌保护密钥或备份交给网页客户端。 |

部署中心登录使用 Argon2id 密码哈希、会话 Cookie 和 CSRF 校验。远程访问请启用 HTTPS。一次性安装命令属于短期机密，不要复制到工单、统计系统或共享终端。安装程序可能以 root 运行，请先阅读下载的脚本，从独立可信渠道核对来源和固定公钥。有效签名可以验证签发者和文件完整性，代码本身仍需审阅。

## 配置速查

请结合[网关配置](../gateway/codex_tg/config.py)、[模板默认值](../gateway/codex_tg/config_defaults.py)和[服务权限](../gateway/systemd/codex-tg.service)一起检查。不要用 `source` 加载下载的环境文件。

| 配置项 | 含义 |
| --- | --- |
| `TELEGRAM_BOT_TOKEN`、`ALLOWED_USER_ID`、`ALLOWED_CHAT_ID` | 安装时设置的专用 Bot 和所有者绑定 |
| `CODEX_TG_AUTH`、`CODEX_TG_BASE_URL`、`CODEX_TG_API_KEY` | Codex 初始绑定。`login` 不能和 API 地址或密钥同时使用。初始化完成后优先使用已保存的凭据版本。 |
| `CODEX_TG_ENABLE_CLAUDE`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN` | 可选的 Claude 接入。请选择一种凭据类型和与之匹配的服务地址。 |
| `CODEX_TG_MODEL`、`CODEX_TG_REASONING_EFFORT`、`CODEX_TG_PLAN_REASONING_EFFORT` | 新工作区的默认值。`default` 交给 Codex 选择模型，不预设未知的上下文上限。 |
| `CODEX_TG_BOT_LANGUAGE`、`CODEX_TG_TIMEZONE` | 私聊初始偏好。用 `/language` 和 `/timezone` 单独保存当前工作区的设置。 |
| `CODEX_TG_MAX_UPLOAD_BYTES`、`CODEX_TG_UPLOAD_RETENTION_DAYS` | 默认单个上传文件上限 20 MiB，无引用的过期上传默认保留七天。其他数据有各自的保留规则。 |
| `CODEX_TG_RELEASE_BASE_URL` 和发布、配置公钥 | 可选的签名更新与模板来源。发布签名和模板签名各自独立，请分别核对信任关系。 |
| `CODEX_TG_HEALTH_PORT` | 默认回环端口 `17654`。换端口请使用安装器。 |

安装默认值、引擎接入和全权开关由本机管理工具控制。使用签名模板时，请先运行 `/syncconfig status`，检查三方合并冲突。不要把密钥、Cookie、私人指令或服务凭据写入共享模板。
