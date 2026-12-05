# Codex TG Deployment Center & Gateway (v3.1.2)

面向**纯海外自有 Linux VPS（零代理直连）**的轻量一次性部署与签名发布中心 + 双引擎（**Codex** & **Claude Code**）Telegram 总指挥网关。

---

## 1. 架构总览：控制面与运行面彻底解耦

v3.0 彻底移除历史代理组件（Mihomo/PySocks）、离线 Wheelhouse 镜像、独立 Tavily 桥接与本地 HTTP 改写垫片，回归纯海外 Linux VPS 直连官方上游的精简高可靠架构：

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ 控制面：Deployment Center（无状态轻量发布中心，如 https://<domain>/codex-deploy） │
│                                                                            │
│  [Nginx]                                                                   │
│   ├─ /codex-deploy/releases/*   ── alias + sendfile 静态直出（不经 Python）  │
│   │    ├─ latest.json(.sig) & codex-tg-3.1.2.tar.gz (~100-250 KB 源码包)    │
│   │    └─ components.json(.sig) & history/components-*.json(.sig)          │
│   └─ /codex-deploy/*            ── 反代至 127.0.0.1:8787                    │
│        └─ codex-deploy.service (非特权 User=codex-deploy，隔离 release 私钥) │
│             ├─ Linear/Vercel 极简亮色控制台 + Argon2id 登录 + Telegram 绑定 │
│             ├─ 中转站连通测试/拉取模型 (/api/provider/models) + 成对凭据校验│
│             ├─ 一次性安装凭据 (AES-256-GCM，即领即毁)                         │
│             ├─ 一体化模板工作台 + 独立递增 manifest_version Ed25519 签名缓存│
│             └─ 组件状态看板 → 写 data/component-sync.trigger                 │
│                                      │ (systemd .path + 每日 .timer 触发)    │
│                                      ▼                                     │
│        codex-deploy-component-sync.service (独立 oneshot 签名 Worker)       │
│          PyPI / Anthropic GCS 巡检 → 隔离沙箱零 Key 冒烟自检                  │
│          → 校验通过才使用 release-private.pem 原子签发与归档；失败阻断告警     │
└────────────────────────────────────────────────────────────────────────────┘
                        │ 一次性安装 / 手动 /update / /syncconfig（无常驻回连）
                        ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ 运行面：目标海外 Linux VPS（完全独立自治运行）                                │
│                                                                            │
│  installer/install.sh (验签 latest.json & components.json)                 │
│   ├─ 解压 ~100-250 KB Gateway 源码包 → 创建隔离 .venv                       │
│   ├─ 直连官方 PyPI 校验 SHA-256 安装 openai-codex + openai-codex-cli-bin    │
│   └─ 直连官方 Anthropic GCS 校验 SHA-256 安装 Claude Code 原生二进制         │
│                                                                            │
│  codex-tg.service (Gateway 运行时)  +  codex-tg-update@.service (独立升级器) │
│   ├─ CodexEngine (0.174.0+ app-server, HTTP SSE / 可选 WebSocket, goals/memories/multi_agent_v2)
│   ├─ ClaudeEngine (2.1.332+ stream-json, bypassPermissions, 5 档 effort)   │
│   ├─ Per-cwd 私聊隔离 + 私密群组 Topics 多工作区并发调度                     │
│   ├─ 原地刷新进度看板 + 子代理聚合 + Token 占用 + Reply/steer 实时纠偏        │
│   └─ AES-GCM 入站缓冲 + Stdio MCP 安全文件交付 (>48 MB 分片) + 加密备份恢复   │
└────────────────────────────────────────────────────────────────────────────┘
```

### 核心定位与安全边界

- **控制面与运行面零长连接**：Deployment Center 仅在部署瞬间签发一次性安装命令、托管静态签名产物与配置模板；目标 VPS 安装完成后完全自治运行。
- **双密钥隔离签名**：
  - `release-private.pem` / `release-public.pem`：仅由离线发布工具 `release.py` 与独立 `codex-deploy-component-sync.service` 访问；Web 进程 `codex-deploy.service` 通过 `InaccessiblePaths=/opt/codex-deploy/keys/release-private.pem` 与只读 `releases/` 物理隔离。
  - `config-template-private.pem` / `config-template-public.pem`：用于 Deployment Center 对双引擎公共配置模板原子签名缓存，Gateway 通过 `/syncconfig` 验签合并。
- **一次性凭据即领即毁**：部署凭据以 AES-256-GCM 加密暂存，安装脚本首次 `POST /api/install/claim/<token>` 领取后立即销毁密文；所有 API 错误响应与日志均经过凭据脱敏。

---

## 2. 双引擎原生全权能力基线

配置默认值与校验规则统一收敛在单一权威源 [config_defaults.py](gateway/codex_tg/config_defaults.py)，Gateway、Deployment Center 与安装脚本共用同一份规范：

| 维度 | Codex 引擎 | Claude Code 引擎 |
| :--- | :--- | :--- |
| 官方基线版本 | `openai-codex==0.174.0` + `openai-codex-cli-bin==0.174.0`（PyPI 官方源 + SHA-256 校验） | `stable 2.1.332`（Anthropic GCS 官方通道 + SHA-256 校验） |
| 传输与协议 | `wire_api = "responses"`，默认走稳定 HTTP SSE（中转站确认支持时可按需启用 `supports_websockets = true`） | 双向 `stream-json`，开启 `--autocompact` 与 `--forward-subagent-text` |
| 全权执行基线 | `approval_policy = "never"`、`sandbox_mode = "danger-full-access"`、`web_search = "live"` | `permissions.defaultMode = "bypassPermissions"` + `--dangerously-skip-permissions` |
| 默认模型与 Effort | `gpt-6.2-sol` · `high` / `medium` Verbosity（支持 8 档：`none/minimal/low/medium/high/xhigh/max/ultra` 及独立 Plan Effort） | `sonnet` · `high`（支持 5 档：`low/medium/high/xhigh/max`，放通 `opus[1m]`/`sonnet[1m]` 等方括号模型名） |
| 生态与特性开关 | `[features]` 精简至非默认必要项（`memories`、`multi_agent_v2`）；`[agents]` `max_threads = 6`，白名单支持 `0.174.0` `default_subagent_model`/`default_subagent_reasoning_effort`/`interrupt_message` | `--setting-sources` 完整加载用户与项目级 `CLAUDE.md`、`AGENTS.md`、Skills、Plugins、Hooks；移除空 `modelSettings`/`mcpServers`，开启 `autoCompactEnabled` / `autoMemoryEnabled` / `fileCheckpointingEnabled` / `showThinkingSummaries` |
| 上下文管理 | 上下文窗口与自动压缩阈值默认由 Codex Runtime 按所选模型自适应（可按需手动覆写），支持 `/compact` 原生压缩 | 自动压缩开启，`/compact` 诚实汇报 `--autocompact` 状态与实时 Token 占用 |

---

## 3. Telegram 总指挥交互体验

- **持久化长任务（`/goal`）**：支持为工作区设定持久化多轮目标，可选 `--max-turns N`、`--token-budget N`、`--max-budget-usd X`，支持 `/goal pause` 与 `/goal clear` 及进度卡片一键控制。
- **原地刷新进度看板**：单条进度消息原地平滑更新，内置自适应低频心跳（单任务默认 `5s` 刷新耗时，同群 `N` 张并发卡自动放缓至 `min(15s, max(5s, 4s * N))`）与按 `chat_id` 共享的 429 限流退避闸门；实时呈现等待响应、思考摘要（先全量脱敏再折叠截断）、流式回复生成、工具调用、执行计划步骤、多子代理（SubAgent）并发状态与当前会话 Token 占用，并对 `< 1.5s` 超短任务与终态事件做防抖去重，支持内联按钮查看详情或优雅中断。
- **实时纠偏（Reply / `/steer`）**：任务执行期间可直接 **Reply（回复）进度卡片** 或发送 `/steer <指令>` 向运行中的 Turn 注入实时纠偏；若当前阶段不支持直接注入，自动提供「加入队列 / 中断并重跑」快捷确认。
- **多工作区并行隔离**：
  - **私聊（DM）**：通过 `/cd <目录>` 自动按 `cwd` 隔离并恢复对应目录的历史会话；切换目录不打断当前运行中任务。
  - **私密超级群（Topics）**：将 Bot 加入私密超级群并开启 Topics，由管理员发送 `/bindgroup` 授权后，每个 Topic 自动获得独立工作目录、独立会话与并发执行队列。

---

## 4. 命令速查表

> 与 [context.py](gateway/codex_tg/router/context.py) 及 [commands.py](gateway/codex_tg/router/commands.py) 实际注册的命令 100% 对齐。

### 4.1 Telegram 菜单核心命令（15 项）

| 命令 | 用法与说明 |
| :--- | :--- |
| `/goal` | 查看活跃 Goal，或 `/goal <目标> [--max-turns N] [--token-budget N] [--max-budget-usd X]` 启动长任务；支持 `/goal pause`、`/goal clear` |
| `/steer` | `/steer <纠偏指令>` 向运行中任务实时纠偏（亦可直接 Reply 进度卡片） |
| `/stop` | 优雅中断当前工作区正在运行的任务 |
| `/compact` | 触发上下文压缩（Codex 执行原生压缩；Claude 汇报自动压缩状态与实时 Token 占用） |
| `/new` | 为当前工作区创建全新会话 |
| `/sessions` | 分页浏览并切换当前引擎的历史会话 |
| `/cd` | 查看当前目录，或 `/cd <路径>` 切换工作目录（私聊自动按目录恢复/隔离会话） |
| `/queue` | 查看当前工作区等待队列，或 `/queue clear` 清空等待队列（不影响运行中任务） |
| `/batch` | 开启多文件手动聚合批次（配合 `/run` 提交、`/cancel` 取消；相册与连续突发上传也会自动聚合） |
| `/files` | 查看近期成品文件列表并支持安全重发（状态待确认时触发二次确认） |
| `/tasks` | 查看近期任务历史，或 `/tasks <任务ID>` 查看详情并在失败/中断状态手动重试 |
| `/status` | 查看 Gateway/引擎版本、当前目录、活跃 Goal 及双引擎实时 Token 占用 |
| `/settings` | 打开 ≤ 2 层统一设置面板：切换引擎、动态拉取或自定义模型、Effort / Plan Effort、中转站凭据、前置指令与已绑定群组管理 |
| `/syncconfig` | 同步部署中心签名配置模板（`/syncconfig [status\|export\|local\|template]`），支持 `tomlkit` AST 三方合并、冲突交互裁决与脱敏导出 |
| `/update` | 打开升级面板或 `/update [normal\|force\|gateway\|codex\|claude\|all]`，升级前自动创建加密备份并由独立 `codex-tg-update@<mode>.service` 原子切换 |

### 4.2 辅助与运维命令（7 项）

| 命令 | 用法与说明 |
| :--- | :--- |
| `/start` | 显示 v3.0 快速使用指引 |
| `/bindgroup` | 在开启 Topics 的私密超级群内授权绑定，或 `/bindgroup unbind` 解绑；私聊发送可查看已授权数量 |
| `/run` | 立即提交当前 `/batch` 手动多文件批次 |
| `/cancel` | 取消当前待输入配置项或待提交批次 |
| `/sendfile` | `/sendfile <VPS 绝对文件路径>` 登记后台安全发送队列（不阻塞当前任务） |
| `/diagnose` | 后台一键环境诊断（不调用模型），检测异常权限时提供一键修复确认按钮 |
| `/backup` | 管理 AES-256-GCM 加密配置备份：`/backup`（交互恢复面板）、`/backup create`、`/backup list` |

---

## 5. 高可靠底座能力

- **AES-GCM 耐用入站缓冲**：Telegram 入站文本、媒体与多文件批次加密持久化落盘，进程重启不丢失。
- **多文件 / 相册 / Batch 聚合**：自动合并媒体组（Album）与短时间连续突发附件，也支持 `/batch` → 上传多个文件 → `/run` 手动提交。
- **Stdio MCP 安全文件交付**：
  - 严格拦截路径越界、符号链接/硬链接逃逸、敏感系统目录（`/proc`、`/sys`、`/etc`、`/root/.ssh`、`/root/.codex`、`/root/.claude`、密钥目录等）、私钥/凭据文件名及内容特征、敏感 ZIP 内嵌条目。
  - 超过 48 MB 的文件自动按 `48,000,000` 字节切分，并生成带 SHA-256 校验信息的 `.merge.json` 与独立 Python 合并脚本 `.merge.py`，逐片确认送达回执。
- **配置模板 `tomlkit` AST 三方合并（`/syncconfig`）**：拉取部署中心 Ed25519 签名的双引擎模板，通过 `tomlkit` 保留本地注释与自定义配置键，仅对真正冲突的字段提供 `local / template` 交互裁决，并支持一键脱敏导出。
- **AES-256-GCM 加密备份与原子恢复（`/backup`）**：备份核心配置文件与状态表，恢复前自动创建当前状态快照，全程原子替换。

---

## 6. Deployment Center 自动追新与发布机制

### 6.1 上游组件自动巡检、沙箱自检与原子签发

由独立 oneshot 单元 [codex-deploy-component-sync.service](deployment-center/systemd/codex-deploy-component-sync.service) 驱动（每日 `04:15 UTC` 经 `.timer` 巡检，亦监听 `data/component-sync.trigger` 经 `.path` 即时响应 Web 端操作）：

1. **上游巡检**：查询官方 PyPI（`openai-codex` 与 `openai-codex-cli-bin`，过滤预发布、yanked 与 `musllinux`，强制配齐 `manylinux` `x86_64` + `aarch64` 双架构 wheel）与 Anthropic GCS（`stable` 版本及 `linux-x64` / `linux-arm64` SHA-256 清单）。若线上签名有效且版本与全平台 SHA-256 完全一致，直接 `NO_UPDATE` 短路。
2. **零 API Key 隔离沙箱冒烟自检**：
   - 校验 Codex SDK/CLI 配对、核心协议符号（`AsyncCodexClient`、`AsyncThread`、`AsyncTurnHandle`、Goal/Steer/Plan/SubAgent/Compact），并在临时 `CODEX_HOME` 下使用 v3.0 权威 `config.toml` 启动 `codex app-server` 冒烟；
   - 校验 Claude Code 二进制 SHA-256、`--version`、`--help` 中全部 8 项 Gateway 必需参数（`--autocompact`、`--forward-subagent-text`、`--setting-sources`、`--effort`、`--output-format`、`stream-json`、`--permission-mode`、`--dangerously-skip-permissions`）及 5 档 effort 配置模板。
3. **原子签发与失败拦截**：
   - 全部检查通过：使用 `release-private.pem` 签名并自验，原子归档至 `releases/history/components-<release_id>.json(.sig)`，再原子更新 `releases/components.json(.sig)`；
   - 任一项失败：置为 `BLOCKED` 并展示脱敏告警明细，**线上稳定基线丝毫不动**；
   - **一键回退**：Web 端触发回退任务后，特权 Worker 校验归档路径防越界、数据库记录 SHA-256、Ed25519 签名及 `release_id` 一致性，全部通过才原子切换回目标历史快照。

### 6.2 v3.1 极简亮色工作台、中转站模型拉取与模板签名缓存

- **Linear / Vercel 极简亮色控制台**：
  - **双栏部署工作台（`/`）**：Step 1 Telegram Bot 绑定置顶（含一键深链 `start_url`、复制与刷新自动恢复已绑态）；Codex / Claude / 前置指令采用可折叠卡片，自动通过 `GET /codex-deploy/api/config/defaults` 预填当前有效权威模板参数，留空即继承模板（`updater/config_init.py` 同步尊重模板继承）。
  - **成对凭据校验与实时模型拉取**：`deploy_service.py` 强制 Codex/Claude 的 Base URL 与 API Key 成对配置；新增 `POST /codex-deploy/api/provider/models`（CSRF 保护 + HTTPS/SSRF 拦截 + 自动密钥脱敏），支持在部署前一键测试中转站连通性并实时拉取可用模型列表。
  - **一体化配置模板工作台（`/config`）**：原生带行号与语法高亮的代码编辑器（支持 Tab 缩进、脏状态指示、版本备注 `note`、格式化、载入历史/归档模板与一键恢复 `v3.1` 官方默认）、真实 **LCS 最小化 Diff** 对比、显式标注 Gateway 托管字段及顶部悬浮 Toast 反馈。
- **Nginx 静态直出**：[nginx-location.conf](deployment-center/nginx-location.conf) 将 `/codex-deploy/releases/` 直接映射到 `/opt/codex-deploy/releases/`（`alias` + `sendfile on` + `autoindex off` + 禁止点文件），大并发下载不占用 Python 进程。
- **独立 `manifest_version` 原子签名缓存与无损迁移 `004`**：配置模板保存/回滚或启动升级时，由 `TemplateService` 原子写入缓存清单与 Ed25519 签名（`/codex-deploy/config-templates/latest.json`、`.sig`、`latest.envelope.json`），采用 `center_meta` 维护独立单调递增 `manifest_version`；SQLite 迁移 `004` 自动无损升级未自定义的旧 `v3.0.x` 默认模板至 `v3.1.0`，完整保留历史记录与用户自定义模板。

### 6.3 首次部署 Deployment Center

```bash
# 1. 生成两对 Ed25519 密钥（release 与 config-template）
.venv/bin/python release-tools/bootstrap_keys.py --keys-dir /opt/codex-deploy/keys

# 2. 生成 /etc/codex-deploy.env（Argon2id 密码哈希 + 随机 256-bit 主密钥与 pepper）
CODEX_DEPLOY_BOOTSTRAP_PASSWORD='<strong-passphrase>' \
  .venv/bin/python release-tools/bootstrap_center.py \
    --public-base-url https://<your-domain>/codex-deploy

# 3. 打包并签名轻量 Gateway Release（~100-250 KB）
.venv/bin/python release-tools/release.py release --version 3.1.2

# 4. 沙箱自检并签发初始 components.json(.sig)
.venv/bin/python release-tools/component_sync_cli.py bootstrap

# 5. 安装 systemd 单元与 Nginx 配置片段
cp deployment-center/systemd/codex-deploy*.{service,timer,path} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now codex-deploy.service \
  codex-deploy-component-sync.timer \
  codex-deploy-component-sync.path
```

---

## 7. 从 v2.4.1 升级迁移到 v3.1.1 指南

### 7.1 免重填凭据一键就地迁移（推荐，v3.1.1 新增）

对于已部署 `v2.4.1` 且位于**海外直连网络**的 Linux VPS，无需重新绑定 Telegram Bot 或重新填写中转站 API Key，以 `root` 执行一条命令即可原地无损升级至 `v3.1.1`：

```bash
curl -fsSL https://gpt.cevyo.com/codex-deploy/migrate-v3.sh | bash
```

> 自建 Deployment Center 请将域名替换为你的 `PUBLIC_BASE_URL`（例如 `https://<your-domain>/codex-deploy/migrate-v3.sh`），亦可在部署中心首页右侧边栏展开「从 v2.x 老版本一键迁移」一键复制。若机器已是 `v3.x`，脚本会安全提示直接在 Telegram 使用 `/update` 升级（如需强制执行可附加 `--force`）。

迁移脚本 [migrate-v3.sh](installer/migrate-v3.sh) 配合 [migrate_helper.py](gateway/codex_tg/updater/migrate_helper.py) 自动完成：
- **零改动直连预检**：剥离全部代理环境变量直连探测 Telegram API 与 Release 源；无法直连海外网络的机器立即安全中止、零磁盘改动，原有 `v2.4.1` 完好运行。
- **全量 `0700` 冷备与 SQLite 热备**：变更前完整备份旧版 `env`、systemd 单元、`telegram-proxy.conf`、旧代理目录与 `gateway.db`（含停服后字节级快照），任意步骤或自检失败自动原子回滚恢复原 `v2.4.1` 服务。
- **免重填凭据与工作区无损继承**：使用本机 `/etc/codex-tg-release.pub` Ed25519 强验签拉取 `v3.1.1` 与官方 Codex/Claude 组件，原样保留 Bot Token、`ALLOWED_*`、中转站凭据、`credentials.json`、`auth.json`、`~/.codex/sessions`、`~/.claude` 与业务目录，自动安装 `/etc/codex-tg-config.pub`、清洗旧代理/Mihomo/Tavily/`ResponsesAdapter` 配置残留，并通过 SQLite 显式迁移 `v5` 自动回填 `dm:<chat_id>` 工作区与 `dm_cwd_sessions` 历史会话。
- **健康验收后再清理旧代理**：确认新 Gateway 自检与 `/health` 通过后，彻底停用并删除旧 `codex-tg-proxy*`、`/opt/codex-tg-proxy` 与 `codex-tg.service.d/telegram-proxy.conf`。

### 7.2 覆盖重装升级（重新配置凭据场景）

如需在 `v2.4.1` 海外 VPS 上更换 Bot 或中转站凭据，亦可直接重跑 Deployment Center 首页生成的新一键安装命令覆盖升级：

1. 在已升级至 v3.1.1 的 Deployment Center 面板完成登录与表单配置，生成一次性安装命令并在目标 VPS 以 `root` 执行。
2. 安装脚本 [install.sh](installer/install.sh) 会自动备份旧配置与旧代理 drop-in、保留 `/root/.codex` 与 `/root/.claude` 历史会话及既有 SQLite 数据（自动完成 `v1 → v5` 迁移）、构建隔离 `.venv` 并校验安装官方组件；待自检与 `/health` 全部通过后彻底清理旧代理单元、`/opt/codex-tg-proxy` 与 `telegram-proxy.conf`，失败自动原子回滚。
3. 升级完成后，在 Telegram 发送 `/status` 与 `/diagnose` 确认双引擎版本、配置模板同步与连通性正常。

---

## 8. 运维、排障与故障回滚手册

### 8.1 Deployment Center 常用运维命令

```bash
# 查看服务与巡检定时器状态
systemctl status codex-deploy.service codex-deploy-component-sync.timer codex-deploy-component-sync.path

# 手动验证线上 components.json Ed25519 签名
/opt/codex-deploy/.venv/bin/python /opt/codex-deploy/release-tools/component_sync_cli.py --json verify

# 手动立即执行上游巡检与沙箱自检
/opt/codex-deploy/.venv/bin/python /opt/codex-deploy/release-tools/component_sync_cli.py check

# CLI 回退到指定历史组件快照
/opt/codex-deploy/.venv/bin/python /opt/codex-deploy/release-tools/component_sync_cli.py rollback --release-id <RELEASE_ID>

# 保守清理过期发布包（先演练，确认后加 --apply；永远保护 latest/components/活跃快照）
/opt/codex-deploy/.venv/bin/python /opt/codex-deploy/release-tools/prune_releases.py --keep 5 --keep-components 10
```

### 8.2 目标 VPS Gateway 常用排障命令

```bash
# 查看 Gateway 服务与日志
systemctl status codex-tg.service
journalctl -u codex-tg.service -n 100 --no-pager

# 查看独立升级器日志
tail -n 100 /opt/codex-tg/logs/updater.log

# 运行本地自检脚本
/opt/codex-tg/current/bin/codex-tg-selftest

# 查看或切换已保留的发布版本（手工紧急回滚）
ls -la /opt/codex-tg/releases/
ln -sfn /opt/codex-tg/releases/<prev-version> /opt/codex-tg/current
systemctl restart codex-tg.service
```

---

## 9. 目录结构

- `deployment-center/`：FastAPI 部署中心（含拆分后的 `services/component_sync/` 包、模板、静态资源、Nginx 片段与 `systemd/` 规范单元）
- `gateway/`：Telegram Gateway 运行时（双引擎、调度器、统一存储、进度看板、路由器、独立升级器与自检脚本）
- `installer/`：海外 VPS 直连官方源的一键安装脚本（`install.sh`）与 `v2.4.x → v3.x` 免重填凭据一键就地迁移脚本（`migrate-v3.sh`）
- `release-tools/`：密钥生成（`bootstrap_keys.py`）、环境初始化（`bootstrap_center.py`）、轻量发版（`release.py`）、组件巡检签名 CLI（`component_sync_cli.py`）与保留清理（`prune_releases.py`）
- `scripts/`：静态密钥泄露扫描等工程脚本（`secret_scan.py`）
- `tests/`：Gateway 单元/协议/迁移测试、Deployment Center 安全/迁移/组件同步测试、Playwright 浏览器 E2E 冒烟测试、Docker 3 OS × 5 场景安装与就地迁移矩阵测试

---

## 10. 开发与全量质量门禁

本项目采用严格的全栈质量门禁（支持 **Python 3.10 与 Python 3.12**，核心模块启用 `mypy --strict`）：

```bash
# 1. 代码风格与静态检查
ruff check .

# 2. 类型检查（Python 3.12 默认 + Python 3.10 兼容核验；裸命令 mypy 亦默认检查三部分）
mypy gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
mypy --python-version 3.10 gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/

# 3. 字节码编译检查
python -m compileall -q gateway/ deployment-center/ release-tools/ scripts/

# 4. Shell 语法与 ShellCheck 检查（全部 5 个脚本）
bash -n installer/install.sh installer/migrate-v3.sh tests/installer_matrix/run_matrix.sh tests/installer_matrix/run_scenario.sh tests/installer_matrix/fake-systemctl
shellcheck installer/install.sh installer/migrate-v3.sh tests/installer_matrix/run_matrix.sh tests/installer_matrix/run_scenario.sh tests/installer_matrix/fake-systemctl

# 5. 依赖漏洞审计（独立隔离 venv 安装 pip-audit，与 CI 保持一致）与敏感凭据扫描
python3 -m venv /tmp/codex-tg-audit-venv
/tmp/codex-tg-audit-venv/bin/python -m pip install --upgrade pip pip-audit
/tmp/codex-tg-audit-venv/bin/pip-audit -r gateway/requirements.lock --no-deps
/tmp/codex-tg-audit-venv/bin/pip-audit -r requirements-center.lock --no-deps
SITE_PKGS="$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
/tmp/codex-tg-audit-venv/bin/pip-audit --path "$SITE_PKGS"
python scripts/secret_scan.py

# 6. 单元与集成测试（覆盖率门槛 >= 80%）
pytest --ignore=tests/e2e_web --cov --cov-report=term-missing --cov-fail-under=80

# 7. Deployment Center 浏览器 E2E 冒烟（Playwright）
pytest tests/e2e_web/test_playwright_smoke.py -v

# 8. 隔离 Docker 安装与就地迁移矩阵（Ubuntu 22.04 / Ubuntu 24.04 / Debian 12 × 5 场景 A–E = 15 用例）
bash tests/installer_matrix/run_matrix.sh --os ubuntu:22.04
```

更多开发规范、Python 3.10/3.12 兼容约定与发布流程见 [CONTRIBUTING.md](CONTRIBUTING.md)，版本变更详情见 [CHANGELOG.md](CHANGELOG.md)。
