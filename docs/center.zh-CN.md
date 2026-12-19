# 自建多机部署中心（可选）

[English](center.md) · [项目主页](../README.zh-CN.md) · [文档导航](README.zh-CN.md)

如果你需要向自己管理的多台 Linux 主机分发已签名的网关和配置模板，可以按此指南部署。只有一台网关时，使用[单机安装器](../installer/self_host.py)即可。每台网关独立运行。部署中心提供管理后台、一次性安装入口和公开下载目录。[本地演示](../scripts/demo.py)单独运行，生产环境不包含演示代码或路由。

**4.0.0 尚未发布。** 请先在可丢弃的虚拟机中使用专用测试域名、合成数据和全新测试密钥演练。不要把演练签名用于生产。域名、证书和密钥均由你管理。迁移时，请让原部署中心停机并保留原机，以便回退。

## 1. 准备主机

准备一台全新的 x86-64 或 arm64 主机，使用 systemd 和 Python 3.10 或更新版本，提前配置自己的 DNS 和 TLS 证书。以下命令面向 Ubuntu 22.04、24.04 和 Debian 12。请在已审阅的本地源码根目录执行。使用 `sudo` 就是授予这份源码管理员权限，请先审阅两份文件清单和定时器指定的[定时检查服务](../deployment-center/systemd/codex-deploy-component-scheduled.service)。该服务文件纳入暂存源码摘要。在独立开发环境中完成[质量检查](../CONTRIBUTING.zh-CN.md)。

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl nginx passwd python3 python3-venv
BASE=https://center.example.org/codex-deploy
D=/opt/codex-deploy
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight --public-base-url "$BASE"
sudo /usr/bin/python3 -I -B release-tools/center_host.py install --public-base-url "$BASE"
curl -fsS http://127.0.0.1:8787/codex-deploy/health
```

执行前把 `center.example.org` 改成自己的域名，保留 `/codex-deploy` 路径。预检检查系统、工具、服务账户、目录、源码清单和回环端口，不会更改安装状态或连接上游。指定 `--from-backup` 时，还会在私有临时副本上检查导出内容，检查后移除副本。DNS、证书、上游连通性、依赖兼容性和可用磁盘空间需另行核实。遇到非本工具管理的已有安装、自定义服务覆盖配置或端口冲突，脚本会拒绝安装。已有部署中心请先看[旧版迁移](#迁移-v3-部署中心)。Nginx 配置由管理员单独接入。

在隐藏输入提示下，两次输入 12 至 256 个字符的独立强密码。隔离的自动配置程序也可以仅为本次调用设置 `CODEX_DEPLOY_BOOTSTRAP_PASSWORD`。不要将明文密码写入命令行或 Shell 历史。`install` 将生成 Argon2id 密码哈希、随机主密钥、令牌保护密钥和两对独立的 Ed25519 密钥，并启动一个只监听回环的 Web 进程。首次检查应返回 `status=ok` 和 `database=true`，发布字段此时仍为空。对健康的受管实例重复执行 `install` 会保留已有数据、配置和密钥。依赖安装失败时，修复后重试，脚本会在最终目录新建独立虚拟环境。

安装器仅读取 [requirements-center.lock](../requirements-center.lock)，使用二进制 wheel。需要离线安装时，在 `preflight`、`install` 或 `upgrade` 中加上 `--wheelhouse /absolute/wheels`，预先备齐目标 Python 版本和架构所需的直接与间接依赖。这个目录仅供部署中心安装使用，后面的组件检查仍需连接上游。

| 账户或角色 | 权限范围 |
| --- | --- |
| root | 持有 `versions/`、`current` 链接、服务单元、`/etc/codex-deploy.env`（0600）、`keys/` 和 `backups/`。不要用 `source` 执行环境文件。 |
| `codex-deploy` | 通过专用组读取模板签名私钥，运行 Web 并写入 `data/`。无法读取发布私钥或写入 `releases/`。 |
| `codex-deploy-sync` | 通过独立组读取发布私钥并写入 `releases/`。服务无法访问 Web 环境文件和模板私钥。 |
| 临时探测账户 | 在私有临时目录执行兼容性检查。只有签名账户可连接其套接字。 |
| `codex-deploy-data` | Web 服务和三个组件服务的附加组，用于共享 SQLite 数据库、WAL 和队列触发文件。不要加入日常登录账户。 |
| Nginx | 通过静态下载路径读取公开制品，其余请求反代到 `127.0.0.1:8787`。 |

将环境文件、两对密钥、数据库与签名制品一起保存在加密且访问受限的备份中。主密钥用于保护已有凭据，已安装客户端依靠公钥建立信任。常规升级不能重新生成这些密钥。

## 2. 本地签名与验证

以下命令适用于已独立验收的同一份源码。生产副本只包含运行文件，因此这里使用 `--skip-tests` 跳过开发测试。文件清单、翻译资源、签名、哈希和体积校验仍会执行。使用独立签名账户操作。第一次安装取 `VERSION` 中的版本号。

```bash
D=/opt/codex-deploy
PY="$D/current/.venv/bin/python"
TOOLS="$D/current/release-tools"
VERSION=$(cat "$D/current/VERSION")
sudo -u codex-deploy-sync "$PY" -I -B "$TOOLS/release.py" release --version "$VERSION" \
  --keys-dir "$D/keys" --release-dir "$D/releases" --skip-tests
