# Operate, upgrade and recover a Gateway

[简体中文](operations.zh-CN.md) · [All guides](README.md) · [Installation](../installer/README.md) · [Trust boundaries](architecture.md)

Run these commands on the Gateway host from a reviewed checkout of the version you are installing. Keep the checkout under administrator control. The [Deployment Center](center.md) has a separate database, service account and recovery procedure.

## Check the installation

```sh
sudo python3 -I installer/self_host.py check
sudo python3 -I installer/self_host.py mode
sudo systemctl status codex-tg.service --no-pager
```

`CODEX_TG_SELFTEST_OK` appears during installation. For everyday checks, look for a zero exit status, the expected version and execution mode. The check waits up to 90 seconds after a restart and verifies service identity, the database and the enabled engines. The default health listener is `127.0.0.1:17654`. Keep it private. In the owner's private chat, run `/status` and `/tasks`. These checks do not verify model access or credit. A task sent to an engine can use paid inference. Use the [maintenance sample](../examples/maintenance/README.md) for a small, verifiable first task.

## Change credentials on the host

Finish queued work and deliveries first. Back up the current configuration. On a managed 4.x install, use a private interactive terminal as the host administrator. The following example selects the official Codex API. Read the destination, type the engine name to confirm and enter the new key at the hidden prompt.

```sh
sudo systemctl stop codex-tg.service
D=/opt/codex-tg/current
sudo -u codex-tg -H "$D/.venv/bin/python" -IB -X utf8 "$D/codex_tg/updater/local_credentials.py" codex api --locale en
sudo systemctl start codex-tg.service
sudo python3 -I installer/self_host.py check
```

- Use `codex custom` to enter a compatible base URL and a key issued specifically for it. Do not put secrets in the URL. `codex login` switches to the service user's Codex login. Complete the [device sign-in](../installer/README.md) separately.
- `claude api` and `claude custom` require a separately installed and enabled Claude Code. Rebinding cannot install a CLI. Always keep provider credentials separate.
- A cancelled prompt leaves the binding unchanged. Restart and check the service even after cancellation. A new revision starts untested. Confirm the active provider before submitting work. The stored binding takes precedence over the initial provider settings in `/etc/codex-tg.env`.
- Old revisions, bootstrap files and earlier backups can still contain secrets. Rebinding cannot revoke a key. Revoke retired credentials with their issuer, review root-owned copies and protect backup retention. A key sent in Telegram may remain in chat history and on connected devices.

## Choose the right backup

| Purpose | What it covers | How to recover |
| --- | --- | --- |
| Undo a settings change | `/backup create` writes an AES-256-GCM format-1 `.ctgbackup` in `/opt/codex-tg/data/backups/`. It covers provider bindings, engine settings, instructions, authorized groups, workspace preferences, directory-session mappings and goals. | In the owner's private chat, use `/backup list`, open `/backup`, select the snapshot and confirm within two minutes. A pre-restore snapshot is made first. |
| Undo an installation change | The administrator's `/opt/codex-tg/backups/recovery-*` holds matching service state, managed files and data captured during the transition. Keep the referenced release and the manager. | Use the explicit host rollback below. A configuration restore cannot change the installed version. |
| Recover a host or project | Keep a separate encrypted copy of the project tree, service home, Gateway data, environment, trust keys, releases and administrative recovery records. Store the decryption keys separately. | Stop writes before copying SQLite and its sidecars. Rehearse with an isolated host and no live Bot, then bring up only one poller. |

Keep `/opt/codex-tg/data/backup.key` separate from exported snapshots. The key is required to open them. Managed chat snapshots exclude the root environment and live inbox key. They do not rewind task history, artifacts, project files or CLI session contents. A restore can bring back earlier credentials and group permissions. Recheck both before resuming. Snapshots from the old root installation and their keys stay in the protected migration backup. Do not copy old keys over the managed key.

