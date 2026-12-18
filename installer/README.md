# Install one Gateway from source

[简体中文](README.zh-CN.md) · [Installation matrix](../tests/installer_matrix/README.md)

Use a dedicated Linux machine with systemd and an administrator you trust. The 4.0.0 candidate runs Codex by default. A single machine needs no Deployment Center, release server or signing key to get started.

## First installation

1. Review the checkout and its pinned `gateway/requirements.lock`. Run the commands from the repository root. Keep the checkout, Python interpreter and their parent directories out of reach of the service account and other untrusted users. The installer executes this local code as root. It installs exact package versions from PyPI over TLS, using binary wheels only. A source checkout has no release signature.
2. Use Ubuntu 22.04 or 24.04, Debian 12 or 13, x86_64 or arm64, and Python 3.10 or newer. The commands below use `sudo` for administration and to run the login helper as `codex-tg`. Install `sudo` first if needed. If packages are missing, install `ca-certificates git openssl python3 python3-venv passwd util-linux` with the host package manager. The preflight checks the platform, dependencies, systemd, directory ownership, account conflicts and loopback port. It makes no network requests or system changes.

```sh
python3 -I installer/self_host.py preflight
```

On some hosts, including Ubuntu 24.04, AppArmor can restrict user namespaces. A preflight notice means you should [verify a workspace tool call in a disposable guest](../docs/offline-flow.md) before using the host for real work. A successful text turn alone does not verify command execution. Keep AppArmor and the workspace sandbox enabled. If commands are denied, try another dedicated host with compatible isolation.

3. In Telegram, create a **dedicated** Bot with `@BotFather` using `/newbot`. Keep the token out of shell arguments, chat, screenshots and logs. Start installation in a private terminal. Paste the token at the hidden prompt. Send the exact one-time `/start …` command to that Bot in a private chat within 120 seconds. Anyone who obtains the challenge can try to bind first. Use only one poller for this Bot.

Choose a login method **before** running the first install. The command below uses Codex CLI sign-in. For an official API key, append `--auth api` and use the hidden prompt. An existing installation keeps its settings. Use [local rebinding](../docs/operations.md) to change them. When you complete the challenge, the Gateway starts with the next message. Messages up to and including the challenge are consumed without execution. Installation with a preselected `owner_id` stops if the Bot has pending updates or its queue state is unknown. In that case, choose a fresh Bot or remove `owner_id` and use the private challenge.

```sh
sudo python3 -I installer/self_host.py install
```

4. The default `--auth login` selects Codex CLI login. Sign in as the dedicated service user, complete the device flow yourself, and restart. Never copy a personal or root login into the service. Review which account and billing plan you are authorizing.

```sh
sudo -u codex-tg -H /usr/local/bin/codex-tg-codex login --device-auth
sudo -u codex-tg -H /usr/local/bin/codex-tg-codex login status
sudo systemctl restart codex-tg.service
sudo python3 -I installer/self_host.py check
```

The installer checks Bot identity, engine configuration, SQLite, service identity and the enabled engines on `/health` without model inference. `CODEX_TG_SELFTEST_OK` and a healthy version confirm local readiness. They do not prove a subscription, remaining credit or a successful model request. Send `/status` in the private chat. After sign-in, try “List the top-level files in this workspace. Do not modify anything.” Look for the final reply and verify the files locally. **Model requests may incur charges.** Repeating `install` checks the existing service and leaves its settings intact.

On Ubuntu 24.04, a fresh restricted VM denied the Codex tool call. The same check passed on a second isolated VM after loading Ubuntu’s packaged `bwrap-userns-restrict` profile with `bubblewrap` and `apparmor-profiles`. The global restriction remained enabled. The [offline test](../docs/offline-flow.md) documents the temporary test setup. Have a host administrator review the impact on other applications before changing any system profile. The installer does not change AppArmor.

### Existing webhook

`verify-bot` checks `getMe` and `getWebhookInfo`. If a webhook is present, installation and Gateway startup stop. To transfer the Bot deliberately, first stop its old consumer. Replace `your_bot` with the exact username reported locally, without `@`. Takeover disconnects the webhook and requests retention of pending updates. Then rerun `install`.

```sh
sudo python3 -I installer/self_host.py verify-bot
sudo python3 -I installer/self_host.py takeover --confirm-bot your_bot
```

### API keys, a second engine and language

For a fresh install, choose `install --auth api` to enter an API key for `https://api.openai.com/v1`. `api_key` is also accepted. A custom provider receives your prompts, files and key. Supply its URL and its own key together. Never reuse a provider's key on another endpoint.

For unattended setup, prepare an absolute, root-owned, private regular JSON file with mode `0600`. Use a protected directory such as `/root`. Include only the fields you need. Replace every placeholder. `owner_id` pins a **verified numeric private Telegram user ID** and bypasses the interactive challenge. Omit it for interactive binding. Omit `base_url` for the official provider, or omit both `base_url` and `api_key` for CLI login.

