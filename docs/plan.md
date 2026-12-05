# Codex TG Deployment Center v3.0 重构与升级总计划

> **文档状态**：已由用户确认，执行中（`/goal`）  
> **基线版本**：`v2.4.1`（`hdd290187-web/codex-tg-deploy` / `23.95.30.178:/opt/codex-deploy`）  
> **目标版本**：`v3.0.0`（开发分支 `v3.0`，全绿备份后合并 `main` 并打 Tag 上线）

---

## 一、项目目标

将现有的 **Codex TG Deployment Center（v2.4.1）** 全面重构瘦身并升级为面向纯海外自有 Linux VPS 的 **「轻量一次性部署与签名发布中心 + 双引擎（Codex & Claude Code）Telegram 总指挥网关」（v3.0）**。

保持 **控制面（Deployment Center）与运行面（独立 VPS Gateway）彻底解耦** 的安全架构：
- Deployment Center 仅负责 Web 配置、签发一次性安装命令、托管轻量 Ed25519 签名 Gateway 源码包（~100 KB）与签名配置模板，并持续自动巡检、沙箱自检与签名发布上游最新稳定版 Codex SDK 与 Claude Code CLI；
- 目标海外 VPS 安装完成后完全独立运行，不与部署中心维持长连接或反向受控，仅在用户于 Telegram 主动执行 `/update` 或 `/syncconfig` 时拉取公开签名资产。

---

## 二、核心功能范围

### 第一版（v3.0）必须交付
1. **彻底瘦身与架构清理**：
   - 彻底移除中国大陆代理适配（Mihomo 核、代理 systemd 单元、`codex-tg-proxy-setup/refresh`、`deployment-center/codex_deploy/proxy.py`、`/api/proxy/subscription/test`、前端网络模式表单、`PySocks` 引导及安装器/升级器代理分支）；
   - 移除 1 GB 级 8 路离线 Python Wheelhouse、175 MB Codex CLI wheel 镜像与 293 MB Claude 二进制镜像；改为目标海外 VPS 按签名 `components.json` 锁定版本与官方 SHA-256 直连 PyPI 与 Anthropic 官方渠道在线安装；
   - 移除独立 Tavily MCP（`search.py` 及相关配置/表单/菜单），依赖双引擎原生联网能力；
   - 移除 `ResponsesAdapter` 本地 HTTP/1.1 拦截代理，恢复 Codex `supports_websockets`，用户前置指令改为通过原生 `AGENTS.md` / 官方 `developer_instructions` 安全管理；
   - 清理 `aiosqlite`、`PySocks` 等死依赖；不背 `v2.4.1` 原地 `/update` 迁移代码，通过重跑一键安装命令覆盖升级（严格保留既有 Codex/Claude 会话目录与用户业务目录，写入前备份并支持失败自动回滚）。
2. **最新官方完整权限与单一权威配置模板体系**：
   - 建立单一权威配置模板定义源（消除代码、DB 与安装脚本多头维护脱节），统一管理并校验双引擎默认配置；
   - **Codex `config.toml`（基线 `openai-codex 0.173.0`）**：`approval_policy = "never"`、`sandbox_mode = "danger-full-access"`、`web_search = "live"`、`model_auto_compact_token_limit`、重试/超时参数，开启最新稳定能力（`goals`、`memories`、`[agents]`/`multi_agent_v2`、`plugins`、`skill_search`），保持 WebSocket 启用；
   - **Claude Code `settings.json` 与运行参数（基线 `stable 2.1.332`）**：`permissions.defaultMode = "bypassPermissions"`、`autoCompactEnabled: true`、`autoMemoryEnabled: true`、`fileCheckpointingEnabled: true`、`showThinkingSummaries: true`、`language: "chinese"`，完整支持 `low / medium / high / xhigh / max` 五档 effort（修复 `config_audit.py` 拦截 `max`），启动参数启用 `--autocompact`、`--forward-subagent-text`，**移除硬编码 `--setting-sources ""`** 以完整加载用户/项目级 `CLAUDE.md`、`AGENTS.md`、Skills、Plugins 与 Hooks；
   - 保留并加固配置模板中心（在线校验、版本历史、Diff 预览、回滚、原子签名缓存）及 Gateway `/syncconfig`（`tomlkit` AST 三方合并、冲突交互解决、脱敏导出）。
3. **总指挥模式：`/goal` 长任务、原地动态进度看板与中途纠偏（Steer）**：
   - `/goal`：Codex 侧通过底层 `AsyncCodexClient` 对接 `ThreadGoal` 协议（`thread/goal/set|clear`、`pause_goal`、`start_goal_operation` 及 `ThreadGoalUpdated/ClearedNotification`），并结合 SQLite 持久化当前 Goal 状态；Claude 侧在 `stream-json` 下实现带目标状态、`--autocompact` 与最大轮次/预算护栏的持续推进机制，支持随时 `/stop` 优雅中断；
   - 单条原地刷新动态卡片（带节流与 Telegram 429 退避）：实时解析步骤清单（Codex `TurnPlanUpdatedNotification` / Claude `TodoWrite` & Task，以 `✅ / 🔄 / ⏳` 呈现）、多子代理实时看板（Codex `CollabAgentToolCallThreadItem` / `SubAgentActivityThreadItem`；Claude `--forward-subagent-text` 按 `parent_tool_use_id` 聚合）、具体工具/命令/文件摘要、双引擎上下文 Token 占用（补齐 Claude `stream-json` `usage` 含 cache tokens 解析），附 `查看详情` / `停止` 按钮，仅在关键阶段/异常/完成时发新消息；
   - 运行中途 `steer`：普通消息默认排队等待下一轮；`/steer <内容>` 或直接回复（Reply）正在运行的进度卡片立即注入（Codex 调用 `AsyncTurnHandle.steer()`；Claude 按协议安全注入，不可动态注入时明确反馈并提供排队或中断重跑按钮）。
4. **双模式工作区隔离与并发（私聊 + 私密群组 Topics）**：
   - 私聊模式（默认）：按工作目录（`/cd`）自动维护独立会话映射，切目录不串上下文；长任务运行期间 `/status`、`/files`、`/tasks`、`/cd` 等管理操作不阻塞；
   - 私密群组 Topics 模式（可选进阶）：管理员将 Bot 拉入个人私密超级群并通过 `/bindgroup`（或 `/settings` 管理解绑）授权群 ID，严格校验仅响应绑定的 `allowed_user_id` + 授权群 ID；每个 Topic 拥有独立 `cwd`、引擎、模型/推理参数、会话历史与任务队列，多 Topic 并行执行互不阻塞。
5. **精简命令体系与高可靠底座保留**：
   - 命令从 35+ 收口至 ~15 个高频主命令（无历史兼容别名，内联菜单 ≤ 2 层）：
     - 任务与会话：`/goal`、`/steer`、`/stop`、`/compact`、`/new`、`/sessions`、`/cd`（合并 `/pwd`）、`/queue`（内含清空按钮，合并 `/clearqueue`）、`/batch`（配合 `/run`、`/cancel`）；
     - 文件与运维：`/files`、`/sendfile`、`/tasks`、`/status`、`/settings`、`/syncconfig`、`/diagnose`、`/backup`、`/update`（另保留极简 `/start` 与群内 `/bindgroup`）；
   - `/compact`：Codex 调用原生 `thread/compact/start` 并消费 `ContextCompactedNotification` 确认；Claude 诚实回报自动压缩配置与当前 Token 占用（严禁发送“请总结对话”伪造压缩）；
   - 完整保留 AES-GCM 耐用加密入站 Inbox、多文件相册/突发/手动 Batch 合并、双引擎通用 Stdio MCP 文件交付（`telegram_send_file` / `telegram_file_status`、路径/符号链接/硬链接/凭据/密钥/敏感 ZIP 拦截、>48 MB 自动分片 + `.merge.json`/`.merge.py`、回执确认与幂等重发）、AES-GCM 加密备份与恢复。