"$PY" -I -B "$TOOLS/release.py" verify --require-runtime --keys-dir "$D/keys" --release-dir "$D/releases"
sudo -u codex-deploy test ! -r "$D/keys/release-private.pem"
sudo -u codex-deploy test ! -w "$D/releases"
sudo -u codex-deploy-sync test ! -r "$D/keys/config-template-private.pem"
```

同一版本不可覆盖。版本已存在时请验签核对，代码变化后使用新版本。`release.py` 只在本地产生网关源码包和签名，不上传文件，也不会创建公开发布。[网关白名单](../release-tools/gateway-files.txt)包含所有入口脚本和中英文资源，包内唯一的密钥文件是模板公钥。白名单外文件、链接、疑似敏感内容、Python 语法错误、依赖版本或资源不匹配，以及超过 **500 KiB（512,000 字节）** 的压缩包都会阻止签名。复现实验可设置 `SOURCE_DATE_EPOCH` 固定清单时间戳。比较字节时应使用相同源码、公钥、Python 与 zlib 版本。

随后显式初始化组件清单。该步骤访问 PyPI 和 Claude Code 分发站点，并执行 SDK 与 CLI 兼容性检查。目前的清单格式要求两种组件都通过验证，即使网关只使用 Codex。此过程无需真实 Bot、模型凭据或付费推理。systemd 签名进程通过私有 Unix 套接字传递候选版本信息。临时非特权账户负责执行上游代码，不能访问密钥、Web 环境文件、制品和数据库。探测服务不可用或结果不完整时，签名会被阻止。启用自动检查前请先审阅上游来源。旧版 CLI 在受管安装目录以外直接运行时仍使用本地探测，请仅在隔离测试环境使用此方式。

```bash
sudo systemctl start codex-deploy-component-bootstrap.service
"$PY" -I -B "$TOOLS/component_sync_cli.py" verify --json
sudo /usr/bin/python3 -I -B "$TOOLS/center_host.py" check
```

预期返回 `present=true`、`signature_valid=true` 和非空的组件版本 ID。`check` 还会核对数据库和网关签名包。首次检查失败或被阻止时，**不要开放安装**。查看 `sudo journalctl -u codex-deploy-component-bootstrap.service -n 60 --no-pager`，修复网络、磁盘空间或兼容性问题后再重试。禁止用未签名清单替代校验。

### 处理 Web 请求

新装时两个触发器都默认关闭。需要处理 Web 已提交的组件检查和回退时，启用路径单元。它通过 `codex-deploy-component-sync.service` 执行 `component_sync_cli.py sync --no-empty-check`。手动执行 `component_sync_cli.py sync` 默认也只消费队列。两者都会核对中断的任务，队列为空时即使遇到重复通知或数据库提交失败留下的触发文件，也不会检查上游。需要以服务账户和相同的隔离配置手动消费一次时，可启动 `codex-deploy-component-sync.service`。

```bash
sudo systemctl enable --now codex-deploy-component-sync.path
```

### 可选的每日检查

只有希望自动检查上游并在验证通过后发布时，才单独启用定时器。它每天在 UTC 04:15 后随机延迟最多 15 分钟运行，启动时可能补跑错过的轮次。仅该定时器触发 `codex-deploy-component-scheduled.service`（`component_sync_cli.py scheduled`）。服务要求定时器已启用且处于活动状态。已有发布者时跳过本轮，有排队任务时先消费并结束本轮，仅在队列起初为空时主动检查一次上游。需要立即检查时，使用 Web 检查按钮或显式执行 `check`。

```bash
sudo systemctl enable --now codex-deploy-component-sync.timer
```

分别用 `systemctl is-enabled` 和 `systemctl is-active` 核对每个触发器的开机启用状态和当前运行状态。要保留路径监听并停用自动检查，执行 `sudo systemctl disable --now codex-deploy-component-sync.timer`，等待已启动的任务结束。

## 3. 配置 HTTPS，验证公开路径

使用独立的 HTTPS 虚拟主机。将后台访问限制在可信管理员范围内，不对公网开放 8787 端口。确保目标主机能访问安装、配置模板和发布文件。第一个 `include` 在 Nginx 的 `http` 中只配置一次，置于虚拟主机之前；第二个放入对应的 TLS `server` 中。替换证书路径。不要让 CDN、负载均衡、错误日志或访问日志记录一次性 URL。示例假定 Nginx 直接获取真实客户端 IP。如有前置反代，请独立配置可信代理地址。

```nginx
# Inside http, before server blocks
include /opt/codex-deploy/current/release-tools/nginx-http.conf;

