# Disposable Linux installer matrix

**Only on empty disposable guests.** Each case writes to the guest's system directories, creates accounts, installs packages and starts services. Use a clean snapshot per case. Never use a workstation, an existing installation or a production Bot. The harness requires `MATRIX_ISOLATED=1` and either a container or systemd as PID 1. It uses a loopback Deployment Center and Telegram simulator with synthetic credentials. Engine installations need upstream HTTPS or a trusted package cache. No paid inference probes are requested.

**仅限空白、可销毁的 Linux 来宾系统。** 每个场景都会写入来宾系统目录、创建账户、安装依赖和启动服务。每次从干净快照开始，禁止在日常宿主机、已有安装或生产 Bot 上运行。测试使用本机回环部署中心、模拟 Telegram 及合成凭据，需要上游 HTTPS 或可信缓存，默认不会发出付费推理请求。

| Case | Evidence / 验证目标 |
| --- | --- |
| A | Fresh signed install, direct upstream, one-use claim, CLI login, no webhook deletion, authenticated socket request and replay rejection, uninstall and resume / 签名首装、单次领取、CLI 登录、零自动接管、鉴权触发、拒绝重放、卸载与恢复 |
| B | Legacy overwrite, proxy retirement, personal file digests and strict access rules / 遗留覆盖、移除旧代理、个人文件摘要、只读和拒绝规则 |
| C | Reject modified Gateway and component signatures or archive digest, including via the socket / 篡改签名和摘要拦截，包括套接字触发 |
| D | Fail both self-tests and reject a ready patch after switching / 双自检故障和补丁实际切换后故障回退 |
| E | 2.4.1 fixture, offline abort, rollback, schema 6 and workspace history / 旧库样本、断网、回退、工作区历史 |
| F | Historical 3.2.0 installer and Gateway, permission migration, separate old and managed backup keys, restore with legacy history, rollback / 真实历史版本升级、密钥隔离、新备份恢复、保留越界历史和回退 |
| G | Source-only Codex installation, official API, webhook consent, mode revocation, local credential rotation, signed upgrade, rollback and reactivation / 源码单机、官方 API、接管确认、撤权、本机轮换、签名升级、回退、卸载与重新启用 |
| H | Interactive source installation, hidden Bot token, private challenge and durable polling cursor across restart / 终端首装、隐藏令牌、私聊绑定与重启后的消息消费位置 |

## Offline state rehearsal / 离线数据演练

```sh
python -I -B tests/installer_matrix/check_v320_state.py
```

Use a full checkout and the project's test Python environment. This command runs the actual historical configuration and storage code in a separate interpreter with synthetic credentials. It checks candidate migration of both engines, group authorization, the DM and Topic, locale, timezone, permissions and history. It restores a managed encrypted backup and checks SHA-256 for the original nine files, the old encrypted archive and its key in a temporary directory. It does not install the service or run systemd. Use F for service-level evidence.

使用完整历史检出和项目测试环境。本命令在独立解释器内运行真实历史版本的配置及存储代码，凭据均为合成数据。它验证双引擎、群组授权、私聊和 Topic、语言时区、权限和任务历史，在临时目录创建并恢复新加密备份，回退后核对原九份文件以及旧加密备份和旧密钥的 SHA-256。此项不安装服务、不运行 systemd。系统级证据请另跑 F。

## Real systemd / 真实系统服务

Prepare from a full-history checkout with `VERSION` set to the actual candidate. Use a Python environment containing `cryptography`, `httpx`, `tomlkit` and `tomli` for Python 3.10. Choose a new output directory. Scenario F checks the pinned 3.2.0 Git tree and exports the corresponding installer, source and historical release tool. Matrix signing uses a fresh temporary key. The output contains only public keys, signed releases, synthetic fixtures and the optional component cache. The patch version is a synthetic test build. Never publish these artifacts.

从含完整历史的检出准备材料，`VERSION` 应为实际候选版。使用安装了上述依赖的 Python 环境，输出目录应为全新目录。F 校验固定的 3.2.0 Git 树并导出该版本源码、安装器和打包器。使用一次性临时密钥签名，输出中只含公钥、签名产物、测试夹具和可选缓存。补丁版本只用于故障测试，禁止发布这些材料。

```sh
python tests/installer_matrix/prepare_matrix.py --output ./matrix-data
```

Copy `matrix-data/` to `/matrix-data/`, `tests/installer_matrix/` to `/matrix-bin/`, and the same checkout's `installer/`, `gateway/` and `VERSION` to `/matrix-src/`. Use the target architecture when preparing cached assets. Verify the guest has `ca-certificates curl git openssl python3 python3-venv passwd util-linux` and systemd. Run as guest root. Replace A with B through G on separate clean snapshots for Ubuntu 22.04, Ubuntu 24.04 and Debian 12.

将产物、脚本及同一份源码按上述路径复制到来宾系统。缓存架构应匹配目标机器，预装上述依赖。以虚拟机内 root 身份执行下列命令。在 Ubuntu 22.04、Ubuntu 24.04 及 Debian 12 的独立干净快照上逐一把 A 换成 B 到 G。

```sh
MATRIX_ISOLATED=1 MATRIX_REAL_SYSTEMD=1 bash /matrix-bin/run_scenario.sh A
```

Copy the entire matrix script directory, including `systemd_checks.py` and `check_local_binding.py`. Every real case checks journal redaction before reporting success. A and C use a fixed synthetic private message, its single-use confirmation and a replay. D2b injects one rejected probe in a disposable updater process after the patch has actually passed its health check, then requires the original release and file hashes. Only G uses a synthetic key in a private terminal to verify credential rotation.

请同步全部脚本，包含 `systemd_checks.py` 和 `check_local_binding.py`。真实系统的每个场景报告成功前都检查 journal 脱敏。A、C 发送固定的模拟私聊命令、一次性确认和重放。D2b 在隔离的更新进程中，等补丁实际启动并通过健康检查后注入一次拒绝，再核对旧版就绪及文件哈希。G 通过私密终端验证合成密钥轮换。

The harness polls the expected release and readiness for up to 90 seconds after a restart. A 3.2.0 rollback must pass both engine checks. Only the 2.4.1 fixture has no engine map. On failure, collect the last readiness result and the systemd state printed before cleanup stops the guest service.

重启后最多等待 90 秒，轮询预期版本及健康状态。回退至 3.2.0 必须通过双引擎检查，仅 2.4.1 样本没有引擎字段。失败时请保留最后的就绪检查结果及清理前输出的 systemd 状态。

Record OS, architecture, systemd version, candidate digest from `fixtures/metadata.json`, case, process exit status and the final `Scenario … PASSED` evidence. Retain a sanitized log before restoring each snapshot. A nonzero result is a failure. Do not share raw claim files, guest environment files, database files or recovery snapshots.

记录系统、架构、systemd 版本、`fixtures/metadata.json` 中的候选摘要、场景、退出码和末尾成功标志。恢复快照前保存脱敏日志。非零退出视为失败。不要分享原始领取文件、运行环境、数据库或快照。

## Docker smoke matrix / Docker 冒烟矩阵

```sh
bash tests/installer_matrix/run_matrix.sh --os ubuntu:22.04,ubuntu:24.04,debian:12 --scenarios A,B,C,D,E,F,G,H
```

This path substitutes `fake-systemctl` while launching processes with real user and group IDs. It cannot prove systemd mount namespaces, cgroup settings or boot-time activation. Record Docker results separately from real systemd results.

Docker 使用 `fake-systemctl` 和实际运行账户，不能证明 systemd 挂载隔离、控制组或开机启动行为。请与真实 systemd 结果分开记录。
