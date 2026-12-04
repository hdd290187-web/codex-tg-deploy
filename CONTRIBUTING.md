# Contributing & Release Guide (v3.0)

本文档说明 Codex TG Deployment Center & Gateway v3.0 的本地开发环境、Python 3.10/3.12 兼容规范、全量质量门禁以及正式发布流程。

---

## 1. 环境初始化

支持 **Python 3.10**（Ubuntu 22.04 基线）与 **Python 3.12**（开发与 CI 基线）：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install \
  -r requirements-center.lock \
  -r gateway/requirements.lock \
  -r requirements-dev.lock
```

Windows PowerShell 下将 `.venv/bin/python` 替换为 `.venv\Scripts\python`。

---

## 2. 编码与 Python 3.10 / 3.12 兼容规范

1. **Python 3.10 严格兼容**：
   - 所有模块顶部统一使用 `from __future__ import annotations`。
   - **禁止**使用 Python 3.11+ 专属标准库/属性而无回退：
     - 禁止 `from datetime import UTC` / `datetime.UTC`，请使用 `from datetime import datetime, timezone` 与 `timezone.utc`。
     - 禁止 `from enum import StrEnum`，请使用 `str, Enum` 或 `Literal`。
     - 读取 TOML 时必须按 `if sys.version_info >= (3, 11): import tomllib else: import tomli as tomllib` 做兼容回退（`gateway/requirements.lock` 已锁定 `tomli` 与 `exceptiongroup` 等 3.10 条件依赖）。
2. **类型检查（`mypy --strict`）**：
   - `pyproject.toml` 已对 `codex_tg.config_defaults`、`codex_tg.config_audit`、`codex_tg.engine.*`、`codex_tg.storage.*`、`codex_deploy.security`、`codex_deploy.config`、`codex_deploy.services.*` 开启 `strict = true` 与 `warn_unreachable = true`。
   - 新增或拆分上述路径下的模块时，必须保持完整精确的类型标注。
3. **单一权威配置与权限隔离原则**：
   - Codex / Claude 默认模板与结构校验只能维护在 `gateway/codex_tg/config_defaults.py`，禁止在 `installer/install.sh` 或部署中心复制硬编码配置。
   - Deployment Center Web 进程（`codex-deploy.service`）禁止读取 `release-private.pem` 或直接写入 `releases/`；一切 `releases/` 签名发布与回退均通过触发文件交由独立特权单元 `codex-deploy-component-sync.service` 完成。
   - 规范 systemd 单元文件唯一存放于 `deployment-center/systemd/` 与 `gateway/systemd/`，不要在根目录维护重复副本。
4. **严格防泄露**：
   - 禁止向 Git 仓库提交 `.env`、API Key、Bot Token、SQLite 数据库、会话日志、上传文件、私钥文件（`*.pem`/`*.key`）或构建出的 Release 压缩包。
   - 所有错误提示、告警摘要与日志输出在返回用户或持久化前必须经过脱敏（`redact` / `Sanitizer`）。

---

## 3. 全量本地质量门禁

在提交 PR 或构建 Release 前，必须确保以下命令全部通过（0 错误）：

```bash
# 1. Lint & Import 排序（ruff target-version = py310）
.venv/bin/ruff check .

# 2. 类型检查（Python 3.12 + Python 3.10 双版本核验；裸命令 .venv/bin/mypy 亦默认覆盖三部分）
.venv/bin/mypy gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/mypy --python-version 3.10 gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/

# 3. 全量字节码编译
.venv/bin/python -m compileall -q gateway/ deployment-center/ release-tools/ scripts/

# 4. Shell 脚本语法与静态检查（全部 4 个脚本）
bash -n installer/install.sh tests/installer_matrix/run_matrix.sh tests/installer_matrix/run_scenario.sh tests/installer_matrix/fake-systemctl
shellcheck installer/install.sh tests/installer_matrix/run_matrix.sh tests/installer_matrix/run_scenario.sh tests/installer_matrix/fake-systemctl

# 5. 依赖漏洞审计（独立隔离 venv 安装 pip-audit，与 CI 保持一致）与仓库密钥扫描
python3 -m venv /tmp/codex-tg-audit-venv
/tmp/codex-tg-audit-venv/bin/python -m pip install --upgrade pip pip-audit
/tmp/codex-tg-audit-venv/bin/pip-audit -r gateway/requirements.lock --no-deps
/tmp/codex-tg-audit-venv/bin/pip-audit -r requirements-center.lock --no-deps
SITE_PKGS="$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
/tmp/codex-tg-audit-venv/bin/pip-audit --path "$SITE_PKGS"
.venv/bin/python scripts/secret_scan.py

# 6. 全量单元测试与分支覆盖率门槛（>= 80%）
.venv/bin/python -m pytest --ignore=tests/e2e_web --cov --cov-report=term-missing --cov-fail-under=80
```

如涉及 Deployment Center UI、API 或安装器变更，还需执行：

```bash
# Playwright 浏览器端到端冒烟
.venv/bin/python -m pytest tests/e2e_web/test_playwright_smoke.py -v

# Docker 3 发行版（Ubuntu 22.04 / 24.04 / Debian 12）× 4 场景安装器验证矩阵
bash tests/installer_matrix/run_matrix.sh --os ubuntu:22.04
```

---

## 4. 正式发布流程

1. 确认工作区干净、所有本地质量门禁及 CI（`.github/workflows/quality.yml`）全部通过。
2. 更新 `VERSION` 与 `CHANGELOG.md`。
3. 使用 `release-tools/release.py` 构建并自验 Ed25519 签名轻量源码包（内置质量检查与 ≤ 500 KB 体积护栏）：

   ```bash
   # 显式指定版本号或使用 --bump patch|minor|major
   ./.venv/bin/python release-tools/release.py release --version X.Y.Z
   ```

4. 如需同步刷新上游 Codex / Claude 组件清单，运行并验证签名：

   ```bash
   ./.venv/bin/python release-tools/component_sync_cli.py check
   ./.venv/bin/python release-tools/component_sync_cli.py --json verify
   ```

5. 使用保守清理工具演练并按需清理历史过期包（保护 `latest.json(.sig)`、`components.json(.sig)` 及活跃历史快照）：

   ```bash
   ./.venv/bin/python release-tools/prune_releases.py --keep 5 --keep-components 10
   ```

6. 确认签名清单无误后，创建带附注的标签 `git tag -a vX.Y.Z -m "Release vX.Y.Z"`，在不使用 `--force` 的情况下推送分支与标签。