server {
    listen 443 ssl;
    server_name center.example.org;
    ssl_certificate /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;
    include /opt/codex-deploy/current/deployment-center/nginx-location.conf;
}
```

```bash
sudo nginx -t && sudo systemctl reload nginx
curl -fsS "$BASE/health"
curl -fsS "$BASE/releases/latest.json" | cmp - "$D/releases/latest.json"
curl -fsS "$BASE/releases/components.json.sig" | cmp - "$D/releases/components.json.sig"
curl -sS -o /dev/null -w '%{http_code}\n' "$BASE/releases/release-private.pem"  # 404
```

将两个公开响应与本机已验签的文件进行比对。不要用 `-k` 跳过证书验证。打开 `$BASE/` 登录，选择语言，核对签名版本和配置模板，再绑定专用 Bot 并生成一次性安装命令。验证 Bot 和接管已有 webhook 是两个独立操作。在目标机审阅脚本，核对界面显示的摘要。安装命令和链接都属于临时凭据，请遵守界面所示有效期，不要粘贴到公开问题中。部署中心离线后，已安装的网关仍可独立运行。

**覆盖安装网关前**，先备份目标主机，沿用原 Bot 和私聊所有者。同一数字 ID 的 Bot 可以更换令牌。更换 Bot 时，请单独安装并使用独立收件箱。遇到 `BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION`，请勿重置消息游标或直接修改数据库。

选择官方服务并将密钥留空，重装时会保留主机上的原有绑定，包括自定义端点或 CLI 登录。新装时该引擎保持未配置。需要换绑时，请明确选择 **Codex CLI 登录**或填写完整的密钥和端点。选择**在主机上停用此引擎**后，需要先确认才能生成安装命令。安装时会停用现有绑定并保留历史凭据版本。相关任务尚未完成时，安装将中止。旧版 API 客户端可省略对应引擎的 `*_auth_mode`、端点和密钥来保留绑定。显式传入 `unconfigured` 会停用绑定。重装仍可能应用新设置，请单独核对签名模板和模型选择。

[查看部署中心界面示例](assets/center-zh-CN.png)，了解 Bot 绑定入口和组件签名状态。截图使用本地 HTTP 连接和合成数据。远程访问时若看到 HTTP 警告，请先检查 HTTPS 配置，再输入凭据。

## 4. 升级与恢复

### 切换前核对新旧网关版本

以下流程适用于已有签名下载通道的受管 4.x 部署中心。整个维护窗口内关闭公开访问，**包括静态下载**。等待安装和组件任务结束，记录两个触发器的状态后暂停它们，同时暂停其他发布和清理任务。备份密钥、环境、数据库及完整的 `releases/` 目录。在已审阅的目标源码根目录用同一个 Bash 会话逐步执行。任何命令失败或摘要不符都要停止。首次发布按第 2 节操作。

中心快照关联保留的代码、数据库和生效的组件清单及签名。**升级和回滚都不会替你切换网关下载版本。** `center_host.py check` 使用当前安装的中心工具检查 `latest.json`。例如白名单增加 `LICENSE` 和 `THIRD_PARTY_NOTICES.md` 后，两代签名均有效的包也可能无法通过对方的严格检查。

```bash
D=/opt/codex-deploy
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight &&
PREVIOUS=$(readlink -e "$D/current") &&
"$PREVIOUS/.venv/bin/python" -I -B "$PREVIOUS/release-tools/release.py" verify --require-runtime \
  --keys-dir "$D/keys" --release-dir "$D/releases"
