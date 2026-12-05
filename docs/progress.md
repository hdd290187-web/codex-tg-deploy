# Codex TG Deployment Center v3.0 执行进度记录

> **最后更新**：2026-12-04 22:50 CST  
> **总计划**：[docs/plan.md](plan.md)  
> **当前状态**：**全部 8 个阶段与 4 项项目完成标准 100% 达成并通过独立验收（最终线上版本 `v3.0.4`）**

---

## 阶段总览

| 阶段 | 名称 | 状态 | 独立验收 | 关键里程碑与提交 |
| --- | --- | --- | --- | --- |
| 阶段 1 | 仓库初始化、彻底减法清理与核心契约确立 | **已完成** | **PASS** | `9ddf1b7`（15 废弃文件清零、单一权威模板、`AgentEngine` Protocol） |
| 阶段 2 | Gateway 底层底座重构（统一数据层、双引擎、高可靠组件） | **已完成** | **PASS** | `52f4b01`（WAL 显式迁移、Codex/Claude 双引擎、MCP >48MB 分片） |
| 阶段 3 | Gateway 总指挥交互层重构（看板、Steer、Topics、精简命令） | **已完成** | **PASS** | `7b143bd`（拆解 2,189 行 `app.py`、15 精简命令、Topics 真并行） |
| 阶段 4 | Deployment Center 重构、底层修复、前端与组件自动追新 | **已完成** | **PASS** | `569ea55`（Nginx 静态直出、多标签 CSRF、模板原子缓存、组件追新） |
| 阶段 5 | 海外直连安装器、升级器现代化与远程 Docker 验收矩阵 | **已完成** | **PASS** | `6b8ad58`（Ubuntu 22.04/24.04 & Debian 12 × 4 场景 12/12 PASS） |
| 阶段 6 | 全量自动化质量门禁、文档收尾与 GitHub Actions CI 全绿 | **已完成** | **PASS** | `45a72e5`（`pip-audit` 0 CVE、Playwright 冒烟、CI 7/7 绿灯） |
| 阶段 7 | `23.95.30.178` 生产备份、v3.0.0 切流上线与组件自动追新实机验收 | **已完成** | **PASS** | `b085a86` / `v3.0.0`（冷备 1004M、`releases/` 1004M → 304K、3 场景全过） |
| 阶段 8 | 真实海外 VPS 端到端闭环实测与最终交付 | **已完成** | **PASS** | `ea91cf75` / `v3.0.4`（9/9 真机场景 + 4 项热修闭环、299 tests、86.04% 覆盖率、CI 7/7 绿灯） |

---

## 阶段 8 真实海外 VPS 端到端闭环实测记录（PASS）

### 真机测试中暴露并按完整规范流程根治的 4 项生产缺陷
1. **`v3.0.1` (`1a2b17a`)**：解除第三方自定义中转站 `supports_websockets = true` 强锁，恢复 Codex 原生 HTTP SSE 默认（消除 `reconnecting 5/5` 11 秒重连风暴），同时支持 WS 中转站显式配置开启；
2. **`v3.0.2` (`fcfbce3`)**：修复 `ConfigSync` 误用 `release-public.pem` 的双公钥错配 Bug，全链路对齐独立配置模板公钥 `/etc/codex-tg-config.pub` 并补双不同密钥对回归测试；
3. **`v3.0.3` (`23d037e`)**：修复 Codex `0.174.0` `/compact` 新通知序列超时与冷会话自动 `resume` 问题（冷启动 `/compact` 实测 `13.17s` 完成）；
4. **`v3.0.4` (`ea91cf75`)**：根治独立验收全库审计检出的 `[SEC-P8-01]`，以四层纵深防御（引擎写前白名单、`GoalStore` 递归脱敏防回溯、幂等 SQLite 迁移 `v4` 自动清洗旧行、全 17 表与原始磁盘字节扫描 `0 findings`）杜绝 `goals.metadata_json` 持久化明文凭据。

### 9 项真机端到端场景独立复核结论（全部 PASS）
1. **场景 1（Web 一键部署上线）**：12/12 步骤 120s 一次成功，`/root/.codex/sessions` 历史 35+ 文件无损保留，`codex 0.174.0` + `claude 2.1.332` 就绪；
2. **场景 2a（私聊 `/cd` 目录隔离）**：`proj-a` 记暗号「红苹果77」→ `proj-b` 隔离不串上下文 → 切回 `proj-a` 准确回忆，`dm_cwd_sessions` 存两条独立 `session_id`；
3. **场景 2b（群组 Topics 真并行 + 严苛鉴权）**：未授权群与非管理员均拒答；Topic 101/102 真并行重叠 `16.24s` 各持独立 `session_id`，运行期间 `/status` `0.032s` 非阻塞返回；
4. **场景 3（全权项目级配置/Skills）**：Codex 无审批卡顿加载项目级 `AGENTS.md`（`ALPHA-9012`）与 `SKILL.md`（`SK-7741`）；Claude `2.1.332` `settings.json` 与命令参数全权基线通过 `config_audit`；
5. **场景 4（`/goal` 动态总指挥卡片 + 多子代理 + Reply 纠偏）**：单条 Telegram 卡片（`msg_id=48`）原地刷新 **24 次**零刷屏，调度 2 子代理，Reply 卡片实时命中 `steer`（`injected`），`goal_summary.md` 含双目录汇总与 `STEER_VERIFIED_2026`；
6. **场景 5（`/compact` 与双引擎 Token 占用）**：`v3.0.3+` 冷会话 `/compact` `13.17s` 完成（DM `msg_id=75`），`/status` 实时展示非零 Token 占用（`10,841/828,400`），Claude 诚实回报 `auto_managed`；
7. **场景 6（小文件 + >48 MB 分片 MCP 交付）**：`sample_report.txt` 直达，54.5 MB `big_52mb.bin` 自动分片送达真 Telegram（`msg_id=59–62`），实跑 `.merge.py` 还原后 SHA-256 100% 字节一致；
8. **场景 7（`/syncconfig` `tomlkit` AST 三方合并）**：拉取公网签名模板触发冲突交互，保留 `# PHASE8_TOML_COMMENT_KEEP` 注释与 `[agents].max_depth=3`，自动合并 `request_max_retries=4`，按交互选择解决冲突并通过 `audit_codex`；
9. **场景 8（`/backup` 加密备/恢）& 场景 9（`/update` 升级与故障回滚）**：AES-256-GCM `CTGCFG1\0` 加密备份与二次确认热重载恢复通过；连续完成 `3.0.0 → 3.0.1 → 3.0.2 → 3.0.3 → 3.0.4` 在线升级及 `CODEX_TG_FORCE_SELFTEST_FAIL=1` 故障注入原子回滚实测。

