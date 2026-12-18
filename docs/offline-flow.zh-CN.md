# Gateway 离线端到端验收

[English](offline-flow.md) · [Gateway 依赖锁](../gateway/requirements.lock) · [源码安装指南](../installer/README.zh-CN.md)

[验收脚本](../tests/offline_flow/run.py) 通过真实 Gateway、持久化收件箱、调度器、Codex Python SDK、随包 app-server 和 SQLite 处理一条固定私聊更新。两个标准库 HTTP 夹具共用一个回环端口，分别模拟 Telegram 和 Responses API。模型名 `gpt-5.4`、用量和助手回复均为**模拟数据**。无需个人账号、付费调用、CLI 登录、真实 Bot 或部署中心。

## 准备同一份可复验的源码

**请在依赖准备机上使用完整 Git 检出。** 准备介质前，先对照可信记录，确认 `HEAD` 的完整提交号与已审查的版本一致。若手头只有 `*-source.tar.gz`，请先取得对应的 Git 检出。解压目录没有 `.git`，归档还包含带版本号的顶层目录。请勿运行 `git init`、编造提交号或用下载包替代下文的 `source.tar`。只想体验[本地演示](demo.zh-CN.md)时可直接使用解压后的源码。

**只在无个人数据、无共享目录、无密钥和代理转发的一次性 Linux 虚拟机里运行验收。** 目标为 Ubuntu 22.04、Ubuntu 24.04 或 Debian 12，使用系统 Python 3.10、3.12 或 3.11。预装 systemd、cgroup v2、`ca-certificates git openssl python3 python3-venv passwd util-linux iproute2 tar hostname diffutils`。验收前断开外部网卡，使用虚拟机控制台。服务安装会新建账户并写入系统目录，禁止在工作机、容器或现有服务上执行。

### 准备离线介质

只在独立的依赖准备环境中运行下段命令。该环境需有 `pip`，操作系统、架构和 Python 小版本须与目标一致。在仓库根目录运行，下载步骤仅获取公开锁定依赖。在已有可信 wheel 镜像的离线环境中，给 `download` 加上 `--no-index --find-links=/srv/approved-wheels`。每种目标环境分别准备，保持提交号一致。版本检查无法验证发布者身份，使用前需独立确认源码和 wheel 来源可信。

```sh
set -eu
if [ ! -e .git ] || [ ! -f gateway/requirements.lock ]; then
  printf '%s\n' '请在已经核实的 Git 检出根目录运行。仅凭解压的源码包无法准备这份介质。' >&2
  exit 1
fi
rev=$(git rev-parse --verify 'HEAD^{commit}')
out=$(mktemp -d)
git archive --format=tar --output="$out/source.tar" "$rev"
git show "$rev:gateway/requirements.lock" > "$out/requirements.lock"
printf '%s\n' "$rev" > "$out/COMMIT"
python3 -IB -m pip --isolated --disable-pip-version-check download \
  --no-cache-dir --only-binary=:all: --no-deps -d "$out/wheels" -r "$out/requirements.lock"
(cd "$out" && sha256sum COMMIT source.tar requirements.lock wheels/*.whl > SHA256SUMS)
printf '%s\n' "$rev" "$out"
sha256sum "$out/SHA256SUMS"
```

把 `$out` 中的文件和 `wheels` 子目录通过离线介质复制到来宾的 `/srv/test-input`，由 root 独占管理。使用独立记录的摘要核对 `sha256sum /srv/test-input/SHA256SUMS`，核对 `COMMIT`，任何不一致均停止。不要从未审查的归档以 root 运行脚本。

### 在每台全新来宾中准备目录

以下命令在一次性来宾的 root 控制台执行。需要尚不存在的 `qa` 用户和同名组。`qa` 仅用于测试，无需 sudo 权限。将这个干净状态保存为起点，每个场景各用一份新副本。全程保持外网断开。

