# 从源码安装单机网关

[English](README.md) · [安装矩阵](../tests/installer_matrix/README.md)

请使用由你管理、运行 systemd 的独立 Linux 机器。4.0.0 候选版默认只启用 Codex。单机首次安装无需部署中心、发布服务器或签名密钥。

## 首次安装

1. 审阅本地源码及锁定版本的 `gateway/requirements.lock`。下文命令均在仓库根目录执行。请确保服务账户和其他不受信任的用户无法修改源码、Python 解释器及其上级目录。安装器会以 root 执行本地代码，通过 TLS 从 PyPI 安装指定版本的二进制 wheel 包。源码检出本身不带发布签名。
2. 支持 Ubuntu 22.04、24.04 或 Debian 12、13，x86_64 或 arm64，Python 3.10 及以上。下文使用 `sudo` 管理系统并切换到 `codex-tg` 账户登录。请先确认已安装 `sudo`。需要时通过系统包管理器安装 `ca-certificates git openssl python3 python3-venv passwd util-linux`。预检会检查平台、依赖、systemd、目录归属、账户冲突和回环端口，无需联网或修改系统。

```sh
python3 -I installer/self_host.py preflight
```

在 Ubuntu 24.04 等系统上，AppArmor 可能限制用户命名空间。出现预检提醒时，先按[离线验收指南](../docs/offline-flow.zh-CN.md)在一次性虚拟机里核对工作区工具调用。文本对话成功不能证明可以执行命令。请保持 AppArmor 和工作区沙箱启用。若主机拒绝命令，可换用支持相应隔离方式的独立主机。

3. 在 Telegram 向 `@BotFather` 发送 `/newbot`，创建**专用 Bot**。不要把令牌放入命令参数、聊天、截图或日志。在私密终端启动安装，在隐藏提示处粘贴令牌。120 秒内把终端显示的完整一次性 `/start …` 命令私聊发给该 Bot。拿到这条命令的人可能抢先绑定，请勿转发。同一 Bot 同时只能有一个轮询端。

**首次安装前请先选择认证方式。** 下方命令使用 Codex CLI 登录。要使用官方 API 密钥，请在命令末尾加 `--auth api`，再按隐藏提示输入。重复安装会保留已有设置，修改时请用[本机换绑](../docs/operations.zh-CN.md)。私聊绑定成功后，从口令的下一条消息开始处理。口令及之前的消息会被消费，但不会执行。预设 `owner_id` 时，如果 Bot 有待处理消息或队列状态未知，安装会停止。此时请改用新 Bot，或去掉 `owner_id` 后用私聊口令绑定。

```sh
sudo python3 -I installer/self_host.py install
```

4. 默认 `--auth login` 使用 Codex CLI 登录。以专用服务用户登录，亲自完成设备授权并重启服务。核对授权账户及计费方式，切勿复制个人或 root 的登录凭据。

```sh
sudo -u codex-tg -H /usr/local/bin/codex-tg-codex login --device-auth
sudo -u codex-tg -H /usr/local/bin/codex-tg-codex login status
sudo systemctl restart codex-tg.service
sudo python3 -I installer/self_host.py check
```

安装器检查 Bot 身份、引擎配置、SQLite、实际运行身份及 `/health` 的引擎状态，默认不调用模型。看到 `CODEX_TG_SELFTEST_OK` 和正确版本的健康结果，表示本地服务就绪。订阅、额度及真实模型请求仍需单独验证。先私聊发送 `/status`，登录后可试发“列出当前工作区顶层文件，不要修改任何文件”。收到最终回复后，与本机文件核对。**模型调用可能产生费用。** 重复执行 `install` 会检查已有服务，保留现有设置。

Ubuntu 24.04 的全新受限虚拟机拒绝了 Codex 工具调用。另一台隔离虚拟机安装发行版的 `bubblewrap` 和 `apparmor-profiles`，临时载入原装 `bwrap-userns-restrict` 配置后，同一验收通过。全局限制始终开启。临时验证步骤见[离线验收指南](../docs/offline-flow.zh-CN.md)。修改系统配置前应由主机管理员评估对其他应用的影响。安装器不会更改 AppArmor。