6. **Deployment Center 自动追新、底层修复与前端重设计**：
   - **上游组件自动巡检、沙箱自检、签名发布与一键回退**：每日 systemd timer 巡检 + Web“立即检查”/“一键回退”按钮；严格私钥隔离（Web 进程 `ProtectSystem=strict` 不接触 `release-private.pem`，经 SQLite 任务 + `codex-deploy-component-sync.path` 唤醒专用签名服务）；隔离沙箱冒烟自检（不消耗 API Key）全绿即自动签名更新 `releases/components.json(.sig)` 并归档历史快照；失败保持线上基线不变并在 Web 高亮告警；
   - **底层修复**：Nginx `/codex-deploy/releases/` 改用 `alias` + `sendfile on` 静态直出绕开单 worker Uvicorn；修复多标签页 CSRF 覆盖冲突；配置模板保存/回滚时原子生成并缓存签名产物（消除每次 GET 读私钥与双请求错位）；`deploy.db` 保留历史 `deployments` 审计记录，自动升级 `config_templates` 并保留旧版本历史；
   - 延续高安全边界：Argon2id 登录、一次性 `/start <challenge>` 防抢占绑定、AES-256-GCM 一次性 Claim 即领即毁、Ed25519 双私钥隔离。
7. **模块化架构重构**：
   - 拆解 `gateway/codex_tg/app.py`（2,189 行）与隐式 Mixin 为清晰组合式分层，抽象统一 `AgentEngine` Protocol；
   - 收敛分散 SQLite Schema 为统一 WAL + 显式版本号迁移层 + 非阻塞异步访问 + 定期清理；
   - 拆分 `deployment-center/codex_deploy/app.py`；精简并模块化 `installer/install.sh` 与 `gateway/bin/codex-tg-updater`。

### 暂不包含
- 多 VPS 心跳/集中监控/反向控制；多用户 RBAC/非 root 沙箱；中国大陆代理与离线 Wheelhouse；Tavily MCP 与 `ResponsesAdapter`；除 Codex 与 Claude 外的第 3 方引擎实现；从 `v2.4.1` 经 Telegram `/update` 原地升级至 `v3.0`。

---

## 三、技术选型

| 维度 | 选型方案 | 说明 |
| --- | --- | --- |
| **控制面（Deployment Center）** | Python 3.12+ / FastAPI / Uvicorn / SQLite (WAL) / Jinja2 + 原生 JS/CSS / Nginx (`alias` + `sendfile`) / systemd | 零重型前端构建链；静态发布资产直出绕过 Uvicorn |
| **安全加密与鉴权** | `cryptography` (Ed25519 / AES-256-GCM)、`argon2-cffi`、独立签名服务私钥隔离 | Web 进程 `ProtectSystem=strict`，仅通过 `data/` 任务与 `systemd.path` 触发签名服务 |
| **运行面（Gateway）** | Python 3.10–3.13+ `asyncio` / `httpx` / SQLite (WAL + `asyncio.to_thread`) / `tomlkit` / Stdio JSON-RPC MCP / systemd | 移除 `aiosqlite`/`PySocks`；统一 `AgentEngine` Protocol 驱动双引擎 |
| **上游组件初始锁定基线** | `openai-codex 0.173.0`（含 `openai-codex-cli-bin 0.173.0`） + Claude Code `stable 2.1.332` | 上线后由自动巡检与沙箱自检体系接管持续追新 |
| **代码质量与静态检查** | `ruff` + `mypy`（核心协议/引擎/数据/安全层严格模式）+ `compileall` + `bash -n` | 纯 Python 工具链，与 CI 无缝集成 |
| **测试与安全门禁** | `pytest`（+ 覆盖率门禁）、Playwright Web 冒烟、远程 Docker 3 OS × 4 场景矩阵、`pip-audit`、`scripts/secret_scan.py`、GitHub Actions CI | 本地开发 + `23.95.30.178` 隔离临时目录跑 Docker 矩阵 |

---

## 四、整体架构

```mermaid
flowchart TB
    subgraph Center["控制面：Deployment Center (23.95.30.178)"]
        Nginx["Nginx (gpt.cevyo.com)\n/releases/ alias sendfile 直出\n其余反代 127.0.0.1:8787"]
        Web["codex-deploy.service\n(codex-deploy 用户, ProtectSystem=strict)\nFastAPI 路由 + 模板原子签名缓存 + 多标签稳定 CSRF"]
        DB[("data/deploy.db (WAL)\ndeployments / config_templates\ncomponent_releases / sync_jobs")]
        Sync["codex-deploy-component-sync.service\n(.timer 每日 + .path 即时触发)\n持有 release-private.pem"]
        Releases["releases/ 静态目录\nlatest.json(.sig) + codex-tg-3.x.tar.gz (~100KB)\ncomponents.json(.sig) + history/"]
        Nginx -->|静态直出| Releases
        Nginx -->|反代| Web
        Web <--> DB
        Web -.->|写任务 + touch trigger| Sync
        Sync <--> DB
        Sync -->|沙箱自检通过即原子签发| Releases
    end

    subgraph Upstream["上游官方源"]
        PyPI["PyPI (openai-codex + cli-bin)"]
        Anthropic["Anthropic Official GCS (Claude Code stable)"]
    end

    Sync -->|巡检版本 & 官方 SHA-256| PyPI
    Sync -->|巡检版本 & 官方 SHA-256| Anthropic

    subgraph VPS["运行面：目标海外 Linux VPS（安装后完全独立运行）"]
        Installer["install.sh / codex-tg-updater\n验签 Ed25519 + 校验官方 SHA-256 + 原子回滚"]
        subgraph GW["Gateway (gateway/codex_tg/)"]
            Routers["CommandRouter / CallbackRouter / HealthServer"]
            Core["WorkspaceManager (DM per-cwd + Group Topics)\nTaskScheduler (并行队列 + Steer 路由)\nProgressBoard (原地卡片 + 429 节流)"]
            EngineReg["EngineRegistry + AgentEngine Protocol"]
            CodexEng["CodexEngine (0.173.0\nGoal / Steer / Plan / SubAgent / Compact)"]
            ClaudeEng["ClaudeEngine (2.1.332 stream-json\n--autocompact / --forward-subagent-text / Usage)"]
            Storage[("Unified SQLite Storage\n显式迁移 + WAL + Inbox + Batch + Sessions + Goals")]
            MCP["Stdio File Delivery MCP\n安全拦截 + >48MB 分片"]
            Routers --> Core --> EngineReg
            EngineReg --> CodexEng
            EngineReg --> ClaudeEng
            Core <--> Storage
            CodexEng --> MCP
            ClaudeEng --> MCP
        end
        Installer -->|拉取轻量签名包 & 清单| Releases
        Installer -->|按清单 SHA-256 直连安装| PyPI
        Installer -->|按清单 SHA-256 直连安装| Anthropic
    end

    User["用户 Telegram (私聊 / 私密群 Topics)"] <--> GW
```

### 目录与模块规划
- `gateway/codex_tg/`
  - `config_defaults.py`（全仓单一权威默认模板源：Codex `config.toml` & Claude `settings.json`）
  - `config_audit.py`、`config_files.py`、`config_sync.py`、`pre_instructions.py`
  - `engine/`：`protocol.py`、`registry.py`、`codex.py`、`claude.py`
  - `storage/`：`db.py`（WAL + 显式迁移 + 定期清理 + 异步封装）、`sessions.py`、`tasks.py`、`inbox.py`、`batches.py`、`artifacts.py`、`goals.py`
  - `workspace/`：`manager.py`（DM per-`cwd` + Topics 工作区与 `/bindgroup` 权限校验）
  - `scheduler/`：`task_scheduler.py`（单工作区队列 + 多 Topic 并行 + Steer 路由）
  - `ui/`：`progress_board.py`（动态进度卡片 + 节流）、`formatters.py`（脱敏与消息排版）
  - `router/`：`commands.py`、`callbacks.py`
  - `health/`：`server.py`
  - `delivery.py`、`operations.py`、`backups.py`、`diagnostics.py`、`credentials.py`、`components.py`、`activity.py`、`telegram.py`、`app.py`（轻量装配入口）
