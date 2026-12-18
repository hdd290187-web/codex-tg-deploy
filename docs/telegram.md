# Telegram quick reference

[简体中文](telegram.zh-CN.md) · [Install and bind a Bot](../installer/README.md) · [Contribute](../CONTRIBUTING.md)

[Access](#access-and-preferences) · [Sessions](#projects-and-sessions) · [Tasks](#tasks-and-queues) · [Files](#uploads-and-results) · [Maintenance](#maintenance-in-private-chat) · [Troubleshooting](#troubleshooting) · [Old commands](#older-commands)

**4.0.0 candidate · unreleased.** Already connected? Check `/status` and `/cd`, send a task in plain text, then open `/tasks` for the result and `/files` for attachments. Real tasks can send project content to the provider and incur charges.

For a local exercise without Telegram or a model account, run `python scripts/demo.py` from the repository root after installing `requirements-center.lock`. Open the loopback URL it prints. The demo simulates the Bot and engine, runs the sample tests locally and stops when you choose **Stop demo** or press Ctrl+C.

## Try one task in a private chat

Use the owner account and a dedicated Bot already bound to the Gateway. Place a disposable copy of [the maintenance example](../examples/maintenance) under the configured workspace root. The examples below assume the default root and a copy named `maintenance`.

1. Send `/start`, then `/status`. Check the engine, execution mode and directory. Choose **Switch engine** in `/settings` and select a configured Codex engine. Use `/cd /var/lib/codex-tg/workspaces/maintenance` and check `/cd` again.
2. Send the following as **one ordinary message**. Use trusted code. A prompt alone cannot enforce read-only access.

   > Run `python3 -I -B checks.py` and report the exit code and failing test. If you cannot run the tests, explain what blocked them. Explain the cause without changing the source. Save a short report without paths or secrets as report.txt in this directory.

3. Watch the progress card. Open `/tasks`, then select the task. On the unchanged sample, `test_blank_fields` fails and the test process exits with code `1`. A completed task can correctly report a failing test. Verify the result locally in the copy.
4. Check `/files`. If the agent wrote the report without sending it, inspect it on the host first, then send `/sendfile /var/lib/codex-tg/workspaces/maintenance/report.txt`. Check the actual attachment in this chat.

**★** marks the 15 commands in Telegram’s command menu. Type the others directly. Send each command separately. Replace `<…>` with your value and leave out the brackets. The menu uses English descriptions by default and Chinese for Telegram’s `zh` language scope.

Use `/status` or `/status@YourBot`, replacing `YourBot` with this bot's username. Matching ignores case. The Gateway ignores commands addressed to other bots, including `/bindgroup@OtherBot` and commands in file captions. Until the Gateway knows its own username, it ignores all addressed commands. In a multi-bot group, check the username before sending a command. Use the owner's private chat if unsure.

## Access and preferences

| Command | What to send or check |
| --- | --- |
| `/start` | Show the running version and help. During installation, use the exact one-time `/start …` challenge in the private chat. An ordinary `/start` cannot claim a running Gateway. |
| `/help` ★ | Show the same command guide, including commands outside the menu. |
| `/status` ★ | Check the workspace, directory, execution mode, engine, model, session, running task, queue, goal and reported usage. The owner’s private chat also shows credential status, instructions, network and update information. |
| `/language` | View preferences or send `/language en`, `/language zh-CN` or `/language zh`. This changes Gateway messages independently of the Telegram menu and Web interface. User text and model replies keep their original language. |
| `/timezone` | View preferences or use `/timezone UTC`, `/timezone Asia/Shanghai`, `/timezone Europe/London` or `/timezone UTC+05:30`. Use a supported IANA zone for daylight saving. Fixed offsets take `UTC±HH:MM` up to ±14 hours. If zone data is missing, use UTC or a fixed offset. Explicit UTC labels still mean UTC. |
| `/bindgroup` | In private, check the number of linked groups. In a trusted group or supergroup, authorize the **whole group**, including any topics. Send `/bindgroup unbind` there to revoke access for the whole group. You can also review and remove groups in your private chat under **Settings → Groups**. |

**Check who can read the group before binding.** The Gateway accepts both public and private groups. Topics are optional. Group members may see messages, server paths, task previews, results and files. Use a private chat for sensitive work.

Only the configured owner (`ALLOWED_USER_ID`) can issue commands or press buttons. A private chat must also match `ALLOWED_CHAT_ID`. In an unbound group only the owner’s `/bindgroup` command can start binding. With Telegram privacy mode, ordinary group messages may not reach the bot. Try `/status@YourBot` after binding.

Language and time zone persist per private chat or shared Topic. Saved preferences take priority. The host can set initial private-chat defaults with `CODEX_TG_BOT_LANGUAGE` and `CODEX_TG_TIMEZONE`. Otherwise a new workspace uses the first sender’s client language (`zh` variants use Simplified Chinese, otherwise English) and UTC. On first migration, existing workspaces without preferences get `zh-CN` and `Asia/Shanghai`. Changing directory does not reset these choices.

## Projects and sessions

| Command | What to send or check |
| --- | --- |
| `/cd` ★ | Check the current directory and any running task’s directory. `/cd <path>` selects an existing accessible directory. Use an absolute path or one relative to the current directory. A running task keeps its original directory. |
| `/settings` ★ | Choose **Switch engine**, **Models**, **Effort / Plan**, or language and time zone. In private you can also manage **Credentials**, **Instructions** and **Groups**. Global instructions accept text or a UTF-8 `.txt` file up to 128 KiB. |
| `/models` ★ | Browse the current engine’s catalog, refresh it or choose **Custom model** and enter a model ID. Discovery can contact the configured endpoint without requesting inference. Unknown capabilities are unverified. With CLI login enter the model ID manually. |
| `/new` ★ | Start a fresh session for the current engine and directory once this workspace has no running or queued tasks. Project files stay in place. |
| `/sessions` ★ | Browse eligible sessions by page and select one when idle. Check the engine, directory and workspace if a session is missing. A filtered page can be empty. |
| `/context` ★ | Refresh reported token usage, remaining capacity when known and the last five successful compactions for this workspace and engine. |
| `/compact` | Request context compaction. A busy engine can defer it. Codex can compact natively. Headless Claude Code reports automatic management or lack of manual support. |

### Directory boundaries

In `workspace` mode the private chat can select directories under `CODEX_TG_WORKSPACE_ROOT` (default `/var/lib/codex-tg/workspaces`). Each group Topic is limited to `topics/<chat_id>/<topic_id>` under that root. Messages without a thread ID use topic `0` in the group. The owner’s private chat can also reach Topic directories under that root. It remembers sessions by engine and directory. Each Topic keeps its own bindings, settings, tasks and queue. Switching directories can restore a session but does not create a separate queue. These workspaces share a service account. Treat the owner and host as trusted. Only a host administrator can opt into `full`, which removes workspace restrictions.

### Credentials and cost

Codex alone is enough. CLI login uses the service account’s sign-in on the host and the terms of that account. A `LOGIN` label cannot verify the sign-in. API mode uses the selected provider’s key and billing. Claude Code is optional and needs its own installation and credentials. Switching engines keeps separate sessions, models and effort settings. In restricted mode Claude’s tool list excludes the shell. If a test cannot run, check the engine and run it locally.

Prefer entering keys on the host. In a private chat, open `/settings` → **Credentials**. Choose the official API for the intended engine, **Change key** for an existing endpoint or **Set up** for a custom HTTPS base URL without credentials, query or fragment. The Gateway rejects the old key when switching destinations. The selected provider can receive your key, prompts and files. Saving credentials does not test inference. API inference tests require a separate confirmation within two minutes and may cost money. Check CLI login on the host. Even if a message is deleted, notifications or other devices may retain copies. Revoke any exposed key at its source.

## Tasks and queues

| Command | What to send or check |
| --- | --- |
| `/tasks` ★ | Open up to eight recent tasks. `/tasks 42` and `/tasks #42` show details, errors or a result summary and file status. Use the ID from this list (up to 18 ASCII digits). Queue positions and session-local numbers can differ. |
| `/queue` ★ | Inspect up to ten waiting tasks in this workspace. The clear button asks for confirmation. Sending `/queue clear` immediately cancels queued tasks and leaves the running task alone. |
| `/steer` | Send `/steer <instruction>` or reply to the active progress card in the same workspace. If live steering is unavailable, review **Add to queue** or **Stop and rerun** if offered. Rerunning can repeat side effects. |
| `/stop` ★ | Request interruption of the running task. Wait for its final state. Queued work can still start and changes already made remain. |
| `/retry` | For `ERROR` or `INTERRUPTED`, use `/retry 42`, `/retry #42` or the retry button in task details. Return to the original workspace, directory and engine. Check previous changes, attachments and current model before confirming. A repeated retry of the same original ID reuses its retry task. |
| `/goal` ★ | View the active or paused goal. `/goal <objective>` starts longer work. `/goal pause` pauses it. Sending `/goal clear` immediately clears it and stops an active goal run. The clear button asks first. |

For either engine, try `/goal Review the parser and summarize edge cases --max-turns 3 --token-budget 12000 --max-runtime-seconds 300`. Each flag is optional. Use positive integers for turns, tokens and seconds. You can also use an equals sign, as in `--max-turns=3`.

**Set spending limits with your provider.** The progress card shows reported usage, which can lag behind actual charges.

- **Codex** rejects `--max-budget-usd` before queuing a goal. Older queued goals and retries with this option are blocked before execution as well. Review any previous work and your spending limits before starting a new `/goal` without this option.
- **Claude only.** With Claude selected, try `/goal Review the parser and summarize edge cases --max-turns 3 --max-budget-usd 1.50`. The equivalent option `--max-budget-usd=1.50` also works. Use a positive finite USD amount. Claude checks reported costs between turns. A turn can take the total above the requested budget.

Ordinary messages usually queue behind running work. Separate Topics can run concurrently within host limits. Use **Details** on the active card for progress. Review pending decisions in the originating chat. If a card stops updating or the connection times out, check `/tasks` before submitting again. Retrying work can incur new charges.

## Uploads and results

| Command | What to send or check |
| --- | --- |
| `/batch` | Start a manual batch, then send files, captions and instructions as separate messages in this workspace. Each batch accepts up to 40 messages. Review the received and failed counts. |
| `/run` | Submit the latest open batch after downloads finish. If a download failed, resolve the problem and use `/run` to retry it. Send instructions as a separate message before `/run`. |
| `/cancel` | Cancel pending settings input first, otherwise discard the latest open batch. If both are pending, check the reply before sending it again. Use a confirmation card’s own cancel button for that action. |
| `/files` ★ | Inspect up to eight recent outgoing files and resend when needed. Wait for `READY` or `SENDING` to settle. For `UNKNOWN`, check the chat before confirming a resend to avoid duplicates. A delivery failure alone does not require rerunning the task. |
| `/sendfile` | `/sendfile <absolute-server-path>` queues one existing file for background delivery to this chat or Topic. In `workspace` mode it must be inside the current directory tree. Use a regular file with a supported extension, no links or `..`, and no secrets. |

Outside a manual batch, documents, photos, videos and audio can start automatic batches. Albums and bursts submit after downloads finish and about three quiet seconds. A late album item can open a separate manual batch. The default Gateway upload limit is 20 MiB per file. Outgoing files above 48,000,000 bytes are split, with a 2 GiB per-file ceiling. Other transport limits may apply. Review content yourself before sharing, including archive contents.

## Maintenance in private chat

Use the owner’s private chat for all four commands.

| Command | What to send or check |
| --- | --- |
| `/diagnose` ★ | Run background checks on storage, memory, SQLite/WAL, services, engine configuration, Telegram and configured signed sources. This can use the network without model inference. Review the proposed directory permission repair before confirming it. |
| `/backup` | `/backup create` saves an encrypted configuration snapshot. `/backup list` lists up to ten. Open `/backup` to choose from the five most recent and confirm a restore. The Gateway saves a pre-restore snapshot first. |
| `/syncconfig` | Open the template panel. `/syncconfig status` reports local edits and conflicts. `/syncconfig export` sends redacted files. `/syncconfig run` merges signed templates with local changes using the saved base. With conflicts, review the paths before choosing. `/syncconfig local` or `/syncconfig template` applies that preference to all conflicts in the new merge. |
| `/update` ★ | `/update` and `/update check` preview local and verified versions and available release notes. With a release source, request a mode below and confirm it. Without one, follow the manual host instructions in the [installation guide](../installer/README.md). |

- Wait for tasks, queues, deliveries and updates across the Gateway to settle before restoring, merging or updating. Retry, restore and update confirmations expire after two minutes. Reopen the original action if a button expires or the target changes.
- Snapshots use AES-256-GCM and can restore credentials, group bindings, workspace settings and goals. Protect `backup.key` separately. Back up project files, task history, artifacts, CLI sessions and the administrator’s environment separately. Review restored permissions and bindings before resuming.
- Without a template source, status and export remain available. Treat exports as private. A template merge needs a trusted template key. A release update uses a separate release key. If verification fails, keep the working installation and check the source and trusted key on the host.
- `/update normal` and `/update gateway` target the Gateway. `/update force` permits a same-version reinstall, with signature and downgrade checks intact. `/update codex` targets the SDK and CLI. `/update claude` targets enabled Claude Code. `/update all` runs Gateway, Codex and enabled Claude in order. Each step rolls back independently, so check every version after a failure. Verify `/status`, `/update check` and local health after the service returns.

## Troubleshooting

- **No reply.** Check the owner and private chat IDs, group binding and topic. Verify that only one poller uses the Bot. An existing webhook needs an explicit takeover decision on the host. Do not remove it just to test connectivity.
- **Messages go to the wrong place.** A pending settings prompt takes priority. While editing instructions, even a slash command can become global instruction text. Use `/cancel` to exit before sending a task. If a batch is open, submit or discard it separately.
- **Wrong directory or missing session.** Use `/cd` to select a permitted copy after migration. Check `/settings` and `/sessions`. A previous `/retry` requires the original directory and engine. If that directory is now outside the workspace, review earlier changes first. Start a new task in the permitted copy and reattach needed files only if this is safe. Keep the workspace restriction enabled.
- **Authentication, limits or a stale model list.** For 401/403 check the host login or the endpoint’s key and model access. For 429 wait for the indicated interval. Refresh `/models` after changing engine or endpoint. Use `/diagnose` before considering a billable test.

## Older commands

The router rejects these v1/v2 aliases. Use the current commands or panels below.

- **Navigation** — `/pwd` → `/cd`, `/resume` → `/sessions`, `/version` → `/status`.
- **Queue** — `/clearqueue` → `/queue clear` (immediate). Use the button in `/queue` to review first.
- **Engine settings** — `/model` → `/models`. For `/engine`, `/reasoning`, `/planreasoning`, `/endpoint` or `/codexprompt`, open `/settings`.
- **Configuration** — `/configstatus` → `/syncconfig status`, `/configexport` → `/syncconfig export`, `/restore` → `/backup`.
- **Updates** — `/updatecodex` → `/update codex`, `/updateclaude` → `/update claude`.
- **Diagnostics** — For `/log` or `/inbox`, start with `/tasks` and `/diagnose`. Inspect raw logs and the inbox only on the host.
