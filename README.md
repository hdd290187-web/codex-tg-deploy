# Codex TG Deployment Center & Gateway (v3.2.0)

面向**纯海外自有 Linux VPS（零代理直连）**的轻量一次性部署与签名发布中心 + 双引擎（**Codex** & **Claude Code**）Telegram 总指挥网关。

### 给朋友部署

1. 在部署中心验证朋友的专用 Telegram Bot。验证会移除该 Bot 已有的 webhook。让朋友用自己的账号私聊 Bot，发送页面给出的完整 `/start <验证码>`，确认页面显示绑定成功。
2. 将中转站地址和 Key 一起留空，为每台机器单独生成一次性安装命令，私下发给机主。命令默认 10 分钟内有效，领取凭据后失效。机主在自己的 Linux VPS 上检查并执行命令。
3. 安装后由机主在 Bot 私聊的 `/settings` 中填写自己的中转站地址与 Key。保存时会发起模型测试，可能产生费用。Gateway 在本机向 Codex 注入 `CODEX_TG_API_KEY`，无需创建 `auth.json`。公共模板不含私人 Key。
4. 发送 `/status` 和 `/diagnose` 核对服务状态。之后运行、会话和文件都在这台 VPS 上。用 `/update check` 查看已签名的新版本，确认后按需更新。用 `/syncconfig` 单独同步公共模板。

**权限提醒** 默认配置允许引擎在服务账户权限下直接操作系统，安装脚本以 root 运行。只在机主知情并同意的专用 VPS 上部署，保护好 Bot Token 和绑定的 Telegram 账户。

---

## 1. 架构总览：控制面与运行面彻底解耦