```json
{
  "telegram_bot_token": "<dedicated Bot token>",
  "owner_id": 123456789,
  "base_url": "https://provider.example.invalid/v1",
  "api_key": "<key for this provider only>"
}
```

Use **one** command matching your file. For an API key, use

```sh
sudo python3 -I installer/self_host.py install --auth api --config /root/gateway.json
```

For CLI login, omit the Codex key and URL from the file, then use

```sh
sudo python3 -I installer/self_host.py install --auth login --config /root/gateway.json
```

To include Claude, add `--claude-bin /root/claude --claude-sha256 <trusted-64-hex-digest>` to the install command. Verify the digest independently. Set `claude_api_key` and optionally `claude_base_url` in the private JSON. Its default is `https://api.anthropic.com`. A compatible CLI is required. An unavailable engine never causes an automatic switch to full permissions. Remove temporary secret files securely after a successful installation.

`--locale en|zh-CN` sets terminal messages only. Leave `--bot-language` unset to follow the first Telegram client's language, falling back to English. Use `--bot-language en` or `--bot-language zh-CN` to set the initial Bot preference. `CODEX_TG_BOT_LANGUAGE` carries this explicit choice. New installations use UTC. Existing conversation preferences stay in SQLite. Older Chinese installations retain Chinese and `Asia/Shanghai` unless previously set otherwise. Use `--port 17655` on both preflight and initial install if port 17654 is taken.

## Access and storage

| Scope | Location and owner |
| --- | --- |
| Program, venv and active release | root owns `/opt/codex-tg/releases` and `/opt/codex-tg/current` |
| Service configuration | root owns `/etc/codex-tg.env` with mode `0600`, units and `/usr/local/bin/codex-tg-*` |
| Login and projects | `codex-tg` owns `/var/lib/codex-tg`, `.codex` and `workspaces` under that home |
| SQLite, uploads, credential revisions, logs | `codex-tg` owns `/opt/codex-tg/data` and `/opt/codex-tg/logs` |
| Offline recovery snapshots | root only, under `/opt/codex-tg/backups/recovery-*` |

systemd supplies the Bot token and configured credentials to the Gateway. Treat the service account, its files and its environment as sensitive. The root environment file and the service's versioned credentials are plaintext protected by OS permissions. Keep recovery snapshots private and encrypt any external copies. Service-level configuration backups cannot change the root environment. Back up project files and CLI login data separately.

`CODEX_TG_EXECUTION_MODE=workspace` restricts project selection to `CODEX_TG_WORKSPACE_ROOT=/var/lib/codex-tg/workspaces`. Place reviewed projects there under the service account. A legacy working directory outside this tree remains in history. Select a permitted directory before resuming work. Templates and Telegram commands cannot grant full access.

Only a local administrator can enable `full`. This removes engine workspace restrictions and can expose service credentials and other files reachable by `codex-tg`. The service still runs without root or capabilities under the systemd filesystem restrictions. Migration and checking history do not require full access.

Inspect the current mode:

```sh
sudo python3 -I installer/self_host.py mode
```

Enable full access only when explicitly needed:

```sh
sudo python3 -I installer/self_host.py mode full --accept-full-access
```

Revoke full access and return to workspace mode:

```sh
sudo python3 -I installer/self_host.py mode workspace
```

Enabling full access or uninstalling while a turn, delivery or maintenance action is running can return `GATEWAY_BUSY`. Before granting access, pause new submissions, drain the inbox and finish or cancel queued work, active goals and open uploads. The manager stops the service and has its unprivileged account check the local queue. `PENDING_GATEWAY_WORK` or `QUEUE_CHECK_FAILED` leaves workspace mode in place. The check cannot see messages still held by Telegram. Revoking full access takes effect via a restart and can interrupt running work. Check the side effects before retrying.

## Signed upgrades and migration

For the local source path, obtain the signed manifest, matching `.json.sig` and named `.tar.gz` together. Verify the Ed25519 public key through a separate trusted channel. Place the key under a root-controlled directory. The first successful upgrade pins it in `/etc/codex-tg-release.pub`. Later upgrades use the existing pin. Use a reviewed checkout to run the following example with your actual files. A local bundle still requires access to PyPI for pinned dependencies.

```sh
sudo python3 -I installer/self_host.py upgrade --manifest /root/release/latest.json --public-key /root/trusted-release.pem
sudo python3 -I installer/self_host.py check
```

For multiple machines, use your trusted Deployment Center. Save its generated one-time installer locally with private permissions. Review its contents, digest and embedded key before running `sudo bash /root/install.sh`. The script honors the claimed authentication mode. Explicit `--auth login` or `--auth api` must agree with the credentials. `--with-claude` and `--codex-only` select engines. A claim is single-use. Request a new one after a failed claim. Never post the script, token or URL. The raw repository shell files contain placeholders.