---

## 最终生产与质量基线
- **最终线上版本**：`v3.0.4`（`main` `ea91cf75` + `v3.0` 同步，CI Run `47353990225` 7/7 绿灯）
- **自动化门禁**：`pytest` **299 passed**、分支覆盖率 **86.04%**（≥ 80%）、`ruff` / `mypy`（Py3.12 & Py3.10 全仓）/ `compileall` / `bash -n` / `shellcheck` / `pip-audit`（0 CVE）/ `secret_scan`（0 findings）/ Playwright Chromium 冒烟 / 3 OS × 4 场景 12 项 Docker 矩阵全部通过
- **Deployment Center 线上态（`23.95.30.178`）**：`https://gpt.cevyo.com/codex-deploy/` 正常运行，`/opt/codex-deploy/releases/` 精简至 **1.25 MB**（`codex-tg-3.0.4.tar.gz` **237.65 KB**），Nginx `/releases/` 静态直出，自动追新定时与路径触发服务均为 `active`（当前锁定 `openai-codex 0.174.0 / Claude Code 2.1.332`）
- **冷备留存路径**：
  - 原 v2.4.1 Deployment Center 全量冷备：`/root/backups/codex-deploy-v2.4.1-20261204-060351`
  - 阶段 8 测试前宿主 Codex 配置备份：`/root/backups/phase8-pretest-codex-20261204`
- **测试机收尾状态**：已完成：临时测试 Gateway 已彻底卸载，端口 17654 已释放，宿主 `/root/.codex/{config.toml,auth.json}` 已无损还原，`codex-deploy` 线上 v3.0.4 运行正常


---

## `v3.1.0` 迭代进度（默认模型/配置模板逻辑重构 + Linear/Vercel 极简亮色 UI 升级）

| 阶段 | 名称 | 状态 | 独立验收 | 备注 |
| --- | --- | --- | --- | --- |
| 阶段 9 (`v3.1.0-P1`) | 单源默认模型、配置模板精简、校验修复与后端 API 增强 | **已完成** | **PASS** | commit `5c8997c`（341 passed、86.18% 覆盖率、`gpt-6.2-sol`、迁移 `004`） |
| 阶段 10 (`v3.1.0-P2`) | Deployment Center 极简亮色 UI 全面重设计与交互升级 | **已完成** | **PASS** | commit `8880ad5`（5 张桌面/移动截图实看通过、Playwright 14.25s + 341 tests 86.18% 全绿） |
| 阶段 11 (`v3.1.0-P3`) | 发版 `v3.1.0`、CI 7/7 全绿、`23.95.30.178` 切流上线与实机复验 | **已完成** | **PASS** | `c740481` / Tag `v3.1.0`（CI Run `47389314298` 7/7 绿灯、`releases/` 560 KB、线上公网验签与实时浏览器 UI 复核全过） |


---

## `v3.1.1` 迭代进度（老版本 `v2.4.1` 免重填凭据一键就地迁移 — 方案 A）

| 阶段 | 名称 | 状态 | 独立验收 | 备注 |
| --- | --- | --- | --- | --- |
| 阶段 12 (`v3.1.1`) | `migrate-v3.sh` + `v5` 工作区回填 + `telegram-proxy.conf` 修复 + Docker 验收与上线 | **已完成** | **PASS** | `aa07147` / Tag `v3.1.1`（356 passed 86.26%、CI Run `47428474640` 7/7 绿灯含 3 OS × 5 场景、公网 `migrate-v3.sh` 验签复核全过） |


---

## `v3.1.2` 迭代进度（ProgressBoard 实时心跳、思考/流式反馈与 Per-Chat 429 闸门）

| 阶段 | 名称 | 状态 | 独立验收 | 备注 |
| --- | --- | --- | --- | --- |
| 阶段 13 (`v3.1.2`) | ProgressBoard 心跳 Ticker + 思考/流式展示 + 终态去重 + Per-Chat 429 闸门上线 | **已完成** | **PASS** | `de82d44` / Tag `v3.1.2`（367 passed 86.60%、CI Run `47476941084` 7/7 绿灯、`releases/` 592 KB、公网验签复核全过） |


---

## `v3.1.3` 迭代进度（`/syncconfig` 别名与废弃键三方合并死锁修复）

| 阶段 | 名称 | 状态 | 独立验收 | 备注 |
| --- | --- | --- | --- | --- |
| 阶段 14 (`v3.1.3`) | `config_defaults` 单源规范化 + `config_sync` AST 清理与配对不变量修复上线 | 发版与验收中 | 二轮审查 PASS | 377 passed、86.72% 覆盖率、B1–B3 清零，执行 `v3.1.3` 发版与 CI/线上验收 |