- `deployment-center/codex_deploy/`
  - `config.py`、`security.py`、`db.py`、`telegram.py`
  - `routes/`：`auth.py`、`deploy.py`、`templates.py`、`components.py`、`releases.py`
  - `services/`：`template_service.py`（原子签名缓存）、`component_sync.py`（巡检/沙箱自检/签名/回退）、`deploy_service.py`
  - `app.py`（FastAPI 工厂组装）、`templates/`、`static/`
  - `systemd/`：`codex-deploy.service`、`codex-deploy-component-sync.service`、`codex-deploy-component-sync.timer`、`codex-deploy-component-sync.path`
  - `nginx-location.conf`
- `installer/install.sh`、`gateway/bin/codex-tg-updater`、`gateway/bin/codex-tg-selftest`
- `release-tools/`：`release.py`、`component_sync_cli.py`、`prune_releases.py`、`bootstrap_keys.py`、`bootstrap_center.py`

---

## 五、分阶段实施计划与验收标准

> **并行策略**：阶段 3（仅改 `gateway/` 与 `tests/gateway/`）与阶段 4（仅改 `deployment-center/`、`release-tools/` 与 `tests/center/`，只读依赖阶段 1 冻结的 `config_defaults.py`）文件边界完全互斥，待阶段 2 完成后（或阶段 1 冻结后即可启动阶段 4）可并行推进。  
> **模型配置**：所有阶段管理、执行者、审查者与独立验收代理均使用 `Model="inherit"`（与总指挥一致，极高思考）。

---

### 阶段 1：仓库初始化、彻底减法清理与核心契约确立
- **依赖**：无
- **核心任务**：
  1. 在 `c:\Users\lenovo\Desktop\CodexTG` 初始化 Git 仓库，关联 `https://github.com/hdd290187-web/codex-tg-deploy.git`，拉取 `origin/main` 并切出 `v3.0` 分支（无损保留 `docs/plan.md`）。
  2. 彻底删除代理/Mihomo、8 路离线 Wheelhouse/镜像构建与引用、Tavily MCP（`search.py`）、`ResponsesAdapter`（`responses_adapter.py`）、历史兼容命令别名与废弃依赖（`aiosqlite`、`PySocks` 等）及对应失效旧测试。
  3. 建立工程门禁配置：`pyproject.toml`（`ruff`、`mypy` 核心模块严格配置、`pytest` + coverage）、升级 `requirements.lock` / 依赖清单。
  4. 建立单一权威配置模板源 `gateway/codex_tg/config_defaults.py`（Codex `0.173.0` 全权 `config.toml` + Claude `2.1.332` 全权 `settings.json`），更新 `config_audit.py`（放通 `max` effort、对齐 `0.173.0` 字段 `model_auto_compact_token_limit` 等、启用 WebSocket）。
  5. 定义并冻结统一引擎契约 `gateway/codex_tg/engine/protocol.py`（`AgentEngine` Protocol、统一流式事件类型：`PlanStepEvent`、`SubAgentEvent`、`ToolActivityEvent`、`UsageEvent`、`GoalStateEvent`、`CompactEvent`、`TextDeltaEvent`、`TurnResult`、`SteerResult` 等）。
- **交付物**：
  - `v3.0` 分支干净代码基线（已完成全部减法清理）
  - `pyproject.toml`、更新的 `gateway/requirements.lock` 与 `deployment-center/requirements.txt`
  - `gateway/codex_tg/config_defaults.py`、`gateway/codex_tg/config_audit.py`
  - `gateway/codex_tg/engine/protocol.py`
  - 对应单元测试（`tests/test_config_defaults_and_audit.py`、`tests/test_engine_protocol.py`）
- **可客观验证的验收标准**：
  1. `git branch --show-current` 为 `v3.0`，`docs/plan.md` 完好存在；
  2. 全仓检索（排除 `docs/`）确认不存在 `mihomo`、`codex-tg-proxy`、`PySocks`、`tavily`、`search.py`、`responses_adapter`、`aiosqlite`、`--setting-sources ""` 引用；
  3. `pytest tests/test_config_defaults_and_audit.py tests/test_engine_protocol.py` 100% 通过（验证 Claude 5 档 effort 含 `max`、Codex `config.toml` 全字段合法且未禁用 WebSocket）；
  4. `ruff check`、`mypy`（针对阶段 1 产出模块）、`python scripts/secret_scan.py` 全部零报错退出。

---

### 阶段 2：Gateway 底层底座重构（统一数据迁移层、双引擎实现与高可靠组件适配）
- **依赖**：阶段 1
- **核心任务**：
  1. 重构 `gateway/codex_tg/storage/`：收敛 `store.py` / `inbox.py` / `batches.py` 的 SQLite Schema 为统一 WAL 存储层 + 显式版本号迁移表（`schema_migrations`）+ `asyncio.to_thread` 非阻塞封装 + 定期历史数据清理；新增私聊 per-`cwd` 会话表、私密群组授权表、Topic 工作区配置表、Goal 持久化表。
  2. 实现 `gateway/codex_tg/engine/codex.py`（对接 `openai-codex 0.173.0`）：
     - 启用 WebSocket，彻底去除 `ResponsesAdapter` 依赖，通过原生 `AGENTS.md` / `developer_instructions` 注入前置指令；
     - 对接 `AsyncCodexClient` `ThreadGoal` RPC（`thread/goal/set|clear`、`pause_goal`、`start_goal_operation`）与 `ThreadGoalUpdated/ClearedNotification` + SQLite 状态同步；
     - 实现 `AsyncTurnHandle.steer()`、`interrupt()`、`compact()`（消费 `ContextCompactedNotification` 而非盲轮询）；
     - 完整消费 `TurnPlanUpdatedNotification`、`PlanDeltaNotification`、`CollabAgentToolCallThreadItem`、`SubAgentActivityThreadItem`、真实工具/命令/文件事件与上下文 Token 占用，映射为统一 `AgentEngine` 事件。
  3. 实现 `gateway/codex_tg/engine/claude.py`（对接 Claude Code `2.1.332` `stream-json`）：
     - 启动参数支持 `--autocompact`、`--forward-subagent-text`、`--effort <low|medium|high|xhigh|max>`，**不传 `--setting-sources ""`**；
     - 完整解析 `stream-json` 的 `usage`（含 `input_tokens`、`output_tokens`、`cache_read_input_tokens`、`cache_creation_input_tokens`）、`TodoWrite`/Task 步骤事件、按 `parent_tool_use_id` 聚合 `Agent` 子代理活动与转发文本、真实命令/文件/工具事件；
     - 实现 `/goal` 持续推进循环（目标状态 + `--autocompact` + 最大轮次/预算护栏 + `/stop` 优雅中断）；
     - 实现 `steer`（验证并支持 `stream-json` 安全动态注入，不可注入时返回明确结构化降级结果供 UI 提供“排队/中断重跑”选项）；
     - `/compact` 返回明确的自动压缩已启用状态与实时 Token 占用（严禁发送伪造总结 Prompt）。
  4. 实现 `gateway/codex_tg/engine/registry.py`，并适配接入既有高可靠组件：`inbox`（AES-GCM 耐用防重放）、`batches`（多文件/相册/手动 batch）、`delivery.py` & `artifacts.py`（Stdio MCP 安全拦截与 >48 MB 自动分片 `.merge.json`/`.merge.py`）、`backups.py`（AES-GCM 加密备份与恢复）、`config_sync.py`（`tomlkit` AST 三方合并）、`pre_instructions.py`。