v3.0 彻底移除历史代理组件（Mihomo/PySocks）、离线 Wheelhouse 镜像、独立 Tavily 桥接与本地 HTTP 改写垫片，回归纯海外 Linux VPS 直连官方上游的精简高可靠架构：

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ 控制面：Deployment Center（无状态轻量发布中心，如 https://<domain>/codex-deploy） │
│                                                                            │
│  [Nginx]                                                                   │
│   ├─ /codex-deploy/releases/*   ── alias + sendfile 静态直出（不经 Python）  │
│   │    ├─ latest.json(.sig) & codex-tg-3.2.0.tar.gz (签名清单与源码包)      │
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
│  installer/install.sh (验签 codex-tg-<版本>.json 与 components.json)       │
│   ├─ 校验并解压 Gateway 源码包 → 创建隔离 .venv                            │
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
| 默认模型与 Effort | 主模型 `gpt-6.3-astra`，审查模型 `gpt-6.2-sol`；推理和计划均为 `xhigh`，Verbosity 为 `medium` | `sonnet` · `high`（支持 5 档：`low/medium/high/xhigh/max`，放通 `opus[1m]`/`sonnet[1m]` 等方括号模型名） |
| 生态与特性开关 | `[features]` 开启 `api_key_model_discovery`、`image_generation`、`goals`、`memories`、`multi_agent_v2`，`[agents]` 的 `max_threads = 6` | 加载用户与项目级 `CLAUDE.md`、`AGENTS.md`、Skills、Plugins、Hooks，开启 `autoCompactEnabled`、`autoMemoryEnabled`、`fileCheckpointingEnabled`、`showThinkingSummaries` |
| 上下文管理 | 默认窗口 `872000`，自动压缩阈值 `740000`；可手动 `/compact`，实际容量取决于模型和中转站 | 自动压缩开启，`/compact` 诚实汇报 `--autocompact` 状态与实时 Token 占用 |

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
| `/help` | 查看当前版本和按用途分组的完整命令 |
| `/status` | 查看当前目录、引擎、活跃任务、队列、Goal、上下文及更新状态 |
| `/new` | 为当前工作区创建全新会话 |
| `/sessions` | 分页浏览并切换当前引擎的历史会话 |
| `/cd` | 查看当前目录，或 `/cd <路径>` 切换工作目录（私聊自动按目录恢复/隔离会话） |
| `/models` | 切换模型。查看目录声明的上下文、图片输入、生图和工具能力。缺失的信息显示为未知，查询不会发起推理 |
| `/context` | 查看引擎报告的当前用量、占比、剩余量和本工作区当前引擎最近 5 条成功压缩记录。支持刷新与手动压缩 |
| `/goal` | 查看活跃 Goal，或 `/goal <目标> [--max-turns N] [--token-budget N] [--max-budget-usd X]` 启动长任务。支持 `/goal pause`、`/goal clear` |
| `/stop` | 优雅中断当前工作区正在运行的任务 |
| `/queue` | 查看当前工作区等待队列，或 `/queue clear` 清空等待队列（不影响运行中任务） |
| `/tasks` | 查看当前工作区的任务历史，或 `/tasks <任务ID>` 查看详情并在失败或中断后确认重试 |
| `/files` | 查看近期成品文件列表并支持安全重发（状态待确认时触发二次确认） |
| `/settings` | 打开 ≤ 2 层统一设置面板：切换引擎、动态拉取或自定义模型、Effort / Plan Effort、中转站凭据、前置指令与已绑定群组管理 |
| `/diagnose` | 后台检查内存、磁盘、SQLite 与 WAL、systemd、引擎和签名清单，不调用模型 |
| `/update` | 与 `/update check` 一样只检查本机版本、已验签版本和更新说明。可用按钮或 `/update all` 升级全部，也支持 `normal`、`force`、`gateway`、`codex`、`claude`。按组件独立备份与回滚 |

### 4.2 辅助与运维命令（11 项）

| 命令 | 用法与说明 |
| :--- | :--- |
| `/start` | 显示和 `/help` 相同的快速使用指引 |
| `/retry` | 发送 `/retry 42` 或 `/retry #42`，核对可能已经执行的操作再确认。相同原任务只会创建一个重试任务 |
| `/steer` | `/steer <纠偏指令>` 向运行中任务实时纠偏，也可以直接回复进度卡片 |
| `/compact` | Codex 执行原生压缩，Claude 汇报自动压缩状态与实时用量 |
| `/batch` | 开启多文件手动聚合批次 |
| `/syncconfig` | 同步已签名的公共模板。支持 `status`、`export`、`local`、`template`，可查看差异、脱敏导出和处理冲突 |
| `/bindgroup` | 在开启 Topics 的私密超级群内授权绑定，或 `/bindgroup unbind` 解绑；私聊发送可查看已授权数量 |
| `/run` | 立即提交当前 `/batch` 手动多文件批次 |
| `/cancel` | 取消当前待输入配置项或待提交批次 |
| `/sendfile` | `/sendfile <VPS 绝对文件路径>` 登记后台安全发送队列（不阻塞当前任务） |
| `/backup` | 管理 AES-256-GCM 加密配置备份：`/backup`（交互恢复面板）、`/backup create`、`/backup list` |

---

## 5. 高可靠底座能力

- **断电与断网恢复** 重启后继续处理未开始的队列。已经开始但结果不确定的任务会标记中断，等待机主核对并确认重试。已保存的结果在网络恢复后补发，极端情况下 Telegram 已接收但本机尚未记录回执，可能收到重复消息。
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

# 3. 打包并签名 Gateway Release
.venv/bin/python release-tools/release.py release --version 3.2.0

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

## 7. 安装与更新 v3.2.0

### 7.1 重新安装

1. 先确认没有正在执行的任务，备份现有配置和重要文件。换机时停掉旧机上使用同一 Bot 的服务，避免两个网关同时轮询。
2. 在部署中心生成新的一次性安装命令，由机主在目标 VPS 以 `root` 执行。安装链接含短期凭据，不要公开分享。覆盖安装会保留已有 SQLite 数据和会话，沿用旧工作区时请到 `/settings` 核对模型和推理强度。
3. 安装后在 Telegram 查看 `/status`、`/models` 和 `/diagnose`。如果中转站未提供默认模型，选择该站实际支持的模型。仅启用配置开关不会增加服务端能力。

### 7.2 后续更新

发布中心会保存带签名的版本清单、更新说明和配置模板。机主在 Telegram 打开 `/update`，核对可用版本再选择组件。显示「未验证」时，先用 `/diagnose` 检查连通性和发布公钥。组件更新完成后，按需使用 `/syncconfig` 查看并合并公共模板。同步会保留本机指定的中转站和配套目录。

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
