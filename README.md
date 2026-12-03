# Codex TG Deployment Center (v3.0)

面向纯海外自有 Linux VPS 的轻量一次性部署与签名发布中心 + 双引擎（Codex & Claude Code）Telegram 总指挥网关。

> **架构原则**：控制面（Deployment Center）与运行面（独立 VPS Gateway）彻底解耦。部署中心仅负责 Web 配置、签发一次性安装命令、托管轻量 Ed25519 签名 Gateway 源码包与签名配置模板，并自动巡检、沙箱自检与签名发布上游最新稳定版 Codex SDK（基线 `openai-codex==0.173.0`）与 Claude Code CLI（基线 `2.1.332`）。目标 VPS 安装完成后完全独立运行，不与部署中心维持长连接。

## 目录结构

- `deployment-center/`：FastAPI 部署中心、模板、静态资源与 systemd / Nginx 集成配置。
- `gateway/`：Telegram Gateway（Codex & Claude Code 双引擎）、systemd 模板、独立 updater 与自检脚本。
- `installer/`：海外 VPS 直连官方源的一键安装脚本模板。
- `release-tools/`：Ed25519 密钥初始化、轻量打包签名、发布与清理工具。
- `scripts/`：静态安全扫描等工程脚本。
- `tests/`：单元、集成、协议、浏览器与容器安装器测试套件。

## 核心能力

- **双引擎原生全权运行**：Codex（启用 WebSocket 与原生能力）与 Claude Code（加载用户/项目级设置、Skills、Plugins 与 Hooks，支持 `low / medium / high / xhigh / max` 五档 effort），直接使用双引擎原生联网搜索能力。
- **单一权威配置模板与安全同步**：部署中心维护 Ed25519 签名的双引擎配置模板，Gateway 通过 `/syncconfig` 以 `tomlkit` AST 三方合并与冲突处理安全同步，绝不向公共模板写入凭据。
- **高可靠文件交付与备份**：支持 AES-GCM 耐用入站缓冲、多文件相册/突发与手动 `/batch` 合并、Stdio MCP 安全文件交付（路径/符号链接/硬链接/凭据/密钥/敏感 ZIP 拦截、>48 MB 自动分片 + `.merge.json`/`.merge.py` 回执确认）与 AES-GCM 加密配置备份恢复。
- **严格安全边界**：Argon2id 密码校验、一次性 `/start <challenge>` Telegram 绑定、AES-256-GCM 一次性安装凭据即领即毁、Ed25519 双密钥隔离签名验证。

## 开发与质量门禁

```bash
python -m compileall -q gateway deployment-center release-tools
ruff check gateway deployment-center release-tools tests
mypy
pytest -q
python scripts/secret_scan.py
```