```

记录 `PREVIOUS` 解析出的实际目录并保留其中的虚拟环境，保存验签输出中的归档名、大小和 SHA-256。把 `OLD_GW` 设为已核验归档名中的网关版本 `X.Y.Z`，它可能与中心的 `VERSION` 不同。保留对应版本的压缩包、清单和签名供回退使用。

把 `TARGET_ROOT` 设为已审阅的目标中心源码目录，把 `NEXT_GW` 设为计划提供的网关版本，把 `TARGET_PY` 设为已安装目标中心锁定依赖的可信 Python，把 `TARGET_KEYS` 设为 root 控制的现有签名密钥目录，把 `STAGE_RELEASES` 设为新的非公开目录。必须调用**目标源码自带的** `release-tools/release.py`。给另一份工具传 `--project-root` 仍会使用那份工具自己的白名单。

- **已有版本。** 对照已批准的发布记录核实签名包的大小和 SHA-256。仅凭版本相同或格式检查通过，无法确认是同一份制品。同名不同内容时立即停止。`release` 拒绝覆盖版本化文件。请在已审阅的源码中分配未占用的更高版本号并重新构建，切勿改名、删除或替换已有三件套。
- **新版本。** 授权签名人员用目标工具在新的非公开目录生成三份带版本的文件。`release` 会立即切换该目录的 `latest`。先在该目录严格核验清单和签名，再只把三份带版本的文件作为普通文件复制到 `$D/releases`。目标已存在时立即停止，保留当前两份 `latest` 文件不动。

```bash
TARGET_ROOT=/srv/reviewed/codex-tg-target
TARGET_PY=/srv/reviewed/codex-tg-target/.venv/bin/python
TARGET_KEYS="$D/keys"
STAGE_RELEASES="$D/.staged-releases-${NEXT_GW:?}"
test ! -e "$STAGE_RELEASES"
sudo -u codex-deploy-sync mkdir -m 0700 "$STAGE_RELEASES"
sudo -u codex-deploy-sync "$TARGET_PY" -I -B "$TARGET_ROOT/release-tools/release.py" release --version "$NEXT_GW"   --project-root "$TARGET_ROOT" --keys-dir "$TARGET_KEYS" --release-dir "$STAGE_RELEASES"
sudo -u codex-deploy-sync "$TARGET_PY" -I -B "$TARGET_ROOT/release-tools/release.py" verify --require-runtime --version "$NEXT_GW"   --keys-dir "$TARGET_KEYS" --release-dir "$STAGE_RELEASES"
for name in "codex-tg-${NEXT_GW}.tar.gz" "codex-tg-${NEXT_GW}.json" "codex-tg-${NEXT_GW}.json.sig"; do
  test ! -e "$D/releases/$name"
  sudo -u codex-deploy-sync install -m 0644 "$STAGE_RELEASES/$name" "$D/releases/$name"
