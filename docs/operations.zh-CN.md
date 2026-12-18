# Gateway 运维、升级与恢复

[English](operations.md) · [文档目录](README.zh-CN.md) · [安装指南](../installer/README.zh-CN.md) · [权限边界](architecture.zh-CN.md)

以下命令在 Gateway 主机上执行。使用管理员控制、已审阅且与目标版本对应的源码，工作目录为仓库根目录。[部署中心](center.zh-CN.md) 有自己的数据库、服务账户和恢复步骤。

## 日常检查

```sh
sudo python3 -I installer/self_host.py check
sudo python3 -I installer/self_host.py mode
sudo systemctl status codex-tg.service --no-pager
```

`CODEX_TG_SELFTEST_OK` 在安装自检时显示。日常检查以退出码 0、版本正确和执行模式符合预期为准。重启后检查会等待服务就绪，最长约 90 秒，并核验服务身份、数据库和已启用引擎。默认健康检查仅监听 `127.0.0.1:17654`，请勿对外开放。再用所有者账号私聊 Bot，发送 `/status` 和 `/tasks`。自检不会验证模型权限和剩余额度。真正提交任务可能产生费用。首次使用可按[维护样例](../examples/maintenance/README.zh-CN.md)核对结果。

## 在主机上换绑凭据

先等队列和文件投递结束，备份当前配置。在受管的 4.x 安装中，由主机管理员在私密交互终端执行以下命令。示例选择 Codex 官方 API。核对目标地址，按提示输入引擎名确认，再在隐藏输入提示下粘贴新密钥。

```sh
sudo systemctl stop codex-tg.service
D=/opt/codex-tg/current
sudo -u codex-tg -H "$D/.venv/bin/python" -IB -X utf8 "$D/codex_tg/updater/local_credentials.py" codex api --locale zh-CN
sudo systemctl start codex-tg.service
sudo python3 -I installer/self_host.py check
```

- 自定义兼容服务用 `codex custom`，同时输入服务地址与该服务专用的密钥。地址中不能放密钥。`codex login` 切换到服务账户的 Codex 登录状态，另按[设备登录步骤](../installer/README.zh-CN.md)完成授权。
- `claude api` 和 `claude custom` 要求已单独安装并启用 Claude Code。换绑不会安装 CLI。不同提供方的密钥必须分开。
- 取消输入不会改变原绑定。即使取消，也请重新启动并检查服务。新凭据初始状态为未验证，提交任务前再次核对提供方。初始化完成后，保存的绑定优先于 `/etc/codex-tg.env` 中的初始引擎设置。
- 旧版本凭据、初始配置和备份里仍可能有副本。换绑不会让旧密钥失效。请到签发方撤销停用的密钥，检查管理员保留的副本，并妥善保管备份。发到 Telegram 的密钥可能留在聊天记录和已连接设备里。

## 选择备份方式

| 目的 | 覆盖范围 | 恢复方式 |
| --- | --- | --- |
| 撤销配置改动 | `/backup create` 在 `/opt/codex-tg/data/backups/` 生成格式 1、经 AES-256-GCM 加密的 `.ctgbackup`。包括提供方绑定、引擎设置、预指令、群授权、工作区偏好、目录会话映射和目标。 | 在所有者私聊中发送 `/backup list` 查看记录，再用 `/backup` 选择快照，在两分钟内确认。恢复前会另存一份当前配置。 |
| 撤销安装或升级 | 管理员目录 `/opt/codex-tg/backups/recovery-*` 保存切换前的服务状态、受管文件和配套数据。保留对应版本和管理程序。 | 使用下方的主机回滚命令。恢复配置不会切换程序版本。 |
| 恢复整台机器或项目 | 另外加密保存项目目录、服务账户主目录、Gateway 数据、环境文件、信任密钥、版本目录和管理员恢复记录。解密密钥单独保存。 | 先停止写入，再一起复制 SQLite 数据库和配套文件。在隔离环境中断开真实 Bot 演练，正式恢复后只运行一个轮询实例。 |

导出的配置快照与 `/opt/codex-tg/data/backup.key` 分开保管，丢失密钥将无法解密。受管安装的聊天快照不包含管理员环境和当前收件箱密钥，也不会回退任务历史、产物、项目文件或 CLI 会话内容。恢复可能重新启用旧凭据和群授权，请在继续前逐一复核。旧 root 安装的快照与密钥留在受保护的迁移备份中，不要用旧密钥覆盖新密钥。

