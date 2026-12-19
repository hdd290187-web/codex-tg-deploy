# Changelog

All notable changes to this project are documented in this file.

## [Unreleased] — 4.0.0 candidate

<!-- gateway-notes
[en] On 2.4.x or 3.2.0, do not use /update for 4.0. Stop tasks, check paths and permissions, and make a protected backup. Owners must review migrate-v3.sh rendered by the trusted center and run it on the host. Use /update only on managed 4.x, running as non-root codex-tg in a restricted workspace. For rollback, restore the old release and its data snapshot.
[zh-CN] 2.4.x 或 3.2.0 首次迁移到 4.0 非 root 账户 codex-tg 时，切勿使用旧版 /update。请先停止任务，妥善备份并复核路径和权限。由机主审阅已信任的部署中心渲染的 migrate-v3.sh，在原主机执行同一份文件。受管 4.x 生效后才可用 /update。新服务默认限制工作区。回退时同时恢复旧版本及其配套数据快照。
-->

**Breaking change.** The Gateway now runs as `codex-tg` with a restricted workspace. Before upgrading, stop active tasks, take a protected backup and review existing paths, credentials, privileges and custom templates. Keep the previous release and matching data snapshot together for rollback.

**Migrating from 2.4.x or 3.2.0.** The old `/update` cannot perform the first migration to the non-root 4.0 service. Use the deployment center already trusted by the host. Publish Gateway 4.0 and matching components signed with the original key. Verify the original release source and the release public key pinned on the host. The owner must download and review the center-rendered `migrate-v3.sh`, save that same file on the original host and run `sudo bash /root/migrate-v3.sh` during a maintenance window. Custom database and upload paths need manual migration. The script activates the target release. Check `/status` and use `/update` only for later upgrades once managed 4.x is running.

- License the project’s own code, documentation and artwork under [MIT](LICENSE). Include the license and the appropriate third-party notices in the source, Gateway and Deployment Center distributions.
- Try a local Telegram maintenance task without a bot or model account. A simulated engine runs real Python tests before and after a sample fix and generates a downloadable report.
- Install from reviewed source on one Linux host. Codex can use its own CLI login, an official API key or a custom endpoint. Claude Code is optional. Existing webhooks require separate confirmation.
- Switch English and Simplified Chinese in Telegram and the deployment center. Each chat or topic keeps its own preference.
- Harden signed updates, queued tasks, file delivery and template merges. Keep the existing Gateway database schema and migrate the deployment center with a backup.
- Start polling after the private binding challenge. Reject commands addressed to a different Bot. Enforce per-Topic directory checks and avoid silently repeating work after a restart.
- Decline Codex goals carrying an unenforceable USD budget, including previously queued goals. Claude checks reported costs between turns. Use provider limits to cap spend.
- Check recovery files and database integrity before rolling back. Separate a signed release publisher from the Web service and from unprivileged upstream compatibility probes.
- Preserve existing engine bindings on reinstall when credentials are omitted. Explicit deactivation requires a separate choice. Keep upload limits and existing group batches. Managed configuration backups now include template merge bases. During the first migration, old root-owned template caches stay in the protected snapshot.
- Require confirmation when a file might already have been delivered. Reconcile interrupted component switches and validate the active signed pair and SQLite WAL before restoring the center.
- Check the local queue before a full-access grant. On Ubuntu 24.04, check the workspace sandbox prerequisites in `docs/offline-flow.md` in the source tree before relying on command execution.
- Defer Telegram polling, task dispatch and file delivery until the host commits a Gateway switch. An automatic rollback can then start the restored service without first confirming new messages.

### 中文摘要

4.0.0 为未发布候选。项目自有代码、文档和图形采用 [MIT 许可证](LICENSE)，源码、网关与部署中心均随附许可和相应的第三方声明。Gateway 改用独立服务账号，默认限制工作区。新服务在主机确认版本切换后才开始轮询、分发任务和投递文件。升级前请停止任务，备份配置、数据库与旧版本，复核历史路径、凭据、权限和自定义模板。原有高权限不再默认为已授权。增加本地演示、单机源码安装、中英文切换与独立的 webhook 接管确认。Codex 可单独使用，Claude Code 可选。

**从 2.4.x 或 3.2.0 迁移。** 旧版 `/update` 无法完成首次 4.0 非 root 迁移。请先在主机已信任的部署中心沿用原签名密钥，发布 4.0 网关和配套组件。核对原发布源和主机上固定的发布公钥。机主需下载并审阅中心渲染的 `migrate-v3.sh`，将同一份文件保存到原主机，在维护窗口内执行 `sudo bash /root/migrate-v3.sh`。自定义数据库路径和上传目录需要手动迁移。脚本成功后即切换到目标版本，请用 `/status` 核对。受管 4.x 生效后才可用 `/update` 进行后续升级。