For an existing 2.4.x or 3.2.0 installation with a pinned release key, review your Center's rendered migration script and run `sudo bash /root/migrate-v3.sh`. The route name is retained for compatibility. The new account starts in workspace mode. The installer honors explicit Codex read-only and Claude deny rules, including during an overwrite. Unreadable or ambiguous policies stop migration. The old root home remains in place. Sign in again as `codex-tg` if needed. A key with no reliable provider binding stays in the protected backup for manual review. Custom database and upload paths require manual migration. Review open batches, absolute attachment paths and external volumes before proceeding. After migration, use `sudo systemctl start codex-tg-update@normal.service` for signed Gateway updates. `@codex`, `@claude` and `@all` select component updates. The shell and independent updater verify signed release and component manifests plus artifact digests before activation.

### Update requests and trust boundaries

With a signed Center configured, the owner can send `/update normal` in private chat and confirm once. `codex-tg-update-request.socket` listens on the local Unix socket `/run/codex-tg-update.sock` while the Gateway runs. The socket belongs to `root:codex-tg` with mode `0660`. For each connection systemd starts one isolated, root-owned helper from `/usr/local/bin/codex-tg-update-request`. The helper checks the peer UID, GID and Gateway `MainPID`, administrator-owned files, current release and maintenance state. It accepts a single mode followed by EOF. Only `normal`, `gateway`, `force`, `codex`, `claude` and `all` select a pre-defined update unit. No network listener, sudoers rule, polkit grant or privileged daemon is required.

Acknowledgement means systemd accepted a request. Check `/status` and the result before retrying. If the request failed or the acknowledgement was lost, review `sudo systemctl status codex-tg-update@normal.service` locally. If no update is in progress, use `sudo systemctl start codex-tg-update@normal.service`. The independent root updater verifies signatures and digests and refuses ambiguous versions or a downgrade. A source-only install uses the signed local `upgrade` command above, even after the first release key is pinned. It has no Telegram update socket.

### Rebinding a provider

Complete pending work first. A service owner can bind a new key on the host using a private interactive terminal. For the official Codex API use the following commands. Choose `codex custom` for a different provider and enter its URL and dedicated key together. `codex login` selects local CLI sign-in. Review the destination before confirming. The utility saves a new revision in the service vault and leaves the administrator's environment unchanged.

```sh
sudo systemctl stop codex-tg.service
sudo -u codex-tg -H /opt/codex-tg/current/.venv/bin/python -IB /opt/codex-tg/current/codex_tg/updater/local_credentials.py codex api
sudo systemctl start codex-tg.service
sudo python3 -I installer/self_host.py check
```


## Recovery and removal

Finish active tasks first. Make a separate protected backup before migrating. Allow disk space for another release and at least two copies of the database, WAL, uploads and credentials. During a switch the manager stops the service, snapshots state, runs a local self-test and checks the started version. Failed activation restores the previous files and service state. Review `journalctl -u codex-tg.service` locally, redact secrets, and check the last snapshot path. `PENDING_RECOVERY` blocks changes after interruption. Keep the current release and the `pending.json` receipt in place.

```sh
sudo python3 -I installer/self_host.py rollback --accept-rollback
```

If an initial installation stopped before a transaction was recorded, repeat `install` after correcting the error. A private `failed-install.json` distinguishes this case from a conflicting directory. A migration archives the original root configuration, old encrypted backups and their keys in the private recovery area. Managed backups use a separate key and exclude the administrator's environment and live inbox key.

Rollback verifies the recovery inventory and SQLite integrity before stopping the service. If recovery is interrupted, retain the original `pending.json`, its manager and its snapshot. Correct the error and use the same rollback command again. The pointer is removed only after the target files and required service health checks succeed.

Rollback restores the previous release, environment, systemd files and matching data snapshot. **This replaces the live database and can restore a legacy root service.** Review the snapshot and its previous privileges first. Rolling back to a managed 4.x release preserves a subsequent revocation of full access. A normal manual rollback saves the pre-rollback state in a new recovery snapshot. If that rollback itself is interrupted, recovery can put you back on 4.x. Check the actual version, identity and service state before deciding whether to roll back again. Do not point old code at a newer schema or replay actions blindly. Project files, external effects, installed OS packages and personal CLI logins are outside the rollback. Use the old version's health check after a rollback to 2.x or 3.x.

```sh
sudo python3 -I installer/self_host.py uninstall
```

This stops and disables the Gateway and removes managed units and wrappers. It keeps the account, environment, credentials, releases, data, backups and projects. Run `sudo python3 -I installer/self_host.py install` again to reactivate the retained version in workspace mode. This reuses the old owner, settings and credentials. It refuses conflicting service files or command paths. To change versions, use the signed `upgrade` command after reactivation. When retiring a machine, revoke the Bot token and provider credentials and handle retained files under your data retention policy.