done
```


即使打算沿用当前网关，也要在最终目录按**指定版本**预检。将输出的归档名、大小、摘要与已批准的签名制品记录比对。若失败，保留当前配套版本，先解决不一致再升级。

```bash
"${TARGET_PY:?}" -I -B release-tools/release.py verify --require-runtime --version "${NEXT_GW:?}" \
  --keys-dir "$D/keys" --release-dir "$D/releases"
```

### 先升级中心，再切换下载通道

`preflight` 和 `upgrade` 会按 `X.Y.Z` 的三个数字逐项比较已安装版本和候选源码的 `VERSION`。若版本较旧或无法识别，脚本会在创建新环境或停服前拒绝操作。同版本的源码摘要有变化时可以更新。恢复较早版本必须用 `rollback` 指定匹配的代码和数据库快照，并显式传入 `--accept-data-loss`。

```bash
sudo /usr/bin/python3 -I -B release-tools/center_host.py upgrade
```

队列、定时检查或初始化服务仍在工作时，维护工具会拒绝切换。它会停止 Web，在 `backups/` 下保存数据库快照，安装服务单元，切换 `current` 并等待本机健康检查。将输出的 `SNAPSHOT_ID` 与 `PREVIOUS`、`OLD_GW` 一起记录。启动失败时，工具会尝试恢复原代码、数据库和生效的组件清单及签名。先核实实际运行的中心，再决定如何处理通道。恢复失败时保持所有写入进程离线。

确认 `current` 指向目标中心。需要更换网关下载版本时，用刚安装的中心工具执行下列命令。已核验的通道与目标一致时跳过激活。

```bash
sudo -u codex-deploy-sync "$D/current/.venv/bin/python" -I -B "$D/current/release-tools/release.py" \
  activate --require-runtime --version "${NEXT_GW:?}" --keys-dir "$D/keys" --release-dir "$D/releases"