覆盖安装时，留空凭据会保留现有引擎绑定，停用需单独选择。迁移时保留上传限制和旧群组批次。受管配置备份会保存模板合并基线。首次迁移时，原 root 账户的模板缓存留在受保护的快照中。文件回执不确定时须确认后再发。部署中心恢复前会核对 SQLite 预写日志和已签名的组件清单，重启后会检查未完成的切换。开启全权前增加本地队列检查。Ubuntu 24.04 请先核对源码中 `docs/offline-flow.zh-CN.md` 列出的工作区沙箱前提。

In the full source tree · 完整源码中的参考文件

- Migration and recovery · 迁移与恢复 — `docs/operations.md`, `docs/operations.zh-CN.md`
- Installation test matrix · 安装测试矩阵 — `tests/installer_matrix/README.md`

## [3.2.0] - 2026-12-12

- 新装默认使用 gpt-6.3-astra，审查使用 gpt-6.2-sol。推理与计划为 xhigh，上下文窗口为 872,000，自动压缩阈值为 740,000。实际容量取决于中转站和模型。
- Telegram 菜单按常用操作重排。/help 查看完整指令，/models 查看中转站声明的工具、图片和上下文能力，/context 查看实时占用和压缩记录。
- /update 展示本机版本、已验签版本和更新说明。可一键升级全部组件，或按组件单独升级。/syncconfig 单独同步配置。
- 重启后继续等待队列，断网后补发未送达的结果。可能已执行的任务标记为中断，核对后用 /retry 编号确认重试。
- /diagnose 增加内存、磁盘、数据库及服务检查。拆分双引擎的会话、执行与健康检查模块，修正累计用量影响当前上下文显示的问题。

## [3.1.3]

### Fix `/syncconfig` Alias, Deprecated Key & Paired Limit Three-Way Merge Deadlocks
- **Single-Source Idempotent Config Normalization (`gateway/codex_tg/_config_normalize.py`, re-exported via `gateway/codex_tg/config_defaults.py`)**:
  - Added `normalize_config_for_sync(engine, doc)` (and `normalize_config_with_report(engine, doc)`) returning an immutable deep-copied, idempotent normalized mapping for both `codex` and `claude` engines:
    - **Codex**: canonicalizes `[agents].max_concurrent_threads_per_session` to `[agents].max_threads` (preferring `max_threads` when both coexist) and removes deprecated `[features].multi_agent` (migrating strictly boolean `True` to `[features].multi_agent_v2 = True` only when `multi_agent_v2` is absent).
    - **Claude**: pops legacy `modelSettings.effortLevel` (backfilling normalized valid effort when top-level `effortLevel` is missing/`None`/blank), strips nested `modelSettings.<model>.maxEffortLevel` (removing emptied model entries and removing `modelSettings` when emptied by deprecated key cleanup), and pops top-level `maxEffortLevel` without ever overwriting an existing valid top-level `effortLevel`.
  - Consolidated `gateway/codex_tg/updater/config_init.py` and `gateway/codex_tg/updater/migrate_helper.py` onto the same single source of truth while preserving `migrate_helper.py` `stripped` audit reporting and TOML comment preservation.
- **Modular Merge & `tomlkit` AST Write-Back Cleanup (`gateway/codex_tg/_config_merge.py`, `gateway/codex_tg/config_sync.py`)**:
  - Extracted pure three-way merge, `tomlkit` AST rendering, and paired context-limit invariant helpers into `gateway/codex_tg/_config_merge.py` (with full backward-compatible re-exports in `config_sync.py`), keeping both modules well below 550 lines.
  - Normalized `base_doc` / `local_doc` / `template_doc` in `ConfigSync._apply()` and `current_doc` / `base_doc` in `ConfigSync.status()` so equivalent aliases merge on `agents.max_threads` without false modification flags or dual-key deadlocks in either direction.
  - Updated `render_toml()` to migrate/remove legacy `[agents].max_concurrent_threads_per_session` and `[features].multi_agent` in-place in the `tomlkit` AST (covering standard tables, inline tables, dotted keys, and `OutOfOrderTableProxy` split sections) while preserving header, section, and inline comments.
  - Added paired invariant protection for `model_context_window` / `model_auto_compact_token_limit` (`CONTEXT_LIMITS_CONFLICT_PATH = "model_context_window/model_auto_compact_token_limit"`): when merging two individually valid sides yields `compact >= ctx`, `ConfigSync._apply()` surfaces a secret-free paired conflict or atomically applies the chosen `local` / `template` pair (including key removal when absent on the chosen side) instead of deadlocking at post-merge validation.
- **Regression Tests (`tests/gateway/test_config_sync.py`)**:
  - Added 10 comprehensive regression tests covering single-source normalization, local-vs-remote alias merges in both directions, `[features].multi_agent` & `OutOfOrderTableProxy`/`InlineTable`/dotted-key AST cleanup (including nested inline tables, explicit legacy-key preservation, and round-trip structural fallback), Claude legacy `modelSettings.effortLevel`/`maxEffortLevel` cleanup, and all `model_context_window` / `model_auto_compact_token_limit` paired invariant scenarios.