- **交付物**：
  - `gateway/codex_tg/storage/*`、`gateway/codex_tg/engine/{codex,claude,registry}.py`
  - 适配后的 `delivery.py`、`artifacts.py`、`operations.py`、`backups.py`、`config_sync.py`、`pre_instructions.py`、`credentials.py`
  - 完整单元测试与协议回放测试套件（`tests/gateway/test_storage_migrations.py`、`test_codex_engine.py`、`test_claude_engine.py`、`test_delivery_mcp.py`、`test_config_sync.py`、`test_inbox_batches_backups.py`）
- **可客观验证的验收标准**：
  1. `pytest tests/gateway/` 全部通过，覆盖：SQLite 显式升级迁移与重启恢复、Codex `0.173.0` 事件流解析（Goal/Steer/Plan/SubAgent/Compact/Usage）、Claude `2.1.332` `stream-json` 事件流解析（Usage/SubAgent `parent_tool_use_id`/TodoWrite/Goal 护栏/Steer 降级/诚实 Compact）、MCP 路径/符号链接/密钥/敏感 ZIP 拦截与 >48 MB 分片生成及合并验证、AES-GCM Inbox 防重放与备份恢复、`tomlkit` 三方合并（含注释保留与冲突标记）；
  2. `ruff check gateway/`、`mypy gateway/codex_tg/engine gateway/codex_tg/storage gateway/codex_tg/config_defaults.py gateway/codex_tg/config_audit.py`、`python -m compileall -q gateway/` 全部零报错。

---

### 阶段 3：Gateway 总指挥交互层重构（Modular App、动态看板、Steer、Topics 并发与精简命令）
- **依赖**：阶段 2（与阶段 4 文件边界完全互斥，可并行）
- **核心任务**：
  1. 彻底拆解 2,189 行 `gateway/codex_tg/app.py` 与隐式 Mixin，构建清晰组合式模块：
     - `workspace/manager.py`：私聊按 `/cd` 自动维护独立会话映射；私密群组 Topics 模式严格校验 `allowed_user_id` + 已授权群 ID（支持 `/bindgroup` 绑定与 `/settings` 查看/解绑），每个 Topic 独立维护 `cwd`、引擎、模型/effort、会话与配置；
     - `scheduler/task_scheduler.py`：每个工作区/Topic 独立任务队列，实现多 Topic 真正并行执行互不阻塞；长任务运行时管理命令（`/status`、`/files`、`/tasks`、`/cd` 等）不阻塞；运行中普通消息默认入队，`/steer` 或 Reply 进度卡片立即触发纠偏；
     - `ui/progress_board.py`：单条原地刷新动态总指挥卡片，内置节流器与 Telegram 429 退避；展示 `✅ / 🔄 / ⏳` 步骤清单、活跃与已完成子代理实时看板、具体工具/命令/文件摘要、双引擎 Token 占用，底部附 `查看详情` / `停止` 按钮；运行中原地刷新不刷屏，仅关键阶段/异常/完成发新消息；
     - `router/commands.py` & `router/callbacks.py`：收口至需求指定的 ~15 个核心命令（删除所有历史兼容别名，内联菜单 ≤ 2 层，整合 `/cd`、`/queue`、`/status`、`/settings`、`/syncconfig`、`/backup`、`/update` 等）；
     - `health/server.py`、`diagnostics.py`、`ui/formatters.py`（严格全链路脱敏）、精简后的 `app.py` 组合装配入口。
  2. 更新 `gateway/systemd/`（仅保留 `codex-tg.service` 与 `codex-tg-update@.service`）。
- **交付物**：
  - `gateway/codex_tg/{workspace,scheduler,ui,router,health}/*` 及精简重构后的 `app.py`、`telegram.py`、`diagnostics.py`
  - `tests/gateway/test_workspace_topics.py`、`test_progress_board.py`、`test_commander_flow.py`、`test_commands_callbacks.py`
- **可客观验证的验收标准**：
  1. `gateway/codex_tg/` 下严禁出现 >600 行的 God Class 或隐式 Mixin，业务代码中不存在遍布各处的 `if engine == "claude"` 分散硬编码（除引擎注册与引擎实现模块内部）；
  2. 命令注册表严格匹配需求精简清单（Telegram 主菜单命令 ≤ 15 个，无历史兼容别名，按钮层级 ≤ 2 层）；
  3. `pytest tests/gateway/` 全绿，实测覆盖：私聊 `/cd` 切项目不串上下文、两 Topic 真并行执行互不阻塞、未授权群/非管理员严格拦截、单条进度卡原地刷新与 429 节流、Reply 卡片与 `/steer` 即时注入、普通消息自动排队、Claude Steer 不可注入时按钮反馈、全链路输出脱敏；
  4. `ruff check gateway/`、`mypy gateway/codex_tg/`、`python -m compileall -q gateway/` 零报错。

---

### 阶段 4：Deployment Center 重构、底层修复、前端重设计与组件自动追新体系
- **依赖**：阶段 1（与阶段 3 文件边界互斥，可并行推进）
- **核心任务**：
  1. 模块化拆分 `deployment-center/codex_deploy/app.py` 为 `routes/`（`auth`、`deploy`、`templates`、`components`、`releases`）与 `services/`（`deploy_service`、`template_service`、`component_sync`），彻底移除 `proxy.py` 及代理/Tavily/Wheelhouse 相关 API 与数据字段。
  2. **修复 3 大底层缺陷**：
     - `deployment-center/nginx-location.conf`：`/codex-deploy/releases/` 改用 `alias /opt/codex-deploy/releases/;` + `sendfile on;` 静态直出，彻底绕开单 worker Uvicorn；
     - 多标签页 CSRF 修复：同 Session 复用稳定 CSRF secret/token（不再在页面 GET 时覆盖 `csrf_hash`），双标签页并发提交均返回 200；
     - 配置模板原子签名缓存：保存/回滚模板时原子生成并缓存签名产物（`.json` + `.sig` 一致性快照 + 合并签名信封），消除 GET 实时读私钥与双请求版本错位。
  3. **`deploy.db` 兼容迁移**：保留历史 `deployments` 只读审计记录（缺省旧字段安全降级），自动将 `config_templates` 升级为阶段 1 的单一权威 v3.0 模板（保留旧模板历史可对比/查看），新增 `component_releases` 与 `component_sync_jobs` 表。
  4. **平台组件自动追新、沙箱自检、签名发布与一键回退体系**（严格私钥隔离）：
     - `codex-deploy.service` 不持有 `release-private.pem`；新增 `codex-deploy-component-sync.service`、`.timer`（每日巡检）与 `.path`（监听 `data/component-sync.trigger` 响应 Web 端“立即检查”与“一键回退”）；
     - 实现上游巡检器：查 PyPI 最新稳定 `openai-codex` + 匹配 `openai-codex-cli-bin`（`x86_64` & `aarch64` 官方 SHA-256），查 Anthropic GCS `stable` 最新 Claude Code 版本与 `linux-x64` / `linux-arm64` 官方 SHA-256；
     - 实现隔离临时环境兼容性冒烟自检（不消耗 API Key）：验证 Codex SDK/CLI 配对、核心协议符号（Goal/Steer/Plan/SubAgent/Compact）、`app-server` 冒烟与 v3.0 `config.toml` 校验；验证 Claude CLI SHA-256、`--version`、`--help` 关键 flags（`--autocompact`、`--forward-subagent-text`、`--setting-sources`、`--effort`、`stream-json`）与 `settings.json` 校验；
     - 自检全绿自动原子签发 `releases/components.json` + `.sig` 并归档历史稳定快照；自检失败自动拦截、保持线上基线不变并在 DB/Web 高亮展示错误摘要；支持一键回退上一稳定版本（验签后原子切换）。
  5. **极简现代运维风前端重构**（`templates/`、`static/`）：移除代理/Tavily 表单；首页聚焦「部署配置 + 组件版本与自动追新状态卡（一键检查/告警横幅/一键回退）+ 最近部署记录」；配置页双引擎并排编辑、实时校验、历史与 Diff 预览，适配桌面与移动端。
  6. **精简 `release-tools/`**：删除 8 路 Wheelhouse / Mihomo / 镜像打包代码；`release.py` 仅打包轻量 Gateway 源码包（~100 KB）并 Ed25519 签名输出 `latest.json(.sig)`，提供 `component_sync_cli.py` 与更新的 `prune_releases.py`。