```sh
set -eu
test "$(id -u)" = 0 && test "$(id -g)" = 0 || exit 3
systemd-detect-virt --quiet --vm
test "$(cat /proc/1/comm)" = systemd
test -f /sys/fs/cgroup/cgroup.controllers
cd /srv/test-input
sha256sum --check --status SHA256SUMS
test "$(git get-tar-commit-id < source.tar)" = "$(cat COMMIT)"
umask 022
mkdir -m 0755 /srv/codex-tg-test /srv/wheels
tar --no-same-owner --no-same-permissions -xf source.tar -C /srv/codex-tg-test
cmp requirements.lock /srv/codex-tg-test/gateway/requirements.lock
install -m 0644 wheels/*.whl /srv/wheels/
useradd --create-home --user-group --shell /bin/bash qa
cd /srv/codex-tg-test
```

## 跑一次普通用户任务

这一步无需安装服务。以下命令新建只有 `lo` 的网络命名空间，降权到 `qa`，用本地 wheel 安装锁定依赖，先跑契约测试，再跑真实 CLI。

```sh
cd /srv/codex-tg-test
unshare -n -- /bin/bash -eu <<'NET'
ip link set dev lo up
exec /usr/sbin/runuser -u qa -- /usr/bin/env -i HOME=/home/qa PATH=/usr/bin:/bin \
  LANG=C.UTF-8 OTEL_SDK_DISABLED=true DO_NOT_TRACK=1 /bin/bash -eu <<'USER'
python3 -IB -m venv /home/qa/py
py=/home/qa/py/bin/python
"$py" -IB -m pip --isolated --disable-pip-version-check install \
  --no-index --no-cache-dir --find-links=/srv/wheels --only-binary=:all: --no-deps -r gateway/requirements.lock
"$py" -IB -m pip --isolated --disable-pip-version-check check
"$py" -IB -m unittest discover -s tests/offline_flow -t tests
exec "$py" -IB tests/offline_flow/run.py
USER
NET
```

已有依赖的专用测试用户可在仅有 `lo` 且回环已启用的隔离命名空间中直接执行 `python -IB tests/offline_flow/run.py`。每次都使用空数据库、新端口和全新合成仓库。成功时退出码为 `0`，并打印以下回执。

```text
PASS OFFLINE_FLOW sdk=0.173.0 cli=0.173.0 sse=1 progress=edited sqlite=DONE reply=acknowledged
```

## 回执证明了什么

1. 依赖锁、已安装的两个发行包、随包元数据和 CLI 的版本均为 `0.173.0`。脚本核对 app-server 实际启动参数、提供方地址、只读沙箱及搜索和分析开关。SDK 的握手版本字段可能附带平台说明，因此按 SDK 的规则精确比较首个版本号。
2. Gateway 核验 Bot 身份和空 webhook，注册默认及中文菜单，先收到一次空轮询，再收到固定所有者的新消息。后续轮询的偏移量必须为 `102`。收件箱处理完成后必须清除加密载荷。
3. Responses 夹具检查合成凭据、示例模型、固定用户文本和流式模式，并在请求到达时确认 SQLite 中的对应任务已经是 `RUNNING`。夹具先发送第一段文本增量，最多等待十秒，收到原进度卡上“生成回复中”的编辑后才发完 SSE 事件。
4. 同一张卡必须变为已完成并移除停止按钮，随后只允许一次匹配的最终回复。脚本另开只读 SQLite 连接，检查完整性、来源、所有者、会话映射、端点版本引用、时间戳、最终文本、唯一的 `DONE` 事件和 `reply_pending=0`。出现工具事件、重复请求或延迟投递均判失败。完成投递后，正常关停可以取消尚未返回的空轮询。
5. 验收程序在任务前后读取自带的 `numbers.json`，核对固定求和结果。模拟助手只返回文本，不调用 shell、文件、MCP 或其他工具。验收范围是集成与投递。模型质量和真实服务连通性不在范围内。