```

### 开放前复核当前配套版本

切换或回退后都要执行以下检查。这里省略 `--version`，让工具将当前清单和独立签名与对应的版本化文件逐一核对。

```bash
D=/opt/codex-deploy
PY="$D/current/.venv/bin/python"
TOOLS="$D/current/release-tools"
"$PY" -I -B "$TOOLS/release.py" verify --require-runtime --keys-dir "$D/keys" --release-dir "$D/releases" &&
"$PY" -I -B "$TOOLS/component_sync_cli.py" verify --json &&
sudo /usr/bin/python3 -I -B release-tools/center_host.py check
```

核实网关版本及摘要符合预期，组件返回 `present=true`、`signature_valid=true` 和预期的版本 ID。保持访问受限，重复第 3 节的 Nginx 和 HTTPS 检查。全部通过后再开放流量，并按原记录恢复触发器。维护工具只重启切换时仍处于活动状态的触发器，不改变开机启用状态。手动停止的触发器需手动恢复。

### 恢复原配套版本

完整的 `backups/SNAPSHOT_ID/` 包含 `snapshot.json`、`version`、`deploy.db`，以及捕获时存在的 `deploy.db-wal` 和 `deploy.db-journal`。数据库有 `ACTIVE` 组件记录时，快照顶层还必须有 `components.json` 和 `components.json.sig`。没有 `ACTIVE` 记录时，两份文件都应缺省。格式版本 1 的清单将快照 ID 与保留的代码目录、已验证的源码摘要绑定，记录各文件的大小和 SHA-256，用 `null` 明确标注缺失项。临时索引 `deploy.db-shm` 不封存，由 SQLite 重建。请保留原目录名及全部文件，由 root 私有保管。校验和可以发现文件变化，清单可信度取决于目录保护措施。

`rollback` 会在**停服前**核对清单、保留的代码和 SQLite 数据。替换现有数据前再次检查，自动恢复也走相同的校验流程。SQLite 只打开带有原日志的临时副本，校验完整性、核心表和迁移版本。请为暂存和检查副本预留空间。即使主库完整性检查通过，部分已提交记录仍可能只在 WAL 中。旧快照没有清单、文件缺失或多出、摘要不符时，工具会拒绝恢复。请找回完整原件或使用另行验证的备份。切勿补造清单、丢弃日志或混用不同快照的文件。

还原数据库会丢失其后的写入，可能恢复已领取的令牌或旧会话。保持站点离线。如果已经接收过新请求，必须先核对这些记录。密钥、环境、Nginx 和完整的 `releases/` 目录应另做加密备份。升级快照从该目录中仅复制生效的组件清单和签名。不要让旧代码直接打开已迁移的新数据库。

重新开放流量前，如需回退，取出原先记录的 `$D/versions` 下的 `PREVIOUS` 目录、`OLD_GW` 和配套的 `SNAPSHOT_ID`。先用**保留的旧中心**工具严格核验旧网关，并与原摘要比对。无法确认配套时立即停止。

```bash
D=/opt/codex-deploy
"${PREVIOUS:?}/.venv/bin/python" -I -B "$PREVIOUS/release-tools/release.py" \
  verify --require-runtime --version "${OLD_GW:?}" --keys-dir "$D/keys" --release-dir "$D/releases"
```

用已审阅的新版维护工具恢复中心与数据库。只有恢复出的目录与记录一致，才调用恢复后的中心工具回切下载通道。随后按“开放前复核当前配套版本”重新检查，并核对原摘要。仅数据库恢复成功还不能开放访问。任一步骤失败时保持入口关闭，分别核实 `current` 和签名通道。

```bash
sudo /usr/bin/python3 -I -B release-tools/center_host.py rollback \
  --snapshot "${SNAPSHOT_ID:?}" --accept-data-loss &&
test "$(readlink -e "$D/current")" = "${PREVIOUS:?}" &&
sudo -u codex-deploy-sync "$D/current/.venv/bin/python" -I -B "$D/current/release-tools/release.py" \
  activate --require-runtime --version "${OLD_GW:?}" --keys-dir "$D/keys" --release-dir "$D/releases"