- **交付物**：
  - 重构后的 `deployment-center/`（含 `routes/`、`services/`、`systemd/`、`nginx-location.conf`、重构前端模板与静态资源）
  - 重构后的 `release-tools/`
  - `tests/center/`（API/安全/CSRF/迁移/模板签名缓存/组件自动追新正反路径与回退测试）与 `tests/e2e_web/test_playwright_smoke.py`
- **可客观验证的验收标准**：
  1. `pytest tests/center/` 全绿，显式验证：双标签页并发 CSRF 不报 403、模板签名缓存无竞态且 GET 不读私钥、旧 v2.4.1 `deploy.db` 无损迁移、组件自动追新 3 条完整路径（自检通过自动签名发布 / 模拟破坏性版本拦截并记录失败告警 / 一键回退恢复稳定版本）、Argon2id/Challenge/AES-GCM Claim 安全回归；
  2. Playwright 浏览器冒烟测试（Chromium headless）全绿：登录、同时打开首页与配置页并发操作、生成安装命令、组件状态卡触发检查与回退 UI、配置校验/Diff/回滚；
  3. `release-tools/release.py` 实测生成轻量 Gateway 包（体积 < 500 KB，预期 ~100 KB）且 Ed25519 验签通过；
  4. `ruff check deployment-center/ release-tools/`、`mypy deployment-center/codex_deploy/ release-tools/`、`secret_scan.py` 零报错。

---

### 阶段 5：海外直连安装器、升级器现代化与远程 Docker 验收矩阵
- **依赖**：阶段 3、阶段 4
- **核心任务**：
  1. 模块化精简重写 `installer/install.sh`（严格海外直连官方源，彻底删除代理/Wheelhouse/离线镜像逻辑）：
     - 验证 Ed25519 签名的 `latest.json` 与 `components.json`；
     - 下载轻量 Gateway 源码包并校验 SHA-256；
     - 按 `components.json` 锁定版本与官方 SHA-256 直连 PyPI 安装 `openai-codex` + `openai-codex-cli-bin` 及 Gateway 依赖，直连 Anthropic 官方渠道安装 Claude Code 并校验 SHA-256；
     - 覆盖重装时严格保留目标机既有 `~/.codex` / `~/.claude` 会话历史与用户业务目录，清理残留 v2 代理 systemd unit（若存在），替换前完整备份受管文件，验签失败/SHA-256 失败/`codex-tg-selftest` 失败自动原子回滚。
  2. 模块化重写 `gateway/bin/codex-tg-updater` 与 `gateway/bin/codex-tg-selftest`（支持按 `latest.json` 与 `components.json` 分别或联合升级 Gateway / Codex / Claude，带跨进程锁、备份与失败原子回滚）。
  3. 编写并执行 Docker 安装器验收矩阵测试（借用 `23.95.30.178` Docker 在隔离临时工作目录执行，严禁触碰 `/opt/codex-deploy`），覆盖 **Ubuntu 22.04、Ubuntu 24.04、Debian 12** × **4 类场景**：
     - 场景 A：全新一键安装 → 服务就绪 + `codex-tg-selftest` 通过；
     - 场景 B：模拟存量 v2/v3 会话目录覆盖重装 → 新 Gateway 就绪且旧 Codex/Claude 会话与用户业务目录完好保留；
     - 场景 C：篡改签名或 SHA-256 → 安装器/升级器拒绝安装并保持/回滚到旧可用状态；
     - 场景 D：注入自检失败 → 触发自动原子回滚至上一稳定版本且服务恢复健康。
- **交付物**：
  - 模块化的 `installer/install.sh`、`gateway/bin/codex-tg-updater`、`gateway/bin/codex-tg-selftest`
  - Docker 验收矩阵脚本与测试（`tests/installer_matrix/`）
- **可客观验证的验收标准**：
  1. `bash -n installer/install.sh` 及全部 shell 脚本检查零语法错误；
  2. `pytest tests/gateway/test_updater.py` 全绿；
  3. 远程 Docker 验收矩阵 **3 发行版 × 4 场景 = 12 项用例全部通过**，且 `/opt/codex-deploy` 线上文件与 `codex-deploy.service` 全程零变更。

---

### 阶段 6：全量自动化质量门禁、文档收尾与 GitHub Actions CI 全绿
- **依赖**：阶段 5
- **核心任务**：
  1. 完善 `.github/workflows/quality.yml`（覆盖 `ruff`、`mypy`、`compileall`、`bash -n`、`pip-audit`、`secret_scan.py`、`pytest` 含覆盖率门禁、Playwright 浏览器冒烟、Docker 安装器矩阵）。
  2. 跑通全仓库完整自动化检查并解决所有 lint / 类型 / 安全审计 / 覆盖率短板。
  3. 全面更新 `README.md` 与运维/升级/故障回滚文档，整理清理临时文件与死代码。
  4. 推送 `v3.0` 分支至 GitHub，确认远程 GitHub Actions CI 全绿。
- **交付物**：
  - 完整 `.github/workflows/quality.yml`、更新后的 `README.md`
  - 全绿测试与审计报告
- **可客观验证的验收标准**：
  1. `pytest --cov` 全绿且核心模块覆盖率达标（总覆盖率 ≥ 80%）；
  2. `ruff check`、`mypy`、`python -m compileall -q .`、`bash -n`、`pip-audit`、`python scripts/secret_scan.py`、Playwright 冒烟测试、Docker 验收矩阵全部 100% 通过；
  3. GitHub Actions `v3.0` 分支最新 Run 全部 Job 绿色通过（`gh run list` 验证）。

---

### 阶段 7：`23.95.30.178` 生产备份、v3.0.0 切流上线与组件自动追新实机验收（完成标准第 3 条）
- **依赖**：阶段 6
- **核心任务**：
  1. **上线前完整备份**：在 `23.95.30.178` 外部备份目录（如 `/root/backups/codex-deploy-v2.4.1-<timestamp>/`）完整备份 `/opt/codex-deploy/data/deploy.db`、`keys/`、`releases/`、`/etc/nginx/snippets/codex-deploy.conf`、`/etc/systemd/system/codex-deploy.service`、`/etc/codex-deploy.env`。
  2. **合并发版**：将 `v3.0` 合并至 `main`，打 `v3.0.0` Tag，推送 `origin/main` 与 `v3.0.0`，验证 `main` 分支 CI 全绿。
  3. **生产切流升级**：
     - 在 `/opt/codex-deploy` 拉取 `v3.0.0` 并更新依赖环境、执行 `deploy.db` 兼容迁移；
     - 更新 `/etc/nginx/snippets/codex-deploy.conf` 为 `/codex-deploy/releases/` 静态 `alias` + `sendfile on`，执行 `nginx -t && systemctl reload nginx`；
     - 安装并启用 `codex-deploy-component-sync.{service,timer,path}`，重启 `codex-deploy.service`；
     - 执行轻量发版生成 `codex-tg-3.0.0.tar.gz`（~100 KB）+ `latest.json(.sig)` + 初始 `components.json(.sig)`，并清理旧版 ~1 GB 离线 Wheelhouse/Mihomo/CLI 镜像文件（备份已留存）。
  4. **完成标准第 3 条实机验证**：
     - 验证 Nginx 直接静态返回 `/codex-deploy/releases/latest.json` 与 `components.json`（确认不经 Uvicorn）；
     - 实测手动触发与 systemd timer 触发组件巡检，验证 PyPI（Codex）与 Anthropic（Claude）版本检查 + 隔离沙箱自检通过并自动签名更新 `components.json(.sig)`；
     - 实测模拟破坏性版本注入 → 验证沙箱自检失败自动拦截、线上 `components.json` 未被污染且 Web 端高亮告警；
     - 实测 Web 端一键回退至上一稳定组件快照并切回最新稳定快照。
