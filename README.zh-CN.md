# Codex TG

**在 Telegram 管理自己服务器上的编程代理。** 发出维护任务，在同一张进度卡上跟踪执行，再从原聊天收取测试报告。

[English](README.md) · [单机安装](installer/README.zh-CN.md) · [Telegram 命令速查](docs/telegram.zh-CN.md) · [从 v3 升级](docs/operations.zh-CN.md) · [参与贡献](CONTRIBUTING.zh-CN.md) · [MIT 许可证](LICENSE)

## 先在本机试用

已安装 [uv](https://docs.astral.sh/uv/) 时，用普通用户在这份源码的根目录执行一条命令。

```sh
uv run --no-project --python 3.12 --with-requirements requirements-center.lock python -IB -X utf8 scripts/demo.py --lang zh-CN
```

打开终端打印的 `127.0.0.1` 地址，点击**提交任务**。你会看到三项测试中有一项失败，检查一行代码的补丁，等三项全部通过后下载报告。**Telegram 和代理为模拟，Python 在临时副本中真实执行两轮测试。** 首次启动可能需要下载 Python 和依赖。演示本身无需账号或密钥，不访问外部网络。点击**停止演示**或按 Ctrl+C 即可清理，15 分钟后也会自动退出。

![本地演示实测，展示 Telegram 进度卡、修复前后的测试结果、实际补丁与下载报告](docs/assets/demo-zh-CN.png)

[不用 uv，直接用 Python 启动](docs/demo.zh-CN.md) · [阅读样例并复现结果](examples/maintenance/README.zh-CN.md) · [查看英文界面](docs/assets/demo-en.png)

## 选择使用方式

| 使用场景 | 从哪里开始 | 准备条件 |
| --- | --- | --- |
| 在电脑上了解完整流程 | [本地演示](docs/demo.zh-CN.md) | Python 3.10 及以上与部署中心依赖，或直接用上方命令 |
| 在自己的服务器上执行任务 | [安装单机网关](installer/README.zh-CN.md) | 独立的 systemd Linux 主机、专用 Telegram Bot、所有者账号和已配置的引擎 |
| 给多台主机分发签名版本 | [可选部署中心](docs/center.zh-CN.md) | 自己管理的 HTTPS 地址、签名密钥和管理员 |

**[v4.0.0](https://github.com/hdd290187-web/codex-tg-deploy/releases/tag/v4.0.0) 已正式发布。** 旧版的服务账户和执行权限与当前版本不同。已有网关请先阅读[迁移和恢复指南](docs/operations.zh-CN.md)，再改动文件。本机源码可能与发布版不同，请使用与本机源码匹配的操作说明。

### 执行第一个真实任务

1. 先阅读[单机安装器](installer/self_host.py)和[网关依赖锁](gateway/requirements.lock)。在独立的 Ubuntu 22.04、24.04 或 Debian 12 主机上，进入仓库根目录执行 `python3 -I installer/self_host.py preflight`。[安装指南](installer/README.zh-CN.md)列出了依赖、平台和冲突检查。
2. 向 `@BotFather` 创建专用 Bot。**首次安装前先选认证方式。** 使用 Codex CLI 登录时，运行 `sudo python3 -I installer/self_host.py install`。使用官方 API 密钥时，改为运行 `sudo python3 -I installer/self_host.py install --auth api`。按隐藏提示输入凭据。若 Bot 已有 webhook，接管需要单独确认。
3. 私聊 Bot 完成一次性所有者绑定。绑定口令及此前的消息不会作为任务执行。选择 CLI 登录时，再[以服务账户完成设备登录](installer/README.zh-CN.md)。检查服务状态，私聊发送 `/status`。本机健康检查通过后，模型权限和余额仍需单独确认。已经安装的用户请[在主机换绑凭据](docs/operations.zh-CN.md)。
4. [把样例复制到独立工作区](examples/maintenance/README.zh-CN.md)，用 `/cd` 选中它，请 Codex 复现 `test_blank_fields` 失败。先在主机上检查报告，再用 `/sendfile` 收取。**真实推理可能产生费用，并将项目内容发送给服务商。**

只配 Codex 即可使用。Claude Code 可选，需要独立的 CLI 和凭据。Codex 默认沿用引擎的模型选择，也可在 `/models` 指定。无法核实的能力会标为未知。自定义接入地址应配套使用该服务专属密钥。选择服务商前请阅读[接入和权限说明](docs/architecture.zh-CN.md)。

## 在 Telegram 里工作

- **按项目隔离。** 私聊按目录和引擎保存会话。已授权群组的每个话题（Topic）有自己的队列、目录和偏好。只有绑定的所有者可以控制 Bot，群成员可能看到结果。
- **跟踪执行。** 用 `/tasks` 查看任务。引擎支持时可回复进度卡追加指令，也可以用 `/goal` 启动长期任务。用 `/context` 查看引擎上报的用量。需要限制花费时，请在服务商侧设置。
- **收发文件。** 用 `/batch` 和 `/run` 将多条上传合并为一次任务。用 `/files` 检查投递回执。投递失败时可以单独重发文件，无需重新执行任务。
- **谨慎恢复。** 排队任务可在重启后继续。可能已经执行过的任务会标记为中断，请先检查工作区，再确认 `/retry`。恢复快照无法撤销项目文件和外部服务上的操作。
- **切换显示。** `/language en`、`/language zh-CN`、`/timezone UTC` 只影响当前工作区。网页独立设置语言和主题。升级会保留旧中文工作区的偏好。

## 权限与限制

网关以 `codex-tg` 账户运行，默认工作区位于 `/var/lib/codex-tg/workspaces`。只有本机管理员能开启或撤销全权执行。安装器和签名更新器分别承担需要管理员权限的操作。项目中的代码和指令会影响代理执行。首次使用请选可信项目的临时副本，不要在同一主机上存放无关敏感数据。话题隔离不能代替不互信租户之间的系统级隔离。

可选部署中心分发签名制品和模板。任务和代理会话在各自网关运行。单机使用无需托管控制台、邀请码或作者提供的服务。

[架构与数据流](docs/architecture.zh-CN.md) · [备份、排障与卸载](docs/operations.zh-CN.md) · [性能实测](docs/performance.zh-CN.md) · [完整文档导航](docs/README.zh-CN.md)

## 项目状态

Codex TG 是独立社区项目，与 OpenAI、Anthropic 和 Telegram 无隶属关系，也未获其官方背书。本项目自有代码、文档和图形采用 [MIT 许可证](LICENSE)。再分发时请保留版权和许可声明。[第三方素材](THIRD_PARTY_NOTICES.md)、外部 CLI 及服务适用各自条款。

[版本记录](CHANGELOG.md) · [贡献指南](CONTRIBUTING.zh-CN.md) · [安全报告](SECURITY.md) · [行为准则](CODE_OF_CONDUCT.md) · [历史中文资料](docs/history.zh-CN.md)