### 已有 webhook

`verify-bot` 调用 `getMe` 和 `getWebhookInfo`。若 Bot 已设置 webhook，安装和网关启动都会停止。确需转移 Bot 时，先停止原接收端。将下例的 `your_bot` 换为本机核对过的精确用户名，不带 `@`。接管将断开 webhook，并要求保留待处理消息。之后重新运行 `install`。

```sh
sudo python3 -I installer/self_host.py verify-bot
sudo python3 -I installer/self_host.py takeover --confirm-bot your_bot
```

### API 密钥、第二引擎和语言

新装时可选 `install --auth api`，按提示输入用于 `https://api.openai.com/v1` 的密钥。也支持 `api_key`。自定义服务商会收到提示、文件和密钥，务必将服务地址与该服务商的专用密钥同时提供，切勿跨服务复用密钥。

无人值守安装可在 `/root` 等受保护目录准备由 root 所有、权限为 `0600` 的独立 JSON 普通文件，使用绝对路径。仅保留需要的字段，替换所有占位符。`owner_id` 指定**已独立核实的 Telegram 私聊用户数字 ID**，会跳过交互绑定。省略该字段即可使用一次性命令绑定。使用官方服务时省略 `base_url`，使用 CLI 登录时同时省略 `base_url` 和 `api_key`。

```json
{
  "telegram_bot_token": "<专用 Bot 令牌>",
  "owner_id": 123456789,
  "base_url": "https://provider.example.invalid/v1",
  "api_key": "<仅用于该服务的密钥>"
}
```

请根据配置文件的内容选择一条命令。使用 API 密钥时执行

```sh
sudo python3 -I installer/self_host.py install --auth api --config /root/gateway.json
```

如使用 CLI 登录，先从文件中移除 Codex 密钥和端点，再执行

```sh
sudo python3 -I installer/self_host.py install --auth login --config /root/gateway.json
```

如需 Claude，在安装命令后追加 `--claude-bin /root/claude --claude-sha256 <独立核对过的64位十六进制摘要>`。私密 JSON 可设置 `claude_api_key` 和可选 `claude_base_url`，默认地址为 `https://api.anthropic.com`。需要兼容的 CLI。引擎不可用时不会自动切换为全权。安装成功后安全清理临时凭据文件。

`--locale en|zh-CN` 仅指定终端语言。省略 `--bot-language` 时跟随首次发送消息的 Telegram 客户端语言，不支持的语言回退英文。可用 `--bot-language en` 或 `--bot-language zh-CN` 指定 Bot 初始语言，对应 `CODEX_TG_BOT_LANGUAGE`。新装默认 UTC。已有会话偏好保存在 SQLite，旧版中文安装默认保留中文和 `Asia/Shanghai`，已明确设置的偏好优先。若端口 17654 被占用，请在预检和初装时都加上 `--port 17655`。

## 权限与存储

| 范围 | 位置和归属 |
| --- | --- |
| 程序、虚拟环境和当前版本 | root 管理 `/opt/codex-tg/releases` 和 `/opt/codex-tg/current` |
| 服务配置 | root 管理 `0600` 的 `/etc/codex-tg.env`、服务单元和 `/usr/local/bin/codex-tg-*` |
| 登录和项目 | `codex-tg` 管理 `/var/lib/codex-tg` 及其下的 `.codex` 和 `workspaces` |
| SQLite、上传、凭据版本与日志 | `codex-tg` 管理 `/opt/codex-tg/data` 和 `/opt/codex-tg/logs` |
| 离线恢复快照 | 仅 root 可访问 `/opt/codex-tg/backups/recovery-*` |

systemd 会把 Bot 令牌及所配置的凭据传给网关。服务账户、文件和环境都应视为敏感信息。root 环境文件和服务的版本化凭据均为受操作系统权限保护的明文。请保护恢复快照，对导出副本加密。服务级配置备份不能修改 root 环境文件。项目文件和 CLI 登录数据需要另行备份。