主进程在 `/tmp` 下创建专属目录，退出时清理。隔离子进程使用全新的 `HOME`、`CODEX_HOME` 和临时目录。环境按白名单重建，不继承账号、令牌或代理。临时配置关闭更新检查、模型发现、反馈和遥测导出。Python 审计钩子将 Gateway 的连接限制在夹具端口。**原生 CLI 的断网边界由网络命名空间提供**，仅靠 Python 钩子无法约束原生进程。脚本不接受外部输入、地址、模型或命令参数，不输出原始子进程日志和 HTTP 请求日志。

## 失败排查

| 退出码 | 检查项 |
| --- | --- |
| `2` | 移除所有命令行参数。 |
| `3` | 确认使用 Linux、非 root 用户，命名空间内仅有已启用的 `lo`。 |
| `4` | 对照锁文件核对两个发行包、平台 wheel 和随包可执行文件。 |
| `5` | 检查隔离路径、SDK 启动包装器、端点与沙箱覆盖项，保留断网保护。 |
| `6` | Gateway 启动或任务执行失败。核对版本并运行下方本地契约测试。 |
| `7`、`13` | 检查 HTTP 协议，再核对 Responses 鉴权、模型、输入及 SSE 请求。 |
| `8`、`14` | 检查实时生成状态、结束按钮、收件人、最终回复和偏移量。 |
| `9`、`10` | 查看 [SQLite 校验逻辑](../tests/offline_flow/check.py) 和固定工作区自检。 |
| `11`、`12`、`130` | 检查超时、子进程、清理或中断。重跑时使用全新的临时目录。 |
| `15`、`16` | 检查 Gateway 健康快照或 app-server 版本字段开头的完整版本号。 |

以下契约测试也可以在已装好锁定依赖的 Windows 环境运行。它们覆盖 HTTP 协议、SDK 通知解析、进度渲染、SQLite 和主动拒绝 app-server 启动的失败路径。测试不会启动 CLI。完整验收仍需单独执行上面的 Linux 命令。

```sh
python -IB -m unittest discover -s tests/offline_flow -t tests
```

## 一次性来宾中的真实 systemd 安装验收

Ubuntu 24.04 的工具场景请先阅读文末的默认失败记录和发行版 AppArmor 配置复验步骤，分别记录两个环境的结果。

从上文准备好的干净状态启动一台新来宾。每次只运行一个场景。第一次使用 `scenario=systemd` 验证纯文本，第二次在另一台全新来宾中把同一行改成 `scenario=systemd-tool` 验证工作区命令。在 root 控制台执行，保留命令的原始退出码。

```sh
set -eu
cd /srv/codex-tg-test
scenario=systemd
(umask 077 && set -C && hostname > /run/codex-tg-disposable)
unshare -n -- /bin/bash -eu -c '
  ip link set dev lo up
  exec /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 \
    /usr/bin/python3 -IB tests/offline_flow/systemd_guest.py "$1"
' offline "$scenario"
```

[验收程序](../tests/offline_flow/systemd_guest.py)要求 `systemd-detect-virt` 识别出虚拟机并排除容器、PID 1 为 systemd、使用 cgroup v2、源码目录归 root 且组和其他用户不可写、安装目标未占用。`/run/codex-tg-disposable` 是本次启动内的单次确认文件，必须由 root 创建、权限为 `0600` 且内容与来宾主机名一致。执行前还会检查网络命名空间与 PID 1 不同且仅含 `lo`。任一条件不满足就停止，不要伪造检测结果。

### 离线依赖与磁盘空间

将 `/srv/wheels` 放在来宾磁盘上。验收程序直接读取每个 ZIP 的目录和包元数据，校验后把同一目录交给安装器的离线 pip。`/run` 只保存少量控制文件、合成配置和临时 unit 配置，无需容纳整套 wheel。磁盘仍需为离线介质、临时解包和安装后的虚拟环境预留空间。使用 `df -h /srv /tmp /opt /run` 检查各挂载点的可用容量。

`/srv`、`/srv/wheels` 和 wheel 文件必须归 root 所有，组和其他用户均不可写。目录只能包含每个锁定包各一份的普通 `.whl` 文件。符号链接、硬链接、子目录和额外文件均会被拒绝。将 `SHA256SUMS` 留在 `/srv/test-input`，校验后保持 wheel 目录不变。验收只读原始文件，保留完整的平台标签。

