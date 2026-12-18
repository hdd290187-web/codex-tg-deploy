# Architecture, credentials and permissions

[简体中文](architecture.zh-CN.md) · [Documentation](README.md) · [Installation](../installer/README.md) · [Operations](operations.md)

## Where a task goes

```mermaid
flowchart LR
  Owner[Bound Telegram account] <--> Bot[Telegram Bot API]
  subgraph Host[Your Linux host]
    Gateway[Gateway as codex-tg] --> Queue[(Encrypted inbox and SQLite task queue)]
    Queue --> Worker[Worker per chat or topic]
    Worker --> Engine[Codex app-server or Claude Code]
    Engine <--> Project[Selected working directory]
    Engine --> Files[File checks and private copy]
    Worker --> Gateway
    Files --> Gateway
    Updater[Administrator or signed updater] --> Gateway
  end
  Gateway <-->|Outbound long polling and replies| Bot
  Engine <-->|Selected credentials| Provider[Your model provider]
  Center[Optional Deployment Center] -. Signed releases .-> Updater
  Center -. Signed templates .-> Gateway
```

A single Gateway needs outbound connectivity to Telegram and the configured provider. Keep the health endpoint on loopback. No public webhook, Web account or deployment server is required for a standalone installation. The optional [Deployment Center](center.md) serves installers, receives deployment progress and publishes signed files. A running Gateway continues to handle tasks if that Center goes offline.

**Treat Telegram, the service host and the provider as separate trust decisions.** The bot sees messages and uploads. The provider can receive prompts, code, tool output and attachments. Group members can see messages and downloaded files. Review provider terms and project policy before sending any private code. Local redaction is a safeguard with limits. It cannot recall a message or remove data already sent to a provider.

## Select an engine

| Choice | Initial setup | What it authorizes |
| --- | --- | --- |
| Codex CLI login | `install` then `codex-tg-codex login --device-auth` as `codex-tg` | The service account's own Codex sign-in. Availability and usage depend on your account, plan and organizational policies. |
| Codex API | `install --auth api`, enter the key at the hidden prompt | The official OpenAI API at `https://api.openai.com/v1`. API usage is billed separately from a ChatGPT subscription. |
| Compatible service | `install --auth api --config /root/gateway.json` with its URL and dedicated key | Trust this service with requests and files. Codex requires a compatible Responses API. Confirm model names and fees directly. |
| Claude Code | Supply the reviewed CLI, independent SHA-256 and separate credentials as described in the [installer](../installer/README.md) | Uses Anthropic's API by default or your explicitly configured compatible endpoint. Installing Codex does not require Claude. |

Use only one authentication method per engine. The Gateway does not copy a login from root or infer the destination of an old, unbound secret. Use the local [credential procedure](operations.md) to replace a key or switch providers. Keep CLI sign-in data in the service home. Never paste an authorization link, code or key into a group. Even a deleted Telegram message can persist on other devices.

A service health check verifies local readiness. `/models` can request the selected provider's catalog. **A model probe performs inference and can cost money.** Review its confirmation separately. With CLI login, verify account state on the machine. A model name, catalog result or saved key does not prove that a model is available to your account.