`CODEX_TG_EXECUTION_MODE=workspace` 把项目选择范围限定在 `CODEX_TG_WORKSPACE_ROOT=/var/lib/codex-tg/workspaces`。将审阅过的项目放到该目录，交由服务用户管理。旧版范围外的工作目录保留在历史中，恢复任务前请先选择允许的目录。模板和 Telegram 命令均不能开启全权。

只有本机管理员能开启 `full`。这会解除引擎工作区限制，可能暴露服务凭据和 `codex-tg` 能访问的其他文件。服务仍以非 root 身份运行，不具备 Linux capabilities，仍受 systemd 文件系统限制。迁移和核实历史不需要开启全权。

查看当前模式：

```sh
sudo python3 -I installer/self_host.py mode
```

仅在确有需要时开启全权：

```sh
sudo python3 -I installer/self_host.py mode full --accept-full-access
```

撤销全权并回到工作区模式：

```sh
sudo python3 -I installer/self_host.py mode workspace
```

执行任务、投递或维护时，开启全权或卸载可能返回 `GATEWAY_BUSY`。开启前请暂停新请求，处理完收件箱，完成或取消排队任务、运行中的目标和未结束的上传批次。管理工具会先停止服务，再由普通服务账户核验本地队列。遇到 `PENDING_GATEWAY_WORK` 或 `QUEUE_CHECK_FAILED` 时仍保持工作区模式。此检查无法看到仍在 Telegram 端排队的消息。撤销全权时会重启服务，可能中断当前任务。重试前请核对已经产生的副作用。

## 签名升级与迁移

源码单机安装升级时，准备签名清单、对应 `.json.sig` 和清单指定的 `.tar.gz`，三者放在同一目录。通过独立可信渠道核实 Ed25519 公钥，并放到 root 控制的目录。首次升级成功后，公钥固定在 `/etc/codex-tg-release.pub`，之后沿用本机公钥。使用审阅过的源码运行下例，路径换成实际文件。即使升级包来自本地，锁定的依赖仍需访问 PyPI。

```sh
sudo python3 -I installer/self_host.py upgrade --manifest /root/release/latest.json --public-key /root/trusted-release.pem
sudo python3 -I installer/self_host.py check
```

多机部署使用自己信任的部署中心。以私有权限保存生成的一次性安装脚本，核对内容、摘要和内嵌公钥后执行 `sudo bash /root/install.sh`。脚本默认沿用领取的认证方式。显式 `--auth login` 或 `--auth api` 必须与凭据一致。`--with-claude` 和 `--codex-only` 选择引擎。领取凭据只能使用一次，已经领取后安装失败需要重新生成。切勿公开脚本、令牌或链接。仓库中的原始 Shell 文件含有尚未替换的占位符。

对于已固定发布公钥的 2.4.x 或 3.2.0 安装，请检查部署中心渲染的迁移脚本，然后执行 `sudo bash /root/migrate-v3.sh`。为兼容已有入口保留旧名称。新服务以工作区模式运行，保留明确的 Codex 只读和 Claude 拒绝规则，覆盖安装也遵守这些限制。旧配置无法读取或限制不明确时会停止迁移。原 root 家目录保留在原位。需要时以 `codex-tg` 重新登录。无法确定服务商归属的旧密钥保留在受保护的备份中，等待本机核实。自定义数据库路径和上传目录需手工迁移。请先核对未提交的批次、附件绝对路径和外部挂载卷。之后在本机运行 `sudo systemctl start codex-tg-update@normal.service` 升级网关。`@codex`、`@claude` 和 `@all` 选择组件更新。签名脚本与独立更新器在激活前检查发布及组件清单签名和文件摘要。

### 更新请求和权限边界