### 验收条件

1. [合成配置](../tests/offline_flow/install.json)原样复制到权限为 `0600` 的 root 文件。只使用 `/srv/wheels` 中与[依赖锁](../gateway/requirements.lock)相符的可信 wheel，每个包一份，缺失、重复或元数据不符都会失败。禁用 pip 索引，通过安装器已有的本地测试开关依次执行真实的 `installer/self_host.py preflight`、`install --auth api --bot-language en --config …` 和 `check`。
2. `/run` 下的临时 systemd 配置只指定同一个私有网络命名空间并关闭遥测。安装器生成的 unit、启动入口、执行策略和代码保持原样。[非特权夹具](../tests/offline_flow/installed_api.py)在 `127.0.0.1:18765` 提供合成 Bot API 和 `/v1/responses`，健康检查地址为 `127.0.0.1:17654`。
3. 已预设 `owner_id`。安装器和 Gateway 首次检查 `getWebhookInfo` 时，`url` 为空字符串，`pending_update_count` 为整数 `0`。安装、健康、权限和工作区检查通过且 SQLite 收件箱与任务表均为空后才放行。放行后的第一次 `getUpdates` 必须返回空列表，下一次才投递新消息。绑定所有者的轮询不能收到任务。消息未确认时积压数为 `1`，以 `offset=102` 确认后恢复为 `0`。已有积压的 Bot 会被安装器拒绝，禁止清空消息来制造通过结果。
4. 每次接受前台请求时，验收程序都通过独立只读连接确认服务数据库中的任务状态为 `RUNNING`，在真实服务 cgroup 内按文件标识找到随包 CLI。Gateway 与 CLI 必须处于同一个私有网络命名空间，均以 `codex-tg` 身份运行，没有额外组，`NoNewPrivs=1`，所有 capability 集合为空。还要求主进程 PID 不变、重启次数为零、专属目录权限正确。投递必须通过前文的持久化校验，停止服务后才能发出通过回执。
5. 安装默认配置下，CLI 可能另外发起一次记忆整理请求。夹具按无工具请求的固定特征识别，明确返回 HTTP 400，单独记录 `memory_requests_denied=0` 或 `1`。该请求不会获得模拟推理结果，也不计入主任务。重复或其他无关请求使验收失败。只有指定样例模型和固定提示的前台请求才能收到 SSE。

| 场景 | 必须满足的条件 |
| --- | --- |
| `systemd` | 仅一段助手文本 SSE 流，零工具事件，空工作区没有变化，最后输出 `QA PASS SYSTEMD_TEXT`。 |
| `systemd-tool` | 第一次 SSE 只要求执行一次 `python3 -I -B checks.py`。第二次请求须带回相同的调用 ID 和命令、零退出码及本轮合成输入的正确摘要。SQLite 另须记录工具开始和成功完成，最后输出 `QA PASS SYSTEMD_TOOL`。 |

[工作区自检](../tests/offline_flow/checks.py)核对服务身份、Python 隔离参数、指定凭据变量未传入，以及 `2 + 3 + 5 = 10`。脚本只读自己的 `numbers.json`。两份文件均归 root 所有且只读，任务前后逐字节核对。命令由 CLI 在原装工作区策略下执行。验收不接受用户提供的命令、路径、地址、模型或提示。沙箱阻止命令时明确判失败，保留操作系统和 unit 原有保护。

必须同时看到 `QA bot=pending_zero first_poll=empty`、`QA service_stopped`、场景对应的 PASS 和进程退出码 `0`。只记录提交号、介质摘要、系统版本、脱敏状态和退出码。禁止附带原始参数、请求载荷、服务日志、凭据文件或工具输出。无论成功或失败，关闭并丢弃该来宾，重试使用干净副本。