新版加密网关备份还会保留模板三方合并所需的基线。恢复时，语言、时区和端点验证状态会替换为备份中的偏好。旧备份可能缺少合并基线，此时恢复流程会清除相应引擎过时的基线。下次同步模板前请先核对差异。恢复设置不会回退现有 Telegram 收件箱游标。请等任务和投递结束后再发起恢复。

## 从旧版本迁移

1. 记录当前可用版本、运行账户、提供方和已启用引擎。用 `/tasks`、`/files`、`/syncconfig status` 确认任务、投递和模板改动。安排维护窗口，暂停私聊和群话题中的新请求。等待任务和文件投递结束，核对未提交的批次并另存仍需的附件，另做一份能恢复整台主机的备份。为新版本和至少两份数据副本预留空间。
2. **已信任部署中心的 2.4.x 或 3.2.0 Gateway**。按照[安装指南的迁移流程](../installer/README.zh-CN.md)，使用该中心生成、已审阅的 `migrate-v3.sh` 与已信任的公钥。脚本沿用历史名称。仓库里的原始脚本有占位符。先处理自定义数据库和上传目录、不明确的权限配置和文件冲突。旧版 `/update` 不能完成首次 4.x 迁移。避免新旧实例同时轮询。
3. **已经独立安装的 4.x Gateway**。使用下一节的本地签名包。重复执行 `install` 用于检查或重新启用保留的安装，不会直接替换运行版本。
4. 切换后核对运行账户 `codex-tg`、`workspace` 权限、私聊和话题历史、已启用引擎以及 `/status`。旧工作区没有显式偏好时沿用简体中文和 `Asia/Shanghai`。`/language en`、`/timezone UTC` 只修改当前工作区。

历史安装可能以 root 无人值守全权运行。新账户默认受到限制，请复核原有只读和拒绝规则。无法确定服务归属的旧密钥需要在主机上重新确认。个人 root 登录与服务账户隔离，必要时请以服务账户重新登录。将审阅后的项目副本按最小权限放入 `/var/lib/codex-tg/workspaces`，群话题用该目录下的 `topics/<chat_id>/<topic_id>`，再用 `/cd` 选择新目录。边界外的历史路径无法执行任务。恢复旧配置时会保留已经迁入的新工作区和当前允许的目录会话映射。确需例外时，先读[全权模式的影响与撤销方法](../installer/README.zh-CN.md)。

### 核对保留的文件和偏好

- 如果 `CODEX_TG_DATABASE` 或 `CODEX_TG_UPLOAD_DIR` 指向非标准路径，自动迁移会停止。请单独备份原位置及外部挂载卷。任务和上传批次可能记录了绝对文件名。先盘点引用，在隔离副本上验证数据与附件的一致性，再修改原安装。只改环境变量可能导致旧附件找不到。
- 首次从 root 服务迁移时，原件保存在受保护的快照中。新服务只导入可移植的数据和限制，包括更严格的 Codex 并发上限和能识别的 Claude 语言偏好。个人命令、来源不明的凭据和旧模板缓存不会带入新服务账户。请复核 `/models`、`/settings`、`/syncconfig status`，对照备份处理首次模板差异，再授权同步。此后的受管配置备份会保留合并基线。
- 如果配置备份指向允许范围外的旧项目，恢复时会保留当前目录、活跃引擎和现有会话映射，按引擎恢复备份中已有的模型和推理强度等设置。提交任务前请核对实际项目。

## 应用签名更新

单机安装将签名清单 `latest.json`、对应的 `latest.json.sig` 和清单指定的 `.tar.gz` 一起放在 `/root/release`。通过独立渠道核实公钥。首次升级成功会在本机固定公钥。只有校验和无法证明发布者身份。准备新环境时仍需访问依赖包源。

```sh
sudo python3 -I installer/self_host.py upgrade --manifest /root/release/latest.json --public-key /root/trusted-release.pem
sudo python3 -I installer/self_host.py check
```

已配置签名中心时，先发 `/update check`，再私聊发送 `/update normal` 并确认一次。收到受理提示后还要核对执行结果和运行版本。连接中断时，先检查相应的更新单元。

