# 参与 Codex TG 项目

[English](CONTRIBUTING.md) · [行为准则](CODE_OF_CONDUCT.md) · [安全政策](SECURITY.md) · [第三方声明](THIRD_PARTY_NOTICES.md)

欢迎用中文或英文参与。第一次贡献可以从一个能复现的问题、一条试跑过的命令示例或一处更清楚的译文开始。如需从稳定版本开始，可检出 [v4.0.0](https://github.com/hdd290187-web/codex-tg-deploy/releases/tag/v4.0.0)。请用 `git rev-parse HEAD` 记录测试时的提交，并说明本地还有哪些改动。

[环境准备](#先跑一组小测试) · [按改动选测试](#根据改动选择测试) · [CI](#在本地复现质量检查) · [审查](#提出改动与审查) · [发布演练](#在本地演练网关发布)

## 公开之前先检查

- 提交公开的[缺陷报告](.github/ISSUE_TEMPLATE/01-bug.yml)时，请写明组件、系统和架构、Python 版本、相关引擎或浏览器版本、语言、安装或升级路径、最短复现步骤、预期和实际结果。提出[功能建议](.github/ISSUE_TEMPLATE/02-feature.yml)时，说明哪一步受阻，并给出一项可观察的验收条件。先查找已有讨论，避免重复。
- 疑似安全漏洞请按[安全政策](SECURITY.md)处理。核实私密渠道前，详细材料留在本地。请勿在公开 Issue、拉取请求、提交或截图里披露敏感细节。删除令牌、一次性命令、私有地址、Cookie、用户和聊天 ID、提示词、个人路径与密钥，只保留必要的脱敏片段。数据库、上传文件、备份、签名密钥和发布包都不要放进 Git。
- 本项目自有内容采用 [MIT 许可证](LICENSE)。请确保你有权按该许可提交自己的贡献。注明[第三方材料](THIRD_PARTY_NOTICES.md)的来源、许可条件及需保留的声明。权利不明的内容请在合入前标出并核实。调用独立安装的工具与随包分发该工具有不同的要求。

## 先跑一组小测试

使用干净的检出和可丢弃的隔离环境，不带入个人 CLI 登录状态、服务商密钥或服务配置。从仓库根目录执行。先确认 `git --version` 可用，首测会在临时仓库中应用示例补丁。下方 Bash 示例使用 Python 3.12。Windows 下可用 `py -3.12 -m venv .venv` 建环境，再用 `.venv\Scripts\python.exe` 运行 Python 步骤。Linux 专用检查请在隔离的 Linux 环境中执行。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements-center.lock -r gateway/requirements.lock -r requirements-dev.lock
.venv/bin/python -m pip check
.venv/bin/python -m pytest tests/test_command_reference.py tests/demo/
```

这组测试会把两份速查和网关实际注册的命令逐项比对，再用模拟 Bot 和引擎跑中英文演示。演示在临时副本里运行修复前后的示例测试。修复前应只有 `test_blank_fields` 失败，修复后 3 项全部通过。外层 pytest 应成功结束。想在浏览器里体验同一流程，可以运行 `.venv/bin/python scripts/demo.py --lang zh-CN`，打开终端显示的本机地址，点「停止演示」或按 Ctrl+C 退出。

优先复用项目中的模拟实现和 pytest 的 `tmp_path`，使用合成身份、临时生成的测试密钥和独立的回环端口。测试不可连接真实 Bot、webhook、付费模型端点、生产数据库或正在运行的服务。下载依赖、审计依赖和运行安装矩阵可能需要联网。请将个人数据和凭据留在这些环境之外。

## 根据改动选择测试

### Telegram 命令

核对[命令表](gateway/codex_tg/router/context.py)、[路由](gateway/codex_tg/router/commands.py)、[消息入口](gateway/codex_tg/app.py)和按钮回调。同步更新双语帮助和[英文速查](docs/telegram.md)、[中文速查](docs/telegram.zh-CN.md)。每条命令在表中单列一行，菜单项标 ★。保留 `/goal` 四个选项的可解析示例，以及 `/update check` 和各更新模式的写法。验证旧按钮、所有者校验、跨话题隔离、确认过期和重复点击。

```bash
.venv/bin/python -m pytest tests/test_command_reference.py tests/gateway/test_commands_callbacks.py \
  tests/gateway/test_telegram_command_safety.py tests/gateway/test_telegram_workspaces.py \
  tests/gateway/test_telegram_i18n.py \
  tests/gateway/test_commander_flow.py tests/gateway/test_router_callbacks_and_ops.py
```

### Web 与翻译

更新模板、静态资源和两份 [Web 语言资源](deployment-center/codex_deploy/locales)。`en` 和 `zh-CN` 的键、命名占位符及格式要匹配。受影响时同步检查[网关](gateway/codex_tg/locales)、[更新器](gateway/codex_tg/updater/locales)和[发布工具](release-tools/locales)。保留用户原文、命令字、`callback_data`、链接、API 返回码和持久化枚举。验证回退、转义及并发访问。Telegram 的回调数据按 UTF-8 编码后不能超过 64 字节，还要测试长消息分片的边界。运行 `tests/center/` 和 `tests/e2e_web/`。在 360、390、768、1440 像素宽度下检查双语布局、键盘操作、主题、错误提示、未保存内容和控制台输出。

### 存储与迁移

分别核对[网关迁移](gateway/codex_tg/storage/migrations.py)和[部署中心数据库](deployment-center/codex_deploy/db.py)。用合成的新库和旧库样本验证重复启动、迁移中断、匹配版本与数据一起回退，以及权限、凭据、历史和语言偏好。运行 `tests/gateway/test_storage_migrations.py`、`tests/gateway/test_migrate_helper.py`、`tests/center/test_db_v241_migration.py` 及安装矩阵。写明不兼容点、备份要求和恢复限制。

### 引擎与任务

默认模板及校验逻辑集中在 [config_defaults.py](gateway/codex_tg/config_defaults.py)。核对实际启动参数和环境变量，测试仅启用 Codex、选装 Claude、自定义端点、目录边界、文件投递、重启和明确确认的重试。先跑 `tests/gateway/test_engine_policy.py` 和 `tests/gateway/test_task_recovery.py`。禁止静默提权、把密钥转给新端点或自动重跑可能已产生副作用的任务。

### 兼容性和依赖

保持 Python 3.10 兼容。按 [pyproject.toml](pyproject.toml) 中的 `py310` 目标运行 Ruff，遵守指定模块的严格 mypy 检查。使用 `from __future__ import annotations` 和 `timezone.utc`，定义字符串枚举时继承 `str` 和 `Enum`。Python 3.10 缺少 `tomllib` 时回退到 `tomli`。服务单元统一放在 `gateway/systemd/` 和 `deployment-center/systemd/`。Web 进程不得读取发布私钥或写入发布目录。模板签名与版本签名分开管理。用模拟的 Telegram 响应分别测试 Bot 验证和 webhook 接管两个操作。

按需调整[网关](gateway/requirements.lock)、[部署中心](requirements-center.lock)和[开发工具](requirements-dev.lock)中的版本锁定。修改部署中心锁文件后，将它复制到 `deployment-center/requirements.txt`，以便 GitHub 单独读取该目录。运行 `scripts/check_project.py` 可检查两个文件是否一致。`openai-codex` 和 `openai-codex-cli-bin` 必须锁定到相同版本，同时核对基线和兼容测试。说明依赖变更的原因，审查间接依赖和第三方声明，再分别在两套 Python 的干净环境中一起安装三份锁文件。不要用整台开发机的 `pip freeze` 结果覆盖锁文件。

## 在本地复现质量检查

[quality.yml](.github/workflows/quality.yml) 的触发条件包括向 `main` 或 `v3.0` 推送、向这两个分支发起拉取请求，以及手动触发。每个作业用独立的干净环境。以下命令假设已经安装三份锁文件。遇到检查失败，请停下来记录具体原因。

### 静态检查与仓库检查

使用 Python 3.12、Bash 和 ShellCheck。mypy 在 Linux 上执行四组静态检查，分别以 Linux 和 Windows 的 Python 3.10、3.12 为目标。如在 Windows 上实际运行测试，请单独记录结果。

```bash
.venv/bin/ruff check .
.venv/bin/mypy --platform linux gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/mypy --platform linux --python-version 3.10 gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/mypy --platform win32 gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/mypy --platform win32 --python-version 3.10 gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/python -m compileall -q gateway/ deployment-center/ release-tools/ scripts/ installer/ examples/
shell_files=(installer/*.sh tests/installer_matrix/*.sh tests/installer_matrix/fake-systemctl)
for script in "${shell_files[@]}"; do bash -n "$script" || exit 1; done
shellcheck "${shell_files[@]}"
.venv/bin/python scripts/secret_scan.py --tracked
.venv/bin/python scripts/check_project.py
```

`--tracked` 不包含 Git 尚未跟踪的新文件。用同一解释器运行 `scripts/secret_scan.py --working` 可纳入未被忽略的新文件，用 `--staged` 检查暂存区。还要人工检查差异和图片。`scripts/check_project.py` 核对项目资源、元数据和文档。

单独建立临时环境运行 `pip-audit`。先审计两份运行时锁文件和已安装的项目环境，再添加浏览器工具。完成后清理审计环境。

```bash
audit_dir=$(mktemp -d) || exit 1
python3.12 -m venv "$audit_dir"
"$audit_dir/bin/python" -m pip install --upgrade pip pip-audit
"$audit_dir/bin/pip-audit" -r gateway/requirements.lock --no-deps
"$audit_dir/bin/pip-audit" -r requirements-center.lock --no-deps
site_pkgs=$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
"$audit_dir/bin/pip-audit" --path "$site_pkgs"
```

### 运行测试与浏览器检查

分别使用 **Python 3.10 和 3.12**，在独立检出或作业中重复环境初始化及 `pip check`。测试 3.10 时将建环境的命令换成 `python3.10 -m venv .venv`。两套环境都要实际运行下方命令。网关和部署中心合计的覆盖率门槛为 80%，计入分支覆盖。保留既有门槛和有效断言。

测试会在工作区沙箱中调用锁定版本的 Codex CLI，无需登录服务商。Ubuntu 24.04 可能拒绝设置回环接口并报 `RTM_NEWADDR`。请参照[一次性虚拟机验证步骤](docs/offline-flow.zh-CN.md)，保留系统限制。托管 CI 会在检出代码前按需加载 Ubuntu 发行版自带的 `bwrap-userns-restrict` 配置。两个 Python 版本都执行同样的用例和断言。

```bash
.venv/bin/python -m pytest --ignore=tests/e2e_web --cov --cov-report=term-missing --cov-fail-under=80
```

两套 Python 的覆盖率测试通过后，CI 还会分别执行一次[离线 CLI 验证](docs/offline-flow.zh-CN.md)。此步骤启动锁定版本的真实 CLI，Telegram 和模型响应都来自回环夹具。请在可丢弃的 Linux 测试环境中以普通用户运行，需有 Git、`ip`、`unshare`、`runuser` 和非交互式 `sudo` 权限。下面的命令只在新网络命名空间中启用回环接口，随后切回原用户执行测试。

```bash
sudo -n unshare --net -- /bin/bash -ec '
  ip link set dev lo up
  exec /usr/sbin/runuser -u "$1" -- "$2" -IB tests/offline_flow/run.py
' bash "$(id -un)" "$PWD/.venv/bin/python"
```

退出码为 0 且打印 `PASS OFFLINE_FLOW` 才算通过。缺少权限或无法隔离网络时，单独记录为受阻，保留隔离限制。普通 pytest 结果不能替代这一步。

浏览器作业在 Python 3.12 环境中额外安装 Playwright、Chromium 和系统依赖。`--with-deps` 可能安装系统软件包，请使用可丢弃的 Linux 环境。检查浏览器用例是否确实执行。

```bash
.venv/bin/python -m pip install playwright==1.65.3
.venv/bin/playwright install --with-deps chromium
.venv/bin/python -m pytest tests/e2e_web/ -v
```

### 安装矩阵

准备可丢弃的 Docker 测试环境，保留完整 Git 历史，以便提取固定的 3.2.0 样本。使用仓库中的矩阵入口。场景会在来宾系统内写入系统目录并创建服务账户，切勿在日常主机上直接运行 `run_scenario.sh`。

```bash
bash tests/installer_matrix/run_matrix.sh --os ubuntu:22.04,ubuntu:24.04,debian:12 --scenarios A,B,C,D,E,F,G,H
```

CI 按发行版拆分这 **24 个组合**。A 验证全新安装，B 验证遗留覆盖安装，C 验证完整性校验失败时拒绝安装，D 验证自动回滚，E 验证从 2.4.1 原地迁移，F 验证从 3.2.0 升级，G 验证使用 API 密钥从源码单机安装，H 验证交互首装和私聊绑定。Docker 使用 `fake-systemctl`。真实 systemd 验证请按[隔离来宾系统说明](tests/installer_matrix/README.md)执行并单独报告。

## 提出改动与审查

1. 获得相应授权后，从目标基线创建独立的工作分支，一次处理一个问题。修复缺陷时，先在基线提交上用一个小测试或明确步骤复现失败。把改动限制在相关范围内，重复同一检查，再运行受影响的测试集。涉及兼容性时，为旧行为保留回归断言。
2. 确认目标分支，运行 `git diff --check`，再检查完整差异和新增文件。按[拉取请求模板](.github/PULL_REQUEST_TEMPLATE.md)写明原因、基线提交、环境、可重复的步骤、预期与实际结果、命令和结论。分别注明跳过、受阻和未运行项及原因。界面改动请附双语脱敏示例。解释迁移、权限变化、回退及无法恢复的数据。同步更新受影响的两份语言文档。用户能感知的变化写入[变更日志的 Unreleased 部分](CHANGELOG.md)。
3. 维护者先在基线上独立复现，执行新代码前先读差异，再在全新、无特权的沙箱中对拟合入版本重复验证。环境里不要放签名或部署密钥。审查异常路径、旧数据、两种语言、打包内容、来源与恢复步骤。核对日志和 CI 对应的提交是否正是当前评审版本。合入前记录剩余风险并要求补齐缺失的证据。

## 在本地演练网关发布

发布准备由维护者单独进行。核对 `VERSION`、`pyproject.toml`、两个包的 `__version__`、安装器的版本假设和变更日志。候选版仍放在 **Unreleased** 下。运行时文件变化时，同步维护[网关](release-tools/gateway-files.txt)和[部署中心](release-tools/center-files.txt)文件清单。检查解包后能否载入两套语言资源。遇到缺失、多余或含敏感信息的文件，先查明原因。

在[变更日志](CHANGELOG.md)当前版本标题下方维护 `gateway-notes` 注释。按 `[en]` 和 `[zh-CN]` 的顺序各写一行纯文本，标签后留一个空格。两行连同标签和换行合计不超过 800 个字符。说明升级前的备份和回退要求，完整变更记录留在注释外。用 `tests/center/test_release_tools.py` 和 `tests/center/test_release_integrity.py` 验证签名清单、双语预览及旧版单语说明。

完成以上质量检查后，在装好浏览器依赖的干净、可丢弃的检出中演练。下面的 Bash 示例把两对临时 Ed25519 测试密钥、输出和版本文件都放在仓库外。任何一步失败就停止。禁止使用真实密钥、上传演练产物或让客户端信任测试密钥。

```bash
scratch=$(mktemp -d) || exit 1
version=$(cat VERSION)
.venv/bin/python release-tools/bootstrap_keys.py --keys-dir "$scratch/keys"
.venv/bin/python release-tools/release.py release --version "$version" \
  --version-file "$scratch/VERSION" --keys-dir "$scratch/keys" --release-dir "$scratch/output"
.venv/bin/python release-tools/release.py verify --require-runtime --keys-dir "$scratch/keys" --release-dir "$scratch/output"
.venv/bin/python scripts/secret_scan.py --archive "$scratch/output/codex-tg-$version.tar.gz"
```

`release` 会执行工具自带的检查并写出本地文件。`verify` 核对已签名的 `latest.json`、对应版本的清单、归档文件名、大小和 SHA-256 摘要。`--require-runtime` 还会核对安装入口、包版本、语言资源、SDK 和 CLI 的版本锁定及模板公钥。网关归档上限为 500 KiB。记录版本、提交、摘要和测试结果，再清理演练环境。已用过的版本号不应对应不同内容。`activate` 会改变本地发布指针，单纯验签无需执行。组件清单另有独立流程。权利、评审、迁移和验证问题解决并取得明确的发布授权后，才可对外发布。