## [3.1.2]

### ProgressBoard Live Heartbeat, Thinking/Streaming Feedback, Terminal Dedup & Per-Chat 429 Gate
- **Per-Chat Shared Edit Gate & Dynamic 429 Backoff (`gateway/codex_tg/ui/edit_gate.py`)**:
  - Added `ChatEditGate` and `ChatEditGateRegistry` (owned by `TaskScheduler.edit_gate_registry` and injected per `chat_id` in `scheduler/_runner.py`) to serialize edits across concurrent Topics in the same supergroup via a shared `edit_lock`, enforce a shared `>= 3.0s` minimum spacing when `active_boards > 1`, and propagate HTTP 429 `backoff_until = max(backoff_until, now + retry_after + jitter)` (default jitter in `[0.5, 1.5]s`) across the entire `chat_id`.
  - Added `1.5x` dynamic slowdown scaling (capped strictly at `15.0s`) on rate-limit events with automatic decay back toward `1.0x` after every 3 consecutive successful edits, plus priority-tiered edit handling (`heartbeat` silently drops during backoff/lock/spacing without piling up; `event` coalesces; `terminal` bypasses normal spacing while honoring shared `backoff_until` and retrying 429s up to 3 times for reliable final delivery).
- **Adaptive Low-Frequency Heartbeat Ticker & Short-Task Restraint (`gateway/codex_tg/ui/progress_board.py`, `_progress_render.py`)**:
  - Updated default `min_edit_interval` to `2.0s` across `ProgressBoard`, `TaskScheduler`, and `Gateway` so ultra-short tasks (`< 1.5s`) avoid intermediate flicker and transition directly to the terminal card.
  - Added an adaptive background heartbeat ticker (`heartbeat_interval = 5.0s` default; scales to `min(15.0s, max(base, 4.0 * active_boards))` for concurrent boards on the same chat) that keeps elapsed time fresh while silently skipping during backoff, with guaranteed cancellation and gate unregistration in both `finish()` and `close()`.
  - Added `ProgressBoard.set_status(...)` (invoked by `scheduler/_runner.py` as `⏳ 等待模型响应…` right after `ensure_session` completes) and live thinking/generating status rendering (`💭 深度思考中…`, `💭 思考中：<single-line summary>`, `✍️ 生成回复中…`) that yields priority to active tools/subagents and smoothly resumes once tools finish.
  - Enforced sanitization-before-truncation across thinking summaries (`format_thinking_preview`), tool/command/path activity lines (`format_activity_description` / `on_event_logged`), and sliding-window streaming buffers (`_stream_buffer.py` / `SubAgentTrack`), added stateful unclosed-PEM redaction across streaming chunks, and hardened `_SENSITIVE_PATH_RE` in `formatters.py` against catastrophic ReDoS backtracking.
  - Deduplicated terminal renders by making `TurnCompletedEvent` update `_usage` only without scheduling a redundant in-progress edit before `finish()`.
- **Dual-Engine Early Start Event Coverage (`codex_events.py` / `_codex_items.py`, `claude_parser.py` / `_claude_helpers.py` / `_claude_blocks.py`)**:
  - Mapped Codex `ReasoningThreadItem` on `ItemStartedNotification` (even with empty `summary`) and non-empty `ItemCompletedNotification` to `TextDeltaEvent(is_thinking=True)` for immediate thinking feedback.
  - Added Claude `stream_event` `content_block_start` handling for `thinking` (preserving assistant backfill when initial text is empty) and `tool_use` (early `ToolActivityEvent(IN_PROGRESS)` / `SubAgentEvent(RUNNING)` while deferring checklist meta-tools `TodoWrite`/`TaskCreate`/`TaskUpdate` and `Task` to full `assistant` blocks and preserving `forwarded_chunks` on `SubAgentTracker` updates).
  - Modularized `progress_board.py`, `task_scheduler.py`, `codex_events.py`, and `claude_parser.py` so every modified/new module and class stays strictly `<= 550` lines with 100% backward-compatible symbol re-exports.

## [3.1.1]