- **交付物**：
  - `23.95.30.178` 线上运行中的 Deployment Center v3.0.0
  - 备份归档清单与完成标准第 3 条实机验收记录
- **可客观验证的验收标准**：
  1. `systemctl is-active codex-deploy.service` 与 `codex-deploy-component-sync.timer` / `.path` 均为 `active`；
  2. `du -sh /opt/codex-deploy/releases/` 较原 1.0 GB 显著瘦身（< 5 MB），Gateway 包 < 500 KB 且 Ed25519 验签通过；
  3. `curl -sI https://gpt.cevyo.com/codex-deploy/releases/latest.json` 返回 200 且由 Nginx 静态直出（无 Uvicorn 访问日志）；
  4. 组件自动追新 3 项实机演练（自动签发通过 / 破坏性版本拦截告警 / 一键回退）全部通过并留痕。

---

### 阶段 8：真实海外 VPS 端到端闭环实测与最终交付（完成标准第 4 条）
- **依赖**：阶段 7（开始前暂停向用户获取目标海外测试 VPS、测试 Telegram Bot 与中转站凭据）
- **核心任务**：
  1. 在用户提供的真实海外 Linux VPS 上，使用真实 Telegram Bot 与中转站凭据跑通全链路 9 项场景：
     - Web 一键生成命令并成功部署上线；
     - 私聊按 `/cd` 切项目不串上下文 + 私密群组 Topics（`/bindgroup`）两项目并行执行任务互不阻塞；
     - Codex & Claude 全权加载并调用项目级 Skills / Plugins / `AGENTS.md` / `CLAUDE.md`；
     - `/goal` 长任务原地刷新展示步骤清单 + 多子代理实时进度 + 回复进度卡片/`/steer` 中途纠偏；
     - `/compact` 与双引擎 Token 占用实时显示；
     - 小文件与 >48 MB 大文件自动分片（含 `.merge.json` / `.merge.py` 合并校验）MCP 交付；
     - `/syncconfig` `tomlkit` AST 三方合并与冲突处理；
     - `/backup` 加密备份与恢复；
     - `/update` 升级与故障自动回滚。
  2. 若发现任何真机边界缺陷，立即修复、补测、重新发版复验，直至全项通过。
  3. 更新 `docs/progress.md`，输出完整最终交付总结报告。
- **交付物**：
  - 真实海外 VPS 端到端全链路验收报告
  - 全部 4 项项目完成标准闭环达成的最终 `v3.0.0`（或补丁版）发布态
- **可客观验证的验收标准**：
  1. 上述 9 项真实海外 VPS + Telegram 全链路实测全部通过并附客观验证记录；
  2. 4 项项目完成标准（减法重构达标、自动化门禁全绿、平台组件自动追新实机验收、真实海外 VPS 端到端闭环）100% 满足。

---

## 六、风险控制与质量红线

1. **线上零误伤**：阶段 1–6 全程不得修改 `23.95.30.178:/opt/codex-deploy` 或线上 Nginx/DB；远程 Docker 测试仅在独立临时目录执行并及时清理；阶段 7 切流前必须完成全量冷备并验证备份完整性。
2. **安全与脱敏红线**：全仓库强制 `secret_scan.py`，严禁私钥、API Key、Bot Token、数据库入库；所有安装与升级必须强校验 Ed25519 签名与官方 SHA-256；文件交付 MCP 拦截规则（路径穿越、符号链接/硬链接、系统凭据路径、疑似密钥、敏感 ZIP）不得削弱。
3. **独立验收机制**：每个阶段均遵循「阶段管理拆活 → 执行者实现 → 独立审查者审验 → 总指挥派独立验收代理复核 → 更新 `docs/progress.md`」闭环，不跳过测试、不留 TODO、不写占位代码。


---

## 七、`v3.1.0` 迭代计划：默认模型/配置模板逻辑重构与 Linear/Vercel 极简亮色 UI 升级

> **已由用户确认**：全部三板块优化全量落地并发布 `v3.1.0` 上线 `23.95.30.178`；视觉风格为**极简亮色（Linear / Vercel 工作台）**；默认模型为 **Codex `gpt-6.2-sol`（`Effort=high` / `Verbosity=medium`，移除 1.05M/850k 写死窗口）** 与 **Claude `sonnet`（`Effort=high`）**。

### 阶段 9（`v3.1.0-P1`）：单源默认模型、配置模板精简、校验修复与后端 API 增强
- **依赖**：阶段 8
- **交付物**：
  1. 单源默认配置收口（`gateway/codex_tg/config_defaults.py`）：全仓清除分散硬编码 `gpt-5.6-sol`，默认切 `gpt-6.2-sol`（`Effort=high`、`Verbosity=medium`），基线文案更新为 `0.174.0`；移除默认模板写死的 `model_context_window = 1050000` 与 `model_auto_compact_token_limit = 850000`（改由 Codex Runtime 按模型自适应，校验器支持可选正整数覆盖）；补全 Codex `0.174.0` `[agents]` 合法字段（`default_subagent_model`/`default_subagent_reasoning_effort`/`interrupt_message`）与 8 档 Effort（含 `none`/`ultra`）；精简多余模板噪声（移除未开 WS 时的 `websocket_connect_timeout_ms`、占位 `base_url` 与已默认开启的冗余 `[features]` 项）；
  2. Claude 默认维持 `sonnet`（`Effort=high`），移除空 `modelSettings`/`mcpServers`，模型名正则放通 `[...]`（支持 `opus[1m]`/`sonnet[1m]`）；
  3. 解决首页与 `/config` 模板冲突：Center 提供当前有效模板默认参数供首页预填，支持留空继承模板；`updater/config_init.py` 尊重未显式覆盖项继承权威模板；
  4. `deploy_service.py` 强制 Codex/Claude Base URL 与 API Key 成对校验；新增中转站连通测试与实时模型拉取端点 `POST /codex-deploy/api/provider/models`（带 HTTPS/SSRF 保护与脱敏）；
  5. `deploy.db` 显式迁移 `004`：无损升级未自定义的旧默认模板至 `v3.1.0`（保留旧历史与用户自定义模板），并将模板 `manifest` 版本改为独立单调递增（不再用 `codex+claude` 相加）。
- **可客观验证的验收标准**：全仓生产代码零 `gpt-5.6-sol` 硬编码；`pytest --ignore=tests/e2e_web --cov --cov-fail-under=80` 全绿（覆盖新默认模型、移除 1.05M 写死、8 档 Effort、`opus[1m]` 正则、`[agents]` 新字段、成对凭据校验、中转站模型拉取、模板默认继承与 DB 迁移 `004`）；`ruff`/`mypy`(Py3.12 & Py3.10)/`compileall`/`secret_scan` 零报错。