```

若恢复到由路径和定时器共用一个 `sync` 服务的旧版本，本版维护工具会继续分离两个入口。安装的队列服务带 `sync --no-empty-check`，只有受定时器状态约束的服务使用旧版的裸 `sync`。保留的旧源码不变。后续维护仍使用已审阅的新版 `center_host.py`，手动消费时启动队列服务。旧版 CLI 直接运行 `sync` 仍可能检查上游。

### 仅切换网关下载通道

`verify --require-runtime` 和 `activate --require-runtime` 会检查所选工具的白名单、文件权限、Python 语法、双语资源、依赖版本和模板公钥。普通 `verify` 可核对历史签名与哈希，无法确认运行时兼容性。切勿去掉 `--require-runtime` 强行切换。

若只切换到兼容的已签名 4.x 版本，保持中心不变，关闭下载，用当前中心的工具按上述步骤核验指定版本、激活并复核当前通道。这只改变后续下载版本，不会自动降级现有网关。组件版本可在启用 `.path` 后从 Web 历史记录单独回退。

`latest.json` 与独立签名分别原子替换。切换时跨越两个版本的请求可能拿到不匹配的文件。应拒绝验签失败的结果，切换完成后重新获取整对文件。突然断电时，先保持站点离线，确认有无发布进程，再检查 `.gateway-release.lock` 和 `.gateway-*`。保留恢复文件，用 `verify --require-runtime --version X.Y.Z` 验证完整版本。只有确认发布进程已退出，才能清理遗留的空锁目录。用配套工具的 `activate --require-runtime --version X.Y.Z` 重建当前指针。先执行 `prune_releases.py --release-dir "$D/releases"` 预览清理范围，确认没有正在发布的制品，暂停触发器、定时器并等签名任务结束，再考虑 `--apply`。另行保留需要回退的历史版本。

## 迁移 v3 部署中心

请使用**另一台新主机**，保持原有 HTTPS 地址。将原虚拟机作为回退点，不要在旧的非受管目录上覆盖安装。关闭入口，等待已有安装和组件任务结束，记下原来启用的触发器，停止旧进程。导出一致的 SQLite 备份、原环境文件、四个 PEM 文件和签名制品。请在旧主机上使用已审阅的新源码和 Python 3.10+ 运行导出工具。以下示例使用原有标准路径，每次使用新的私有目录。确认队列、定时检查和初始化服务均已结束。旧主机可能没有独立定时检查服务，继续前请确认每个已安装的服务均已停止。导出完成前持续暂停发布及全部写入。

```bash
sudo systemctl stop codex-deploy-component-sync.timer codex-deploy-component-sync.path
sudo systemctl is-active codex-deploy-component-sync.service \
  codex-deploy-component-scheduled.service codex-deploy-component-bootstrap.service
sudo systemctl stop codex-deploy.service
B=/root/center-export
sudo mkdir -m 0700 "$B"
sudo install -m 0600 /etc/codex-deploy.env "$B/codex-deploy.env"
sudo cp -a /opt/codex-deploy/keys /opt/codex-deploy/releases "$B/"
sudo /usr/bin/python3 -I -B release-tools/center_restore.py \
  --data-dir /opt/codex-deploy/data --output "$B"