[Codex authentication](https://developers.openai.com/codex/auth/) · [Codex permissions](https://developers.openai.com/codex/permissions/) · [Codex app-server](https://developers.openai.com/codex/app-server/) · [Claude Code permissions](https://code.claude.com/docs/en/permissions) · [Telegram Bot API](https://core.telegram.org/bots/api)

## Access model

- The bound Telegram user ID must match. Direct messages must also match the configured private chat. `/bindgroup` authorizes a whole group for the owner. Other members do not gain agent control. Revoke access from the owner's private settings. Group topics keep separate language settings, sessions, task IDs and queues. The default directory for a new Topic is `workspaces/topics/<chat-id>/<topic-id>` under the service home. Topic `0` is the group without a thread ID.
- A private chat can select directories under the configured root. A group task is restricted to its Topic tree. A running task retains the directory, engine and credential revision admitted with it. Old buttons and retry confirmations are checked against their original owner, message or workspace. Cross-topic replies cannot steer another job.
- `workspace` is the installation default. The Gateway validates directories, queued jobs, file paths and restores. Codex requests workspace-limited execution or preserves read-only settings. Workspace shell networking is disabled. Claude uses noninteractive permission checks with restricted file tools and no general shell in this mode. It may be unable to run a test suite. An unsupported permission setting must stop execution. A request in plain text cannot grant full access.
- The systemd service runs without root or Linux capabilities. Its writable locations include its service home, Gateway data and logs. `full` lifts engine workspace restrictions for the entire service, including future chats and queued work. It can expose credentials and unrelated files available to that Unix account. Only the local machine administrator can enable or revoke it. Review [local mode controls](../installer/README.md) while idle.
- **Use a dedicated machine and reviewed projects.** Working-directory checks and engine write restrictions do not promise that every other readable file is hidden. The engines share one Unix account. Do not use multiple Topics to isolate untrusted tenants. Keep separate systems for separate trust domains. Treat prompts, uploaded archives, project instructions, build scripts and tool output as untrusted input.

## Storage and retention

| Data | Storage and lifetime |
| --- | --- |
| Host environment | `/etc/codex-tg.env`, root only. systemd passes selected configuration to the service. API setup can leave an initial key in this file. Treat it as plaintext. |
| Active credentials | `/opt/codex-tg/data/credentials.json`, service-owned, mode `0600`. Tasks hold opaque revision references. Restrict access to previous revisions and backups too. |
| Incoming updates | The inbox in `gateway.db` uses AES-256-GCM with a local `inbox.key`. Completed payloads are cleared. Uncertain actions require review. |
| Tasks and files | SQLite stores task text, status, results and settings. Uploads, file copies, agent session files and project changes also persist on disk. This is **not** full-disk encryption. Use OS-level protection. |
| Configuration snapshots | Encrypted `.ctgbackup` files and `backup.key` are separate from the administrator's full recovery snapshots. See [what a restore changes](operations.md). |
| Center | Its own SQLite database holds records, sessions, templates and short-lived encrypted claims. A claim can be redeemed once. Keep the server key, token pepper, public keys and backups separate from the Web client. |

The Center login uses an Argon2id password hash, session cookies and CSRF checks. Use HTTPS for remote access. A one-time install command is a short-lived secret. Do not copy it into a ticket, analytics system or shared terminal. An installer can run with root privileges. Read the downloaded script and verify its origin and pinned public key independently. Signatures establish the signer and integrity of bytes, not the safety of code.

## Configuration reference

Inspect [Gateway configuration](../gateway/codex_tg/config.py), [template defaults](../gateway/codex_tg/config_defaults.py) and [service policy](../gateway/systemd/codex-tg.service) together. Never `source` a downloaded environment file.

| Key or path | Meaning |
| --- | --- |
| `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_ID`, `ALLOWED_CHAT_ID` | Dedicated Bot and owner binding, set during installation |
| `CODEX_TG_AUTH`, `CODEX_TG_BASE_URL`, `CODEX_TG_API_KEY` | Initial Codex binding. `login` cannot be combined with a base URL or API key. The stored credential revision takes precedence after initialization. |
| `CODEX_TG_ENABLE_CLAUDE`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` | Optional Claude connection. Choose one credential type and a matching destination. |
| `CODEX_TG_MODEL`, `CODEX_TG_REASONING_EFFORT`, `CODEX_TG_PLAN_REASONING_EFFORT` | Defaults for new workspaces. `default` delegates the model choice to Codex. No guessed context window. |
| `CODEX_TG_BOT_LANGUAGE`, `CODEX_TG_TIMEZONE` | Initial private chat settings. Use `/language` and `/timezone` to persist workspace-specific changes. |
| `CODEX_TG_MAX_UPLOAD_BYTES`, `CODEX_TG_UPLOAD_RETENTION_DAYS` | Defaults of 20 MiB per incoming file and seven days for expired, unreferenced uploads. Other data follows separate retention rules. |
| `CODEX_TG_RELEASE_BASE_URL` and release/config public keys | Optional signed update and template source. Release and template signatures are independent. Trust each key separately. |
| `CODEX_TG_HEALTH_PORT` | Default `17654` on loopback. Use the installer for a different port. |

For defaults, engine setup and explicit full-access changes, use the host tools. For signed templates, start with `/syncconfig status` and review any three-way merge conflicts. Do not put keys, cookies, private instructions or endpoint secrets into a shared template.