配置签名中心后，机主可以私聊发送 `/update normal` 并确认一次。网关运行期间，`codex-tg-update-request.socket` 监听本机 Unix 套接字 `/run/codex-tg-update.sock`，属主为 `root:codex-tg`，权限为 `0660`。systemd 每次连接只启动一个独立的 root 入口 `/usr/local/bin/codex-tg-update-request`。入口检查对端 UID、GID 和网关 `MainPID`，再核对受管文件、当前版本和维护状态。每次连接只接收一个模式，通过 `normal`、`gateway`、`force`、`codex`、`claude`、`all` 六个固定值选择对应服务。无需新增网络端口、sudoers 规则、polkit 授权或常驻特权进程。

收到回执只表示 systemd 已接受请求。请用 `/status` 确认执行结果。触发失败或回执丢失时，先在本机查看 `sudo systemctl status codex-tg-update@normal.service`，确认没有更新正在执行后，再运行 `sudo systemctl start codex-tg-update@normal.service`。独立 root 更新器会校验签名和摘要，版本无法确认或将发生降级时会停止。仅从源码安装的单机不安装此套接字，首次固定发布公钥后也仍使用上述本机签名升级命令。

### 本机重新绑定服务商

先完成排队中的任务和交付，再使用机主的私密交互终端。以下命令绑定 Codex 官方 API。接入其他服务商时使用 `codex custom`，同时输入地址及该服务商的专用密钥。`codex login` 选择本机 CLI 登录。确认前请核对密钥发送目的地。工具在服务账户的凭据库中保存新版本，保留管理员环境文件原样。

```sh
sudo systemctl stop codex-tg.service
sudo -u codex-tg -H /opt/codex-tg/current/.venv/bin/python -IB /opt/codex-tg/current/codex_tg/updater/local_credentials.py codex api
sudo systemctl start codex-tg.service
sudo python3 -I installer/self_host.py check
```


## 恢复与卸载

先等待任务结束。迁移前另存受保护的备份，预留一个新版本及至少两份数据库、WAL、上传文件和凭据所需的空间。切换时，管理器停止服务、保存快照、运行本地自检并核对启动版本。激活失败会恢复原文件及服务状态。在本机查看 `journalctl -u codex-tg.service` 和最近的快照路径，分享日志前务必脱敏。异常中断后若出现 `PENDING_RECOVERY`，会阻止后续修改。请保留当前版本及 `pending.json` 记录。

```sh
sudo python3 -I installer/self_host.py rollback --accept-rollback
```

首次安装若在写入事务前失败，修复故障后可重试 `install`。私有标记 `failed-install.json` 用于识别这种情况，避免接管冲突目录。迁移时，原始 root 配置、旧加密备份及其密钥保存在机主专用恢复区。新服务备份使用独立密钥，排除管理员环境文件及当前收件箱密钥。

回退前会先核对恢复清单及 SQLite 完整性，再停止服务。恢复中断后请保留原 `pending.json`、它指定的管理器和快照，修复问题后再次执行同一条回退命令。目标文件和必要的服务健康检查通过后才会清除恢复指针。

回退将恢复上一版本、环境、systemd 文件和配套的数据快照。**操作会替换当前数据库，并可能恢复旧版 root 服务。** 请先核对快照与旧权限。回退到受管理的 4.x 版本时，快照之后已撤销的全权不会重新开启。正常手工回退会先将回退前的状态另存到新快照。如果中断的是手工回退本身，再次恢复可能回到 4.x。请核对实际版本、运行账户和服务状态，再决定是否还需要另一次回退。不要让旧代码直接打开新架构数据库，也不要盲目重放任务。项目文件、外部副作用、已经安装的系统软件和个人 CLI 登录不在回退范围。回退至 2.x 或 3.x 后请使用旧版健康检查。

```sh
sudo python3 -I installer/self_host.py uninstall
```

卸载会停止并禁用网关，移除受管单元及命令入口。账户、环境、凭据、版本、数据、备份和项目都将保留。再次执行 `sudo python3 -I installer/self_host.py install` 即可在工作区模式下重新启用保留的版本，沿用原机主、设置和凭据。若单元或命令路径已被占用，恢复将停止。切换版本需先恢复，再运行签名 `upgrade` 命令。机器退役时，请撤销 Bot 令牌和服务商凭据，并根据数据保留要求处理剩余文件。