sudo sha256sum "$B/snapshot.json"
```

`--data-dir` 必须指向已停服的原始数据目录。`--output` 目录里最初只能有 `codex-deploy.env`、`keys/` 和 `releases/`。导出工具在私有副本上读取数据库和现有 WAL 或回滚日志，用 SQLite 备份接口生成并验证独立的 `deploy.db`，再用 `snapshot.json` 一并封存环境文件、密钥和发布历史。工具会拒绝给预先复制的数据库补清单。迁移导出与升级快照应分开保管。

通过私密加密通道转移整个导出目录，通过另一条可信通道传递源端的清单摘要。新主机上的备份目录应归 root 所有，权限为 0700，不含链接。先将第一条命令的结果与可信摘要核对，一致后再使用原来的 `BASE` 在已审阅的新源码目录继续执行。

```bash
sudo sha256sum /root/center-export/snapshot.json
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight --public-base-url "$BASE" --from-backup /root/center-export
sudo /usr/bin/python3 -I -B release-tools/center_host.py install --public-base-url "$BASE" --from-backup /root/center-export
```

`preflight` 和 `install` 在暂存源码或创建账户前核对封存清单与 SQLite 副本，导入时还会复查暂存数据。旧导出没有清单，或导出目录意外出现 WAL、SHM 或回滚日志时，请从完好的原主机重新导出。导入程序要求旧版双引号格式的环境文件、匹配的密钥对、独立完整的数据库及已签名的网关制品。必须包含 `releases/latest.json`、`releases/latest.json.sig` 及对应版本的清单、签名和压缩包。仅在数据库有 `ACTIVE` 组件记录时，才必须同时提供 `releases/components.json` 和 `releases/components.json.sig`，且内容须与该记录匹配。无生效记录时两份文件都应缺省，在开放安装前完成组件初始化。保留原密码哈希、主密钥、令牌保护密钥、数据库、可信密钥与验证通过的发布历史。服务路径按新布局重建，额外环境变量不会被带入，请独立审阅并重新应用自定义配置。首次 Web 启动时，正常数据库迁移只作用于新副本。生成新安装命令前，务必先发布匹配的 4.x 网关，重复上述校验，并检查一份旧模板与一个已有客户端。迁移失败时隔离新主机，恢复旧机的服务、原触发器和流量。不能让两套数据库同时对外服务。

### 快照的恢复范围

回滚会恢复 SQLite 记录对应的组件状态。回到未发布状态时移除线上组件清单和签名。有生效版本时同时恢复已验证的清单和签名，若该版本的归档已被清理，还可用这两份文件补回。若归档内容冲突，恢复会中止。数据库存在活跃组件时，缺失签名组件对的旧快照不能直接恢复。尚未发布任何组件的部署中心仍可迁移。回滚不会改变已部署主机上的网关软件或个人工作区。

导出或升级前，先等签名进程核对并完成未结束的切换，再停止新请求和所有写入进程。若签名进程在切换前中断，下次运行会将遗留任务标为 `COMPONENT_SYNC_INTERRUPTED`。重新提交前请先核对当前版本和任务历史。网页写入触发文件失败时会撤销本次入队。若无法确认结果，请刷新任务历史后再决定是否重试。

离线检查会核验 SQLite 预写日志（WAL）的文件头、帧边界、盐值和校验和链。无法确认来源的尾部会被保守拒绝，包括某些正常检查点操作后残留的旧帧。仅凭 WAL 无法证明完整事务从未被移除。请将原数据库和配套日志一并保留，使用完整且已验明的备份，或从已确认完好且已停写的源端重新采集。禁止删除或截断存疑的 WAL、拼接其他日志或重建 `snapshot.json`。

## 排障与停用

- 恢复中断或自动恢复失败时，请保持站点离线，确认 Web、写入进程和触发器均已停止。保留 `backups/`、`.restore-data/`、`releases/.gateway-release.lock/`、所有 `.restore-*` 暂存目录、`data/` 和原始导出。存在 `.restore-data/` 时工具会阻止继续维护，切勿删除它来强行重试。请在隔离环境恢复已核实匹配的代码和数据库，核对写入记录后再开放访问。若迁移中断，请保留完好的原主机并换用全新的目标环境。
- 登录失败时核对 HTTPS 域名和路径、Cookie 与反向代理头。出现 502 时检查 `sudo journalctl -u codex-deploy.service -n 60 --no-pager` 和回环健康接口。不要分享未经脱敏的日志。
- 权限报错时用 `stat` 核对私钥和 SQLite 数据库，检查 `systemctl cat codex-deploy.service`。不要授权 Web 读取发布私钥或改成 root 运行。
- 用 `--locale zh-CN --help` 或 `--locale en --help` 查看帮助。`CODEX_TG_LANGUAGE` 优先于系统语言，未知语言回退英文。`--json` 保留原有字段名和状态码。
- 停用时先撤下 Nginx 的两个 `include`，验证并重新加载，禁用并停止两个触发器，等三个组件服务全部结束，再执行 `sudo systemctl disable --now codex-deploy.service`。仅移除 `/etc/systemd/system/` 下已确认属于部署中心的服务单元，再运行 `sudo systemctl daemon-reload`。在确认备份和保留策略之前，保留 `/opt/codex-deploy`、`/etc/codex-deploy.env` 和禁止登录的服务账户。已安装的网关可以继续运行，但无法通过该中心下载版本或同步模板。

## 官方参考

2026-12-18 核对了 [Python venv](https://docs.python.org/3/library/venv.html)、[gzip](https://docs.python.org/3/library/gzip.html)、[tarfile](https://docs.python.org/3/library/tarfile.html)、[Ed25519](https://cryptography.io/en/latest/hazmat/primitives/asymmetric/ed25519/)、[systemd 套接字](https://www.freedesktop.org/software/systemd/man/latest/systemd.socket.html)、[systemd 进程隔离](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)、[Uvicorn 设置](https://uvicorn.dev/settings/)、[Nginx 限流](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html)和[反向代理请求头](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)。