New encrypted Gateway backups also preserve the template versions used for three-way merges. Restoring one replaces saved language, time zone and endpoint verification preferences with those in the backup. Older backups may lack the merge base. The restore drops any stale base for that engine, so review differences before the next template sync. Restoring settings does not rewind the live Telegram inbox cursor. Wait for tasks and deliveries to finish before requesting a restore.

## Upgrade from an older version

1. Record the working version, service identity, configured providers and enabled engines. Check `/tasks`, `/files` and `/syncconfig status`. Arrange a quiet window for the private chat and all Topics. Finish active tasks and pending deliveries. Review open batches and retain any files you still need. Secure an independent, restorable host backup. Allow space for another release and at least two copies of the data.
2. **Existing 2.4.x or 3.2.0 Gateway with a trusted Center**. Follow the [rendered migration procedure](../installer/README.md) using that Center's trusted key and reviewed `migrate-v3.sh`. The historical filename is retained. Raw repository scripts contain placeholders. Resolve custom database and upload paths, unrecognized policy settings and conflicting files before proceeding. The old `/update` command cannot perform the first 4.x migration. Avoid a second poller during cutover.
3. **Existing standalone 4.x Gateway**. Use a signed bundle as described below. Repeating `install` checks or reactivates the retained installation. It does not replace the running version.
4. After the switch, verify `codex-tg` as the service account, `workspace` mode, both private and Topic history, the requested engines and `/status`. Existing workspaces without saved preferences keep Simplified Chinese and `Asia/Shanghai`. Use `/language en` and `/timezone UTC` to change just the current workspace.

Older installations could run as root with unattended full access. The new account starts restricted. Review previous read-only and deny rules. Unknown or unbound credentials need fresh confirmation on the host. Personal root logins stay separate. Sign in as the service user if needed. Copy reviewed projects into `/var/lib/codex-tg/workspaces` with narrowly scoped permissions. A group Topic uses `topics/<chat_id>/<topic_id>` under that root. Use `/cd` to select the copy. Historical paths outside the boundary cannot run. Restoring an older configuration keeps the relocated workspace and its current permitted directory mappings. [Review full-access risks and revocation](../installer/README.md) before considering an exception.

### Check retained files and settings

- A nonstandard `CODEX_TG_DATABASE` or `CODEX_TG_UPLOAD_DIR` stops automatic migration. Back up the configured locations separately, including external volumes. Old tasks and batches can point to absolute filenames. Inventory those references and test a consistent migration on an isolated copy before changing the live installation. Editing the environment variable alone can strand attachments.
- The first move from a root service preserves the originals in a protected snapshot. It imports selected data and restrictions, including tighter Codex concurrency limits and recognized Claude language preferences. Personal commands, credentials of uncertain origin and the old template cache stay outside the new service home. Recheck `/models`, `/settings` and `/syncconfig status`. Resolve any initial template differences against your saved settings before authorizing a sync. Later managed configuration backups include the merge base.
- When a backup refers to a project outside the allowed root, restoration keeps the live directory, active engine and current session mappings. Model and effort settings are restored for their respective engines when present. Review the current project before submitting work.

## Apply a signed release

For a standalone installation, place the signed `latest.json`, `latest.json.sig` and named `.tar.gz` together under `/root/release`. Authenticate the public key independently. The first successful upgrade pins it locally. A checksum alone cannot authenticate the publisher. The installer needs access to packages for the new environment.

```sh
sudo python3 -I installer/self_host.py upgrade --manifest /root/release/latest.json --public-key /root/trusted-release.pem
sudo python3 -I installer/self_host.py check
```

For a signed Center installation, check `/update check`, then request `/update normal` in private chat and confirm once. An acknowledgement only means the request was accepted. Verify the result and running version. If the connection drops, inspect the corresponding unit before trying again.

```sh
sudo systemctl status codex-tg-update@normal.service --no-pager
sudo journalctl -u codex-tg-update@normal.service -n 60 --no-pager
```