### 阶段 10（`v3.1.0-P2`）：Deployment Center 极简亮色 UI 全面重设计与交互升级
- **依赖**：阶段 9
- **交付物**：
  1. **极简亮色视觉系统（`app.css`）**：纯净白底 + 柔和浅灰画布 + 石墨黑 `#0F172A` / 靛蓝 `#4F46E5` 主交互色（翠绿仅保留给成功/验签语义）、Primary/Secondary/Ghost 三级按钮、精致边框与字阶；登录页（`login.html`/`login.js`）修复顶边圆角裁切与 48px 空占位、增加密码显隐切换与柔和氛围背景；
  2. **首页双栏部署工作台（`index.html`/`app.js`）**：顶栏导航 + 紧凑版本状态；左主表单（舒适 ~720px 列宽，**Step 1 Telegram Bot 绑定置顶**，含 `start_url` 一键打开深链 + 复制 + 刷新自动恢复已绑态；Codex/Claude/前置指令改为可折叠可选卡片，预填权威模板默认值 + 模型预设 + 「测试连接并拉取模型」 + 成对校验 + 自定义拖拽文件上传；生成命令区带缺失提示与「开始新部署」重置）+ 右侧紧凑边栏（组件自动追新摘要卡禁用无效回退 + 最近部署流，移动端卡片化零裁切）；全站 100% 统一精致中文与状态映射；
  3. **一体化配置模板工作台（`config.html`/`config.js`）**：去除死黑横幅，极简亮色双引擎编辑工作台 + 显式标注「Gateway 托管字段」；纯原生带行号与轻量语法高亮代码编辑器（Tab 缩进、脏状态指示、备注 `note` 输入、格式化、载入历史含归档模板、一键恢复 v3.1 官方默认）；真正 **LCS 最小化 Diff**（无差异不占屏）；顶部悬浮 Toast；
  4. 升级 `tests/e2e_web/test_playwright_smoke.py` 并生成桌面（1440×900）+ 移动（390×844）实测截图，由独立审查者亲自审看确认达到高质感设计标准。
- **可客观验证的验收标准**：Playwright 冒烟全绿（双视口零横向溢出、零 console/HTTP 错误、双标签 CSRF 零 403、全交互链路通过）；独立审查者实看全部 5 张截图确认视觉质感和布局无缺陷；全量 `pytest`（覆盖率 ≥ 80%）/`ruff`/`mypy`/`secret_scan` 全绿。

### 阶段 11（`v3.1.0-P3`）：发版 `v3.1.0`、CI 全绿、`23.95.30.178` 切流上线与实机复验
- **依赖**：阶段 10
- **交付物**：
  - `VERSION` / `pyproject.toml` / `CHANGELOG.md` / `README.md` 升级至 `3.1.0`，推送 `main`/`v3.0`/Tag `v3.1.0` 并确认 GitHub Actions CI **7/7 Job 绿灯**；
  - 冷备 `v3.0.4` 线上 `deploy.db` 后在 `23.95.30.178:/opt/codex-deploy` 拉取 `v3.1.0`、执行迁移 `004`、签发 `codex-tg-3.1.0.tar.gz` + `latest.json(.sig)` 并重启 `codex-deploy.service`；
  - 线上实测核验 `https://gpt.cevyo.com/codex-deploy/` 新 UI 渲染、`/config-templates/latest.json(.sig)`（默认 `gpt-6.2-sol` 无 1.05M 写死且验签通过）与 `/releases/latest.json(.sig)`（`3.1.0` 静态直出）。
- **可客观验证的验收标准**：GitHub Actions `v3.1.0` CI 7/7 绿灯；线上 `gpt.cevyo.com/codex-deploy/` 新 UI 实看无异常、公网签名资产验签全绿、`codex-deploy.service` & `component-sync.{timer,path}` 全 `active` 零报错。


---

## 八、`v3.1.1` 迭代计划：旧版 `v2.4.1` 免重填凭据一键就地迁移方案（方案 A）

> **已由用户确认**：采用方案 A，提供托管在 Deployment Center 的 `curl -fsSL https://gpt.cevyo.com/codex-deploy/migrate-v3.sh | bash` 一键就地迁移脚本，无需重新绑 Bot 或重填中转站 Key，并同步修复 `install.sh` 漏删 `telegram-proxy.conf` 的 Bug。

### 阶段 12（`v3.1.1`）：`migrate-v3.sh`、旧库工作区回填、`install.sh` 代理残留修复、CI/Docker 验收与线上发布
- **依赖**：阶段 11
- **交付物**：
  1. **修复 `installer/install.sh` 遗漏项**：`cleanup_legacy_proxy_units()` 补充清理 `/etc/systemd/system/codex-tg.service.d/telegram-proxy.conf`（空目录一并清理）与 `/opt/codex-tg-proxy`，确保曾开过代理的老机覆盖重装不因 `Requires=codex-tg-proxy.service` 回滚；
  2. **`gateway.db` v2.4.1 平滑工作区回填（显式迁移 `v5`）**：当迁移自旧 v2.4.1 库存在 `chats` 记录且尚无对应 `workspaces` 行时，自动回填 `dm:<chat_id>` 的 `cwd`、`engine`、`model`、`reasoning_effort`、`plan_reasoning_effort`、`claude_model`、`claude_effort` 与 `dm_cwd_sessions` 历史会话映射，迁移后无需手动 `/cd` / `/sessions`；
  3. **一键就地迁移脚本 `installer/migrate-v3.sh` + `gateway/codex_tg/updater/migrate_helper.py`**（由 `GET /codex-deploy/migrate-v3.sh` 公开渲染输出，内嵌 `config-template-public.pem` 与 `PUBLIC_BASE_URL`，零凭据）：
     - 前置安全校验：root/架构/Python 3.10+ 检查、旧环境检查、去代理环境变量直连 `api.telegram.org` 连通性预检（国内必须依赖代理的机器直接安全中止且零改动）、排他锁；
     - 变更前完整 `0700` 冷备（含旧 `current`、`env`、systemd units + `telegram-proxy.conf`、`gateway.db` SQLite 热备、`config.toml`、`settings.json`、`codex-tg-updater`），任意失败触发自动原子回滚；
     - 用老机现存 `/etc/codex-tg-release.pub` Ed25519 验签拉取 `latest.json(.sig)` 与 `components.json(.sig)`，安装新 venv + `Codex` + `Claude`（先于自检），保留原 Bot Token / `ALLOWED_*` / 中转站 `base_url` & API Key / `credentials.json` / `auth.json` / `~/.codex/sessions` / `~/.claude` / 用户目录，安全清洗旧代理与 `ResponsesAdapter` 遗留配置并写入 `/etc/codex-tg-config.pub`；
     - 自检 + `/health` 通过后清理旧代理单元，升完后 `/update` 与 `/syncconfig` 立即可用；
  4. **Deployment Center 路由与克制 UI 入口**：新增 `GET /codex-deploy/migrate-v3.sh` 并在首页右侧边栏增加可折叠的「从 v2.x 老版本一键迁移」复制卡片（保持 Linear/Vercel 极简风格零破坏）；
  5. **完整测试、Docker 迁移验收矩阵与上线**：
     - 单元测试覆盖迁移 `v5` 回填、`migrate_helper` 清洗旧 `config.toml`/`env`、`GET /codex-deploy/migrate-v3.sh` 与 Playwright 冒烟回归；
     - 在 `tests/installer_matrix/` 扩展老版 v2.4.1 就地迁移场景（成功迁移保凭据/保会话/清 `telegram-proxy.conf`/回填工作区 + 自检失败 100% 原子回滚 + 不可直连 Telegram 零改动中止）；
     - 升级版本至 `3.1.1`，推送 `main`/`v3.0`/Tag `v3.1.1`，确认 **GitHub Actions CI 7/7 绿灯**，冷备线上 DB 后切流部署至 `23.95.30.178` 并签发 `codex-tg-3.1.1.tar.gz`，公网复验 `https://gpt.cevyo.com/codex-deploy/migrate-v3.sh` 200 OK 且 `bash -n` 通过。