### In-Place `v2.4.1` → `v3.1.1` Credential-Preserving Migration (`migrate-v3.sh`)
- **Zero-Reentry In-Place Migration Script (`installer/migrate-v3.sh`) & Config Upgrade Engine (`gateway/codex_tg/updater/migrate_helper.py`)**:
  - Added a standalone in-place migration script hosted publicly by Deployment Center (historical download-and-execute instructions retired, see the reviewed migration procedure in the source file `installer/README.md`) so existing overseas direct-connect `v2.4.x` VPS installations can upgrade directly to `v3.x` without rebinding the Telegram Bot or re-entering relay API keys.
  - Added read-only pre-flight guards (root/arch/Python 3.10+, existing install verification, `v3.x` idempotency guard advising `/update` unless `--force`, and proxy-stripped direct reachability probes to Telegram API & `latest.json` that abort with zero disk mutations on unreachable networks).
  - Implemented `0700` pre-mutation cold backup (managed files, legacy proxy units/directories, SQLite online `.backup()` + post-stop byte-level snapshot), Ed25519 signature verification against the host's `/etc/codex-tg-release.pub`, SHA-256 verified Codex SDK/CLI & Claude Code CLI installation prior to selftest, `/etc/codex-tg-config.pub` provisioning, lossless config upgrades (`migrate_helper.py` preserving credentials while stripping proxy/Mihomo/Tavily/Adapter vars, recovering real upstream `base_url` from `credentials.json` when `config.toml` pointed at `127.0.0.1`, removing deprecated `multi_agent` / `1050000` / `850000` / `supports_websockets = false`, migrating `modelSettings.effortLevel`), and full byte-for-byte atomic rollback on any failure.
- **Idempotent SQLite Schema Migration `v5` (`v5_backfill_legacy_chat_workspaces`)**:
  - Added explicit migration `v5` in `gateway/codex_tg/storage/migrations.py` (keeping `v1`–`v4` definitions and checksums byte-for-byte immutable) to automatically backfill legacy `v2.4.1` `chats` rows (`codex_cwd`, `claude_cwd`, `active_engine`, `model`, `reasoning_effort`, `plan_reasoning_effort`, `claude_model`, `claude_effort`, `thread_id`, `claude_session_id`) into `workspaces` (`dm:<chat_id>`) and `dm_cwd_sessions` using `INSERT OR IGNORE`, while sanitizing invalid models/efforts/paths and strictly skipping negative or bound group `chat_id`s.
- **Fixed `installer/install.sh` Legacy Proxy Drop-In Cleanup & Rollback Ordering**:
  - Included `/etc/systemd/system/codex-tg.service.d/telegram-proxy.conf` and `/opt/codex-tg-proxy` in pre-install backup and rollback restoration, recorded legacy proxy active state (`OLD_PROXY_ACTIVE` / `OLD_PROXY_TIMER_ACTIVE`), removed `telegram-proxy.conf` before `systemctl daemon-reload` and service restart, and deferred destructive `cleanup_legacy_proxy_units()` until after selftest and `/health` pass so failures roll back cleanly to the previous proxy + Gateway stack.
- **Deployment Center Public Route & Minimal Homepage Card**:
  - Added unauthenticated `GET /codex-deploy/migrate-v3.sh` (`text/x-shellscript`, `Cache-Control: no-store`) rendering `PUBLIC_BASE_URL` and base64-encoded `config-template-public.pem` with strict PEM/placeholder guards and zero secret leakage.
  - Added a collapsible "从 v2.x 老版本一键迁移" copy card to the homepage sidebar (`index.html`, `app.js`, `app.css`) with Playwright smoke coverage (`tests/e2e_web/test_playwright_smoke.py`).
- **Expanded 3-OS Docker Installer & Migration Verification Matrix (Scenario E)**:
  - Upgraded `tests/installer_matrix/fake-systemctl` to enforce `Requires=` drop-ins and extended `tests/installer_matrix/` (`run_scenario.sh`, `mock_center.py`, `prepare_matrix.py`, `run_matrix.sh`, `.github/workflows/quality.yml`) with Scenario B drop-in regression checks and Scenario E (`E3` pre-flight zero-mutation abort, `E2` forced selftest failure 100% atomic rollback to `v2.4.1`, and `E1` full `v2.4.1 → v3.1.1` migration + `v5` DB backfill + zero secret leakage) across Ubuntu 22.04, Ubuntu 24.04, and Debian 12.

## [3.1.0]

### Single-Source Model Defaults & Authoritative Config Template Cleanup
- **Codex `gpt-6.2-sol` Default & Adaptive Context Window (`Codex 0.174.0` Baseline)**:
  - Consolidated all production defaults onto `gateway/codex_tg/config_defaults.py` with `DEFAULT_CODEX_MODEL = "gpt-6.2-sol"`, `DEFAULT_CODEX_EFFORT = "high"`, and `DEFAULT_CODEX_VERBOSITY = "medium"`, eliminating scattered legacy `gpt-5.6-sol` hardcodes across Gateway, Deployment Center, and tests, and updating baseline comments/metadata to `openai-codex 0.174.0`.
  - Removed hardcoded `model_context_window = 1050000` and `model_auto_compact_token_limit = 850000` from the default Codex `config.toml` template so Codex Runtime adapts context limits per model automatically, while keeping optional positive-integer overrides validated by `validate_codex_config`.
  - Stripped redundant template noise: omitted `websocket_connect_timeout_ms` when `supports_websockets` is not enabled, removed placeholder `base_url` entries from the public template, and trimmed already-default-on `[features]` flags.