If the request never started and no update is in progress, the administrator can run `sudo systemctl start codex-tg-update@normal.service`. The local request socket exists only for signed Center updates. See [update modes](telegram.md) for individual components. `all` runs independent steps. Check each installed version after a partial failure. `/syncconfig` merges signed templates with a separate trust key. It does not install software.

## Roll back or recover an interruption

If activation fails, inspect the automatic recovery result before requesting another rollback. Record the current version, the recovery path and the prior service privileges. Preserve the live state separately. `PENDING_RECOVERY` means an interrupted transaction needs resolution. Keep `/opt/codex-tg/pending.json`, the associated manager, release and snapshot together. Do not edit the inventory or switch the `current` symlink by hand.

```sh
sudo python3 -I installer/self_host.py rollback --accept-rollback
```

**Rollback replaces live data with the matching snapshot and may reactivate a legacy root service.** Review the impact first. A missing or changed snapshot file or inconsistent SQLite backup must stop recovery. Correct the underlying problem, retain the original receipt and retry. If initial setup failed with only `failed-install.json`, correct the cause and rerun `install`. Use the restored version's own health check. A managed 4.x rollback preserves a later revocation of full access. Never start an old binary against a newer schema. Rollback cannot undo project edits, external operations, billing or personal logins.

During a managed switch the new Gateway may pass its local probe with `activation_pending` set to `true`. It waits for the host to remove `pending.json` before it polls Telegram, runs queued work or delivers files. Never remove this marker manually. Resume normal use only after the operation finishes, the expected version and account are active, `activation_pending` is `false` on 4.x and `/status` responds.

If a manual rollback itself was interrupted, recovery first restores the state **before that rollback**. You may still be on 4.x. Check the version and whether the service is enabled and running. A snapshot of a stopped service can restore a stopped service. Decide whether another rollback is appropriate only after these checks.

## Troubleshoot common symptoms

| Symptom | Safe next step |
| --- | --- |
| `BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION` | The installed Bot and the new claim differ, or the old identity cannot be verified. Keep the existing service and inbox intact. Check the original environment against its protected backup locally. Use a rotated token for that same Bot or give a different Bot a separate installation. Never post tokens or erase the inbox to get past this check. |
| No reply or `409` | Confirm the dedicated Bot, owner and private chat. Check for another poller or webhook. Use the [separate verification and takeover steps](../installer/README.md). Never remove a webhook automatically. |
| `401`, `403` or unknown model | Check the selected engine, service-user login and exact provider. Refresh `/models` or enter a known model ID. A successful discovery request does not prove inference is authorized. |
| Interrupted task or missing file | Inspect `/tasks` and the project first. `/retry` can repeat side effects. A failed file delivery can be retried via `/files` without rerunning the task. |
| `429`, network timeout or busy database | Wait for the indicated delay. Check connectivity, free space, permissions, WAL files and duplicate processes. Keep the database and sidecars together. Avoid deleting the inbox or database. |
| Unknown signing key or invalid digest | Keep the current installation. Verify the source and key through an independent channel. Obtain a complete matching bundle. Never disable verification. |
| Service starts but an engine refuses a task | Inspect `/diagnose` and the local journal. Check directory ownership, the service user's login and sandbox support. Keep restrictions enabled while diagnosing. |

Review `sudo journalctl -u codex-tg.service -n 80 --no-pager` locally. Before sharing diagnostics remove tokens, one-time links, hostnames, user IDs, file paths, prompts and project contents. Follow the [security reporting guide](../SECURITY.md) for sensitive issues.

## Uninstall while retaining data

```sh
sudo python3 -I installer/self_host.py uninstall
```

This stops and disables the Gateway and removes its managed units and wrappers. It retains the account, releases, environment, data, credentials, backups and projects. Rerun `install` to reactivate the retained owner and version in workspace mode. Before retiring the host, revoke Bot and provider credentials and handle retained data under your retention policy.