- **可客观验证的验收标准**：
  1. `bash -n` 与 `shellcheck` 检查 `installer/install.sh` 与 `installer/migrate-v3.sh` 零错误零警告；
  2. 全量 `pytest`（覆盖率 ≥ 80%）、`ruff`、`mypy`（Py3.12 & Py3.10）、`compileall`、`secret_scan.py`、Playwright 冒烟全绿；
  3. GitHub Actions `v3.1.1` CI 全部 **7/7 Job `completed / success`**（含 Ubuntu 22.04 / 24.04 / Debian 12 全量 Docker 矩阵含 v2.4.1 迁移与回滚用例）；
  4. `23.95.30.178` 线上运行 `v3.1.1`，公网 `https://gpt.cevyo.com/codex-deploy/migrate-v3.sh` 返回 200 OK 且 `releases/latest.json(.sig)`（`3.1.1`）Ed25519 验签通过、服务零报错。


---

## 九、`v3.1.2` 迭代计划：ProgressBoard 实时心跳、思考/流式反馈与 Per-Chat 429 闸门

> **已由用户确认**：解决任务运行期卡片停在 `0s` 直到 20+ 秒才跳动的问题，补齐实时思考/流式反馈、终态去重与群组多 Topic 共享 429 限流闸门，发布 `v3.1.2` 上线 `23.95.30.178` 供现网 VPS 通过 `/update` 升级。

### 阶段 13（`v3.1.2`）：ProgressBoard 实时心跳、思考/流式状态展示、终态去重与 Per-Chat 共享限流
- **依赖**：阶段 12
- **交付物**：
  1. **自适应低频心跳 Ticker**：`ProgressBoard.start()` 启动后台 `_ticker_task`（`finish()`/`close()` 必取消零泄漏），单任务默认 `5s` 刷新耗时，同 `chat_id` 存在 `N` 张活跃卡时自动放大至 `min(15s, max(5s, 4s * N))`，退避期间静默跳过不堆积；
  2. **启用思考/流式实时状态与起始事件补齐**：
     - `_runner.py` 在 `ensure_session` 就绪后将状态从「正在准备运行环境…」切为 `⏳ 等待模型响应…`；
     - `ProgressBoard` 真正消费 `_latest_thinking`/`_latest_text`（经 `Sanitizer` 严格脱敏与单行截断）：思考中展示 `💭 思考中：<最新单行摘要>`、正文输出展示 `✍️ 生成回复中…`；
     - `codex_events.py` 补映射 `ReasoningThreadItem` 启动态，`claude_parser.py` 补处理 `content_block_start`（`thinking`/`tool_use`）提前反馈；
     - `<1.5s` 超短任务保持直接跳「已完成」的克制体验。
  3. **终态去重与 Per-Chat 共享 429 闸门**：
     - `TurnCompletedEvent` 仅更新 `_usage` 不触发多余「执行中」编辑，由 `finish()` 一次性提交终态；
     - 新增按 `chat_id` 共享的编辑节流与 `backoff_until` 闸门（群内多 Topic 共享编辑间距、任一遇 429 全 `chat_id` 统一退避 `retry_after + 0.5~1.5s` 并动态 1.5x 放缓至上限 15s、连续成功后回落；普通心跳遇限流静默丢弃，`finish()` 终态优先保送）。
  4. **单测、CI 7/7 全绿与 `23.95.30.178` 发版上线**：
     - 补齐上述全部新机制的单元测试，升级版本至 `3.1.2`，推送 `main`/`v3.0`/Tag `v3.1.2` 并确认 GitHub Actions CI **7/7 Job 绿灯**；
     - 备份 `deploy.db` 后在 `23.95.30.178:/opt/codex-deploy` 拉取 `v3.1.2`、签发轻量 `codex-tg-3.1.2.tar.gz` + `latest.json(.sig)` 并复验公网静态直出与 Ed25519 验签。
- **可客观验证的验收标准**：
  1. `gateway/codex_tg/ui/`、`scheduler/`、`engine/` 新增/修改模块与单类均严格 ≤ 550 行，Python 3.10+ 兼容；
  2. 全量 `pytest --ignore=tests/e2e_web --cov --cov-fail-under=80`、`ruff`、`mypy`（Py3.12 & Py3.10）、`compileall`、`secret_scan`、Playwright 冒烟全绿；
  3. GitHub Actions `v3.1.2` CI **7/7 Job `completed / success`**；
  4. `23.95.30.178` 线上 `/releases/latest.json(.sig)` 指向 `3.1.2`（< 500 KB，Nginx 静态直出，Ed25519 验签通过），`codex-deploy.service` 与 `component-sync.{timer,path}` 均 `active` 零报错。


---

## 十、`v3.1.3` 迭代计划：修复 `/syncconfig` 别名与废弃键三方合并死锁

### 阶段 14（`v3.1.3`）：单源配置规范化（别名/废弃键/配对不变量）与 `/syncconfig` AST 兼容修复
- **依赖**：阶段 13
- **交付物**：
  1. 在 `gateway/codex_tg/config_defaults.py` 建立单源幂等规范化逻辑（供 `config_sync.py`、`migrate_helper.py`、`config_init.py` 复用）：
     - Codex：① 将 `[agents].max_concurrent_threads_per_session` 归一至 `max_threads`（同文档共存时优先 `max_threads` 去重）；② 移除废弃 `[features].multi_agent`（值为 `true` 且缺 `multi_agent_v2` 时迁为 `multi_agent_v2 = true`）；
     - Claude：弹出废弃 `modelSettings.effortLevel`（顶层缺 `effortLevel` 且合法时补至顶层，`modelSettings` 变空时移除）并清理 `maxEffortLevel`。
  2. 在 `gateway/codex_tg/config_sync.py` 彻底根治 4 类三方合并死锁：
     - `_apply()` 与 `status()` 比较/合并前对 `base_doc` / `local_doc` / `template_doc` 统一调用规范化，使两别名落在同一键 `agents.max_threads` 上走标准三方合并与冲突裁决；
     - **`render_toml()` 在保留用户 TOML 注释的 `tomlkit` AST 写回阶段**同步清理/迁移原文档中的旧别名与废弃键（`max_concurrent_threads_per_session`、`[features].multi_agent`），确保合并后写盘绝不残留双键；
     - 冲突裁决后、校验前增加 `model_context_window` 与 `model_auto_compact_token_limit` 配对不变量保护：若逐键合并拼出 `compact >= ctx`，自动转配对冲突按策略成对采纳 `local` 或 `template`（绝不产出非法组合死锁）。
  3. 补齐 `tests/gateway/test_config_sync.py` 全量回归测试（4 类场景 + 注释保留），升级发布 `v3.1.3`、确认 GitHub Actions CI 7/7 绿灯并切流上线 `23.95.30.178`。
- **可客观验证的验收标准**：
  1. 回归测试覆盖双别名互换合并、`multi_agent` 残留、`modelSettings.effortLevel` 残留、`ctx/compact` 交叉合并及 TOML 注释保留；
  2. 全量 `pytest`（覆盖率 ≥ 80%）、`ruff`、`mypy`（Py3.12 & Py3.10）、`compileall`、`secret_scan` 全绿，单文件/单类不超限；
  3. GitHub Actions `v3.1.3` CI **7/7 Job `completed / success`**；
  4. `23.95.30.178` 线上 `/releases/latest.json(.sig)` 指向 `3.1.3`（Nginx 静态直出、Ed25519 验签通过、服务零报错）。