| 补充退出码 | 含义 |
| --- | --- |
| `20` | `INCOMPLETE_WHEELS` 表示缺包，`INVALID_WHEEL_LOCK` 或 `INVALID_WHEEL` 表示锁文件或包校验失败，`UNSAFE_WHEELHOUSE` 表示目录、文件类型、大小或权限不符合要求，`WHEELHOUSE_IO` 表示读取失败。 |
| `21`–`23` | 安装器预检、安装或复查失败。 |
| `24`–`25` | systemd 控制、服务身份、隔离、源码或可执行文件校验失败。 |
| `26`–`28` | 夹具协议、正常停止或来宾运行异常。 |
| `29` | 工具请求或结果未通过验证。 |
| `30` | 工具沙箱拒绝执行。该场景失败。 |

### Ubuntu 24.04 的工具沙箱与发行版 AppArmor 配置

**默认环境的工具验收失败，退出码为 `30`。** 安装和服务检查已通过，首个 Responses 请求已到达，随后出现 `SANDBOX_LOOPBACK_DENIED`。这表示工具沙箱在配置内部回环地址时报告了 `RTM_NEWADDR` 拒绝。另一次仅安装 `bubblewrap` 的运行也以 `30` 退出，记录为 `SANDBOX_DENIED`。两次失败均保留。现有记录无法单独确定最初拒绝的唯一原因。

**在已测的 Ubuntu 24.04 环境中，只有额外加载发行版原装配置的运行通过了 `systemd-tool`。** 复验时先保存默认结果，再为以下步骤准备一台全新的一次性 Ubuntu 24.04 虚拟机。使用来宾管理员账户操作，`qa` 仍无需 sudo 权限。不要在宿主机或现有服务器上执行。

1. 在准备依赖时，从 Ubuntu 官方 APT 源安装以下两个包。已验证的 amd64 组合为 `bubblewrap` 版本 `0.9.0-1ubuntu0.3` 和 `apparmor-profiles` 版本 `4.0.1really4.0.1-0ubuntu0.24.04.9`。实际断网复验使用 APT 预先下载的官方 `.deb`，在来宾中核对 SHA-256 后用 `dpkg -i` 安装。下方命令适用于直接用 APT 准备来宾的情况。

```sh
set -eu
systemd-detect-virt --quiet --vm
test "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1
sudo apt install --no-install-recommends bubblewrap apparmor-profiles
```

2. 断开外部网络。在同一台一次性来宾内，确认全局限制值为 `1`，将发行版未修改的附加配置临时载入当前内核，逐项核对两个配置都处于 `enforce`，再核验全局限制。任一步失败即停止。

```sh
set -eu
systemd-detect-virt --quiet --vm
test -x /usr/bin/bwrap
test -r /usr/share/apparmor/extra-profiles/bwrap-userns-restrict
test "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1
sudo apparmor_parser -r /usr/share/apparmor/extra-profiles/bwrap-userns-restrict
sudo grep -Fxq 'bwrap (enforce)' /sys/kernel/security/apparmor/profiles
sudo grep -Fxq 'unpriv_bwrap (enforce)' /sys/kernel/security/apparmor/profiles
test "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1
```

3. 在同一次启动中，按上文的真实 systemd 安装验收步骤执行 `scenario=systemd-tool`。仍须满足工作区策略、仅回环网络、服务权限、两次请求、工具摘要和 SQLite 回执的全部要求，最终看到 `QA PASS SYSTEMD_TOOL` 且退出码为 `0`。记录结果时注明加载了发行版配置。纯文本通过不能替代工具通过。

加载配置会改变该来宾当前内核的策略。不要将附加配置复制到 `/etc/apparmor.d` 或设置开机加载，不要关闭 AppArmor、修改全局限制、放宽沙箱或增加服务权限。验收后关机并丢弃来宾。

### Debian 12 的低内存复验

同一份工作树源码快照在 1792 MiB 的 Debian 12 来宾中也通过了 `systemd-tool`。该次直接使用 `/srv/wheels` 中已核对摘要的 20 个 wheel，未执行上述 Ubuntu 专用步骤。两次通过均核验了真实 SDK 和 CLI `0.173.0`、服务账户零能力、工作区未变化及最终回执。结果仅覆盖此次快照和所述环境，固定提交仍需独立复验。