- **8-Level Effort, Codex `0.174.0` `[agents]` Allowlist & Clean Claude Defaults**:
  - Expanded Codex effort validation and selectors to all 8 supported levels (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`).
  - Extended the Codex `0.174.0` `[agents]` schema allowlist with `default_subagent_model`, `default_subagent_reasoning_effort`, and `interrupt_message`.
  - Kept Claude defaults clean at `sonnet` / `high`, removed empty `modelSettings` and `mcpServers` blocks from the default Claude `settings.json` template, and broadened the Claude model name pattern to accept bracketed identifiers such as `opus[1m]` and `sonnet[1m]`.

### Template Default Inheritance, Paired Credential Validation & Provider Model Discovery API
- **Unified Homepage ↔ `/config` Template Inheritance**:
  - Added `GET /codex-deploy/api/config/defaults` so the deployment form pre-fills from the active authoritative Codex/Claude templates and supports leaving fields unset to inherit template values cleanly.
  - Updated `gateway/codex_tg/updater/config_init.py` to respect omitted overrides and inherit authoritative template settings instead of clobbering them with hardcoded form fallbacks.
- **Strict Paired Credential Validation**:
  - Enforced paired Base URL + API Key validation for both Codex and Claude relay credentials in `deployment-center/codex_deploy/services/deploy_service.py`, preventing half-configured deployments.
- **Live Relay Connectivity Test & Model Discovery (`POST /codex-deploy/api/provider/models`)**:
  - Added `deployment-center/codex_deploy/services/provider_service.py` and `POST /codex-deploy/api/provider/models` (CSRF-protected) to verify relay reachability and fetch live model lists for Codex/Claude providers, hardened with strict HTTPS enforcement, DNS/IP SSRF blocking (loopback, private, link-local, metadata ranges), and automatic API key redaction in errors/logs.

### Deployment Center Database Migration `004` & Independent `manifest_version`
- **Lossless Migration `004` (`004_v310_defaults_and_manifest_counter`)**:
  - Added explicit SQLite migration `004` in `deployment-center/codex_deploy/db.py` creating `center_meta` and automatically upgrading unmodified legacy `v3.0.x` default Codex/Claude templates (matched via canonical SHA-256 fingerprints) to `v3.1.0` while preserving full revision history, legacy archives, and user-customized templates untouched.
- **Independent Monotonic `manifest_version`**:
  - Decoupled signed template snapshot `manifest_version` from `codex_version + claude_version` summation, tracking it via a dedicated monotonic counter in `center_meta` across edits, rollbacks, and migrations.

### Linear / Vercel Minimal Light UI Redesign & Workbench Upgrades
- **Minimal Light Visual System (`app.css`, `login.html`, `login.js`)**:
  - Rebuilt the Deployment Center styling around a crisp Linear/Vercel light palette (pure white cards on subtle neutral canvas, `#0F172A` graphite / `#4F46E5` indigo primary accents, emerald reserved for verified/success states, 3-tier Primary/Secondary/Ghost buttons, refined borders and typography).
  - Polished the login page (`login.html`/`login.js`) with fixed top border-radius clipping, removed dead placeholder space, added password visibility toggle, and subtle atmospheric backdrop.
- **Two-Column Deployment Workbench (`index.html`, `app.js`)**:
  - Redesigned the homepage with a compact top navigation & version status bar, comfortable ~720 px primary form column placing **Step 1 Telegram Bot Binding** at the top (one-click `start_url` deep link, copy action, and auto-restored bound state across reloads), collapsible optional Codex/Claude/custom-prompt cards pre-filled with template defaults, model presets, live "Test Connection & Fetch Models", paired credential validation, drag-and-drop prompt file upload, missing-field hints on command generation, and a "Start New Deployment" reset flow alongside a compact right sidebar (component auto-sync status with disabled invalid rollbacks + recent deployments stream, responsive card layout on mobile).
- **Unified Configuration Template Workbench (`config.html`, `config.js`)**:
  - Replaced the dark banner with a clean dual-engine light editor workbench highlighting Gateway-managed fields, featuring a native line-numbered syntax-highlighted code editor (Tab indentation, dirty indicator, revision `note` input, formatter, history & legacy archive loader, one-click restore to official `v3.1` defaults), a true **LCS minimal diff** viewer (hidden when identical), and floating top toast notifications.
- **Desktop & Mobile Browser Verification**:
  - Expanded `tests/e2e_web/test_playwright_smoke.py` to cover the redesigned login, deployment, and config flows across desktop (`1440×900`) and mobile (`390×844`) viewports with zero horizontal overflow, console errors, or CSRF 403s.

## [3.0.4]

### Security Hardening — Goal Persistence Secret Redaction (`SEC-P8-01`)
- **Engine-Layer Goal Metadata Allowlist & Error Scrubbing**:
  - Added fail-closed engine metadata filtering (`sanitize_engine_goal_metadata`) in `gateway/codex_tg/engine/codex_ops.py` and `gateway/codex_tg/engine/claude_ops.py` before calling `GoalStore`, stripping `endpoint`, `api_key`, `auth_token`, `headers`, `credentials`, `secret`, `password`, `cookie`, and other sensitive keys while preserving safe execution context (`cwd`, `model`, `effort`, `task_id`, `chat_id`, `topic_id`, `thread_id`, `session_id`, etc.) and keeping in-memory `TurnRequest.metadata["endpoint"]` intact for runtime execution.
  - Added runtime secret and credential-pattern scrubbing for engine error/detail strings and warning logs across `codex_ops.py`, `claude_ops.py`, and `scheduler/task_scheduler.py`.
- **Storage Write-Boundary Defense (`GoalStore` & Backup Restore)**:
  - Introduced `gateway/codex_tg/storage/sanitize.py` and enforced recursive sensitive-key stripping (case-insensitive & separator/camelCase normalized, without dropping LLM token-accounting keys such as `token_budget`, `tokens_used`, `max_tokens`, `context_tokens`, `token_count`) plus value-level secret-pattern redaction (`sk-...` / `sk-proj-...` / `sk-ant-...`, `Bearer` / `Basic` / `Authorization` / `X-API-Key`, Telegram Bot Token, PEM private key blocks, GitHub/AWS keys, URL-embedded credentials) at all `GoalStore` write boundaries (`upsert_goal`, `update_progress`, `clear_goal`, `recover_interrupted_goals`) for both `metadata_json` and `detail`.
  - Hardened `gateway/codex_tg/backups.py` restore path so restoring pre-v3.0.4 encrypted snapshots automatically sanitizes restored `goals.metadata_json` and `goals.detail` rows before inserting into SQLite.
- **Idempotent SQLite Schema Migration `v4` (`v4_sanitize_goal_metadata`)**:
  - Added explicit migration `v4` in `gateway/codex_tg/storage/migrations.py` (leaving `v1`/`v2`/`v3` definitions and checksums untouched) to automatically scrub existing `v3.0.0`–`v3.0.3` `goals.metadata_json` (handling JSON objects, non-dict JSON, and malformed non-JSON text) and `goals.detail` rows on upgrade.
- **Regression Tests**: Added targeted security regression tests covering `CodexEngine.run_goal`, `ClaudeEngine.run_goal` (including runtime endpoint override preservation), `GoalStore` nested key/value sanitization, `v3 -> v4` upgrade & idempotency, and encrypted backup restore scrubbing.

## [3.0.3]

### Codex 0.174.0 Native `/compact` Completion & Cold-Session Resume Fixes
- **Modern `ContextCompactionThreadItem` & `turn/completed` Recognition (`BUG-P8-01`)**:
  - Updated `_wait_for_idle_compact()` in `gateway/codex_tg/engine/codex_ops.py` to recognize `ItemCompletedNotification` wrapping `ContextCompactionThreadItem` (with a short post-item grace window `_COMPACT_POST_ITEM_GRACE_SECONDS = 1.0` to drain trailing `turn/completed` / `thread/tokenUsage/updated` events) and `TurnCompletedNotification` with `TurnStatus.completed`, while retaining full compatibility with legacy `ContextCompactedNotification` (`thread/compacted`) and immediate `FAILED` reporting on `failed` / `interrupted` compaction turns.
  - Updated `_map_thread_item()` in `gateway/codex_tg/engine/codex_events.py` to set `mapped.compacted_session_id = session_id` when `ContextCompactionThreadItem` completes, ensuring active-goal `/compact` waiters wake immediately on Codex 0.174.0+.
- **Cold-Session Resume & Evicted-Thread Retry for `/compact` (`BUG-P8-02`)**:
  - Added `CodexEngine._ensure_thread_loaded_for_compact()` in `gateway/codex_tg/engine/codex.py` and wired `flush_pending_reload()` + `ensure_session` callback into `CodexEngine.compact()` / `execute_compact()`, so persisted sessions are transparently loaded via `thread_resume` before `thread/compact/start` without extra RPCs on hot cached sessions and without creating orphan empty threads when rollouts are missing.
  - Concurrent cold-session `/compact` requests coalesce onto a single `thread_resume` + `thread/compact/start`, and cached sessions evicted server-side retry once with `force_resume=True` on `thread not found` RPC errors.
- **Regression Tests**: Added 6 targeted compaction regression tests in `tests/gateway/test_codex_engine.py` covering Codex 0.174.0 idle sequences, post-item grace completion, active-goal waiter wakeups, cold-session resume coalescing, missing-rollout honest failure, and evicted-thread retry.

## [3.0.2]

### ConfigSync Dual Public Key Isolation Fix
- **Separate Config Template Public Key (`config_public_key_path`)**: Added `Config.config_public_key_path: Path = Path("/etc/codex-tg-config.pub")` in `gateway/codex_tg/config.py` (reading `CODEX_TG_CONFIG_PUBLIC_KEY` in `Config.from_env()` with whitespace-safe fallback to `/etc/codex-tg-config.pub`, and preserving backward compatibility for existing `Config(...)` construction).
- **Fixed `Gateway.config_sync` Key Wiring**: Updated `gateway/codex_tg/app.py` to initialize `ConfigSync` with `config.config_public_key_path` instead of `config.release_public_key_path`, restoring Ed25519 verification of Deployment Center `/config-templates/latest.json(.sig)` snapshots signed by the dedicated config-template key while strictly rejecting release-key signatures.
- **Installer, Config Init & Diagnostics Parity**: Updated `gateway/codex_tg/updater/config_init.py` (`--config-public-key` and `CODEX_TG_CONFIG_PUBLIC_KEY` in `/etc/codex-tg.env`), `installer/install.sh` (passing `--config-public-key /etc/codex-tg-config.pub`), `gateway/codex_tg/updater/models.py` (whitespace-safe key env fallback), and `gateway/codex_tg/diagnostics.py` (independent Ed25519 verification of `/config-templates/latest.json(.sig)` against `config_public_key_path` during `/diagnose`).
- **Dual-Key Regression Tests**: Added isolated two-keypair regression tests across `tests/gateway/test_config_sync.py`, `tests/gateway/test_commands_callbacks.py`, `tests/gateway/test_router_callbacks_and_ops.py`, `tests/gateway/test_models_telegram_bootstrap.py`, and `tests/gateway/test_updater_install_helper.py`.

## 3.0.1

### Codex WebSocket Compatibility & Transport Defaults
- **HTTP SSE Default for Custom Relays**: Updated `gateway/codex_tg/config_defaults.py` (`CodexTemplateOptions.supports_websockets: bool | None = None`) so the default Codex `config.toml` template omits `supports_websockets` (using Codex's native HTTP SSE default for third-party relays) and documents opt-in `supports_websockets = true` via an inline TOML comment, without injecting deprecated `features.responses_websockets`.
- **Flexible Validation & Accurate Audit**: Relaxed `validate_codex_config` so `supports_websockets` may be omitted, `false`, or `true` (still strictly rejecting non-boolean values on both primary and secondary providers), and updated `config_audit.audit_codex` to report `WebSocket=enabled`, `WebSocket=disabled`, or `WebSocket=default(HTTP SSE)`.
- **Respect `config.toml` in Installer & Engine**: Removed forced `supports_websockets = True` injection from `updater/config_init.py` and `engine/codex_ops.py` (`build_sdk_config`), removed `_is_forbidden_websocket_override` so explicit `extra_config_overrides` pass through cleanly, and updated `check_codex_health` metadata (`websockets_enabled`) to reflect actual `extra_config_overrides` and `codex_home/config.toml` settings.
- **Deployment Center Smooth Migration (`003_v301_codex_websocket_default`)**: Added idempotent SQLite migration 003 in `deployment-center/codex_deploy/db.py` to append the v3.0.1 default Codex template when an existing instance still carries an unmodified v3.0.0 default template (preserving history and refreshing the Ed25519 signed snapshot on startup), while leaving customized templates, fresh databases, and direct v2.4.1 → v3.0.1 upgrades untouched.

## 3.0.0

### Architecture & Positioning
- **Pure Overseas Linux VPS Direct-Install Architecture**: Completely decoupled the control plane (Deployment Center) from the runtime plane (autonomous VPS Gateway) with zero persistent tunnel or agent callback.
- **Legacy Proxy & Offline Bloat Removed**: Removed legacy Mihomo/PySocks proxy tooling, multi-arch offline Wheelhouse packaging, standalone Tavily search bridge, local HTTP request-rewriting shim (`ResponsesAdapter`), and obsolete v2 helper/audit scripts.
- **Lightweight Ed25519 Signed Releases**: `release-tools/release.py` now builds deterministic ~100–250 KB Gateway source tarballs signed with Ed25519 (`codex-tg-<ver>.tar.gz`, `latest.json(.sig)`), while VPS hosts install official upstream packages directly with strict SHA-256 verification.
- **Single Authoritative Config Source**: Consolidated Codex (`0.173.0+`) and Claude Code (`2.1.332+`) default templates and structural validators into `gateway/codex_tg/config_defaults.py`, shared across Gateway, Deployment Center, and installer.

### Dual-Engine Full-Capability Baseline
- **Codex Engine (`openai-codex==0.173.0` + `openai-codex-cli-bin==0.173.0`)**:
  - Restored native WebSocket transport (`supports_websockets = true`), `approval_policy = "never"`, `sandbox_mode = "danger-full-access"`, and `web_search = "live"`.
  - Enabled stable v3.0 features (`goals`, `memories`, `multi_agent_v2`, `plugins`, `skill_search`, `hooks`) and `[agents]` concurrency defaults (`max_threads = 6`).
  - Added native `/goal` lifecycle, live `/steer` injection, native `/compact`, plan steps, and sub-agent activity streaming.
- **Claude Code Engine (`stable 2.1.332`)**:
  - Enabled bidirectional `stream-json` transport, `permissions.defaultMode = "bypassPermissions"` + `--dangerously-skip-permissions`, `--autocompact`, `--forward-subagent-text`, and `--setting-sources` so user/project `CLAUDE.md`, `AGENTS.md`, Skills, Plugins, and Hooks load natively.
  - Added full 5-level effort support (`low`, `medium`, `high`, `xhigh`, `max`) and honest `/compact` status reporting.
- **Unified `AgentEngine` Protocol Contract**: Standardized engine capabilities, sessions, turns, steer, goals, compaction, token usage, and health checks across both engines.

### Telegram Commander UX & Reliability
- **Multi-Workspace Isolation**: Automatic per-`cwd` session isolation and restoration in private chats (`/cd`), plus authorized private supergroup Topics (`/bindgroup`) with independent directories, sessions, and concurrent execution queues.
- **Live Progress Board & Real-Time Steering**: Single-message in-place progress cards aggregating tool calls, plan steps, concurrent sub-agents, and live Token usage; support replying directly to progress cards or running `/steer <instruction>`.
- **Streamlined Command Set**: Standardized 15 Telegram menu commands (`/goal`, `/steer`, `/stop`, `/compact`, `/new`, `/sessions`, `/cd`, `/queue`, `/batch`, `/files`, `/tasks`, `/status`, `/settings`, `/syncconfig`, `/update`) plus 7 auxiliary commands (`/start`, `/bindgroup`, `/run`, `/cancel`, `/sendfile`, `/diagnose`, `/backup`), consolidating all configuration into a ≤ 2-level `/settings` inline menu.
- **Durable & Secure Foundations**: AES-256-GCM durable inbound buffering, album/burst/manual `/batch` upload aggregation, Stdio MCP secure file delivery (symlink/hardlink/path/secret/ZIP guards + >48 MB splitting with `.merge.json`/`.merge.py`), `tomlkit` AST 3-way config template merge (`/syncconfig`), and AES-256-GCM encrypted config backups (`/backup`).

### Deployment Center & Component Auto-Tracking
- **Upstream Component Auto-Tracking & Isolated Sandbox Verification**:
  - Modularized `deployment-center/codex_deploy/services/component_sync/` (`models`, `upstream`, `probes`, `sandbox`, `signing`, `facade`, `service`).
  - Automated daily check (`codex-deploy-component-sync.timer`) and instant trigger (`codex-deploy-component-sync.path`) running in an isolated privileged oneshot worker (`codex-deploy-component-sync.service`) while `codex-deploy.service` stays unprivileged (`InaccessiblePaths=/opt/codex-deploy/keys/release-private.pem`, read-only `releases/`).
  - Zero-API-key sandbox smoke checks validate Codex SDK/CLI pairing, protocol symbols, `codex app-server` config audit, Claude SHA-256, `--version`, all 8 required v3.0 CLI flags, and 5-level effort settings before atomic Ed25519 signing and history archiving; breaking candidates are blocked with redacted alerts without touching the live baseline, and historical snapshots support verified one-click rollback.
- **Static Serving & Atomic Template Cache**: Added Nginx `alias` + `sendfile` static delivery for `/codex-deploy/releases/` and atomic Ed25519 signed caching for `/codex-deploy/config-templates/latest.json(.sig)`.
- **Lossless v2.4.1 Upgrade Path**: Automatic SQLite schema migration preserving v2.4.1 audit history and legacy config templates for diff inspection, plus installer-level user data preservation, legacy proxy cleanup, and automatic failure rollback.
- **Security Hardening**: Tightened loopback test PyPI URL delimiters and `@` userinfo rejection in `installer/install.sh`, removed duplicate root `deployment-center/codex-deploy.service` in favor of the single canonical `deployment-center/systemd/codex-deploy.service`, and enforced multi-tab CSRF / Argon2id / claim-once secret destruction.

### Engineering & Quality Gates
- Established unified `pyproject.toml` quality gates: `ruff`, `mypy` (Python 3.12 & 3.10, `--strict` on core modules), `compileall`, `bash -n` / `shellcheck`, `pip-audit`, `scripts/secret_scan.py`, `pytest --cov --cov-fail-under=80`, Playwright browser E2E smoke tests, and 3-OS × 4-scenario Docker installer verification matrix.

> Earlier v1.x and v2.x release histories remain preserved in Git history (see tags `baseline-v2.3.4`, `v2.4.0`, and `v2.4.1`).