```sh
sudo systemctl status codex-tg-update@normal.service --no-pager
sudo journalctl -u codex-tg-update@normal.service -n 60 --no-pager
```

确认没有受理、也没有更新正在执行时，管理员可运行 `sudo systemctl start codex-tg-update@normal.service`。本机更新请求套接字仅用于签名中心安装。单独更新组件请看[命令速查](telegram.zh-CN.md)。`all` 依次执行独立步骤，部分失败时逐一检查组件版本。`/syncconfig` 用另一把信任密钥合并签名模板，不会安装软件。

## 回滚与中断恢复

激活失败时先检查自动恢复结果。再次回滚前，记录当前版本、恢复目录和旧版服务权限，另存现有状态。遇到 `PENDING_RECOVERY` 表示上次事务尚未完成。保留 `/opt/codex-tg/pending.json`、对应管理程序、版本和快照，切勿改写清单或手工重指 `current` 链接。

```sh
sudo python3 -I installer/self_host.py rollback --accept-rollback
```

**回滚会用配套快照替换当前数据，并可能重新启动以 root 运行的旧服务。** 请先评估后果。快照缺失、内容变化或 SQLite 不完整时应停止恢复。排除原因后保留原始记录并重试。如果首次安装失败，仅有 `failed-install.json`，修复原因后重跑 `install`。恢复旧版后用对应版本的健康检查。受管 4.x 回滚会保留之后做出的全权撤销操作。禁止让旧程序直接打开新数据库结构。回滚不能撤销项目改动、外部操作、费用或个人登录。

受管服务切换期间，本地健康探测可能成功，此时 `activation_pending` 仍为 `true`。主机移除 `pending.json` 后，新网关才会开始轮询 Telegram、运行排队任务和投递文件。切勿手工删除此标记。请等事务完成，核对实际版本和服务账户，确认 4.x 的 `activation_pending` 为 `false`，并收到 `/status` 回复后再恢复使用。

如果中断的是手工回退本身，再次恢复会先回到**此次手工回退之前**的状态，实际版本可能仍是 4.x。请核对版本以及服务是否启用、是否运行。停服时取得的快照可能恢复成停止状态。先完成检查，再决定是否还需要另一次回退。

## 常见故障

| 现象 | 建议操作 |
| --- | --- |
| `BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION` | 新旧 Bot 不一致，或无法确认旧身份。保留现有服务和收件箱，在主机上将原环境文件与受保护的备份核对。轮换时请用同一 Bot 的新令牌。新 Bot 请单独安装。不要公开令牌或清空收件箱来绕过检查。 |
| 没有回复或 `409` | 核对专用 Bot、所有者和私聊。排查重复轮询和现有 webhook。按[独立验证与接管步骤](../installer/README.zh-CN.md)操作，避免自动删除 webhook。 |
| `401`、`403` 或模型未知 | 核对当前引擎、服务账户登录和准确端点。刷新 `/models` 或手工输入已知模型 ID。能查询模型列表并不代表拥有推理权限。 |
| 任务中断或收不到文件 | 先检查 `/tasks` 和项目变更。`/retry` 可能重复原操作。仅文件投递失败时，用 `/files` 重新发送即可。 |
| `429`、网络超时或数据库繁忙 | 等待提示的时间，检查网络、磁盘空间、权限、WAL 和重复进程。保留数据库及配套文件，不要删除收件箱或数据库。 |
| 签名密钥未知或摘要不一致 | 保留现有安装。通过独立渠道核对来源和密钥，重新获取同一批次的完整制品。不要关闭验证。 |
| 服务已启动但引擎拒绝任务 | 查看 `/diagnose` 和本地日志，核对目录归属、服务用户登录及沙箱支持。排查期间保持权限限制。 |

在本机查看 `sudo journalctl -u codex-tg.service -n 80 --no-pager`。分享前删除令牌、一次性链接、主机名、用户标识、路径、提示词和项目内容。敏感问题请先读[安全报告指南](../SECURITY.md)。

## 保留数据卸载

```sh
sudo python3 -I installer/self_host.py uninstall
```

卸载会停止并禁用 Gateway，移除受管单元和命令包装器。账户、程序版本、环境、数据、凭据、备份和项目均保留。重新执行 `install` 将沿用原所有者与保留版本，以工作区模式重新启用。主机退役前，记得撤销 Bot 和提供方凭据，并按自己的保留策略处理数据。
