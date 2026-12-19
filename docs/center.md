# Run an optional Deployment Center

[简体中文](center.zh-CN.md) · [Project home](../README.md) · [Documentation](README.md)

Use this path to distribute signed Gateway releases and configuration templates to several Linux hosts you administer. For one Gateway use [the standalone installer](../installer/self_host.py). Each Gateway runs independently. The center has a privileged administrative Web interface, a one-time installer endpoint and a public download directory. The [local demo](../scripts/demo.py) runs separately and is excluded from this installation.

**4.0.0 is an unreleased candidate.** Start on a disposable VM with a dedicated test domain, synthetic data and new test keys. Never promote rehearsal signatures or reuse an author's infrastructure. Keep an existing center offline and intact during a migration.

## 1. Prepare the host

Use a fresh systemd host with Python 3.10 or newer, x86-64 or arm64, and a DNS name and TLS certificate you control. The commands target Ubuntu 22.04/24.04 and Debian 12. Install from a reviewed, trusted local checkout. Running these files with `sudo` gives that checkout administrative privileges. Review both file lists and the [scheduled service](../deployment-center/systemd/codex-deploy-component-scheduled.service) named by the timer. Its contents are included in the staged source digest. Run the project's [quality checks](../CONTRIBUTING.md) in a separate development environment first.

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl nginx passwd python3 python3-venv
BASE=https://center.example.org/codex-deploy
D=/opt/codex-deploy
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight --public-base-url "$BASE"
sudo /usr/bin/python3 -I -B release-tools/center_host.py install --public-base-url "$BASE"
curl -fsS http://127.0.0.1:8787/codex-deploy/health
```

Replace `center.example.org` before running. Keep the `/codex-deploy` path. Preflight checks the platform, tools, service identities, paths, source manifest and local port without changing the installation or contacting providers. With `--from-backup`, it also checks the export on a private temporary copy, then removes the copy. DNS, certificates, upstream availability, package compatibility and available disk space need separate checks. An existing unmanaged installation, unexpected unit override or occupied port blocks setup. For a previous installation see [migration](#migrate-a-v3-center). The script leaves Nginx configuration to the operator.

At the hidden prompt enter and repeat a unique 12–256 character password. An isolated provisioner can set `CODEX_DEPLOY_BOOTSTRAP_PASSWORD` for this one invocation. Do not put the password in shell history or on the command line. `install` creates an Argon2id hash, random master key and token pepper, and separate Ed25519 pairs. It starts one loopback-only Web process. Expect `status=ok` and `database=true`. Release fields are initially empty. Repeating `install` on a healthy managed installation preserves data, configuration and keys. If dependency setup fails, fix the problem and retry. The next attempt builds a new venv at its permanent path.

The host installs [requirements-center.lock](../requirements-center.lock) into a version-specific venv with binary wheels only. To install from a reviewed wheel directory, pass `--wheelhouse /absolute/wheels` to `preflight` and `install` or `upgrade`. Include transitive dependencies for the target Python and architecture. The wheel directory covers the Web service. Component checks still need upstream access.

| Owner or identity | Access |
| --- | --- |
| root | Owns `versions/`, the `current` link, units, `/etc/codex-deploy.env` (0600), `keys/` and `backups/`. Never `source` the environment file. |
| `codex-deploy` | Reads the template signing key via its private group, serves the Web app and writes `data/`. Cannot read `release-private.pem` or modify `releases/`. |
| `codex-deploy-sync` | Reads the release signing key via its own group and writes `releases/`. The service cannot access Web secrets or the template private key. |
| Dynamic probe user | Runs compatibility checks in a private temporary directory. Only the signer can connect to the socket. |
| `codex-deploy-data` | Supplementary group of the Web service and all three component workers for the SQLite database, WAL and queue trigger. No interactive users belong here. |
| Nginx | Reads only public artifacts via the release location and proxies other requests to `127.0.0.1:8787`. |

Back up the environment, both key pairs, database and signed files together in encrypted, access-controlled storage. The master key protects stored secrets. The public keys establish clients' trust. Never regenerate them during a normal upgrade.

## 2. Sign and verify locally

Use these commands only after testing the same source. The deployed copy contains runtime files only, so `--skip-tests` skips the development suite here. The allowlist, locale checks, signature verification, hash and size limit still apply. Run signing as the dedicated account. On the first install use the version in `VERSION`.

```bash
D=/opt/codex-deploy
PY="$D/current/.venv/bin/python"
TOOLS="$D/current/release-tools"
VERSION=$(cat "$D/current/VERSION")
sudo -u codex-deploy-sync "$PY" -I -B "$TOOLS/release.py" release --version "$VERSION" \
  --keys-dir "$D/keys" --release-dir "$D/releases" --skip-tests
"$PY" -I -B "$TOOLS/release.py" verify --require-runtime --keys-dir "$D/keys" --release-dir "$D/releases"
sudo -u codex-deploy test ! -r "$D/keys/release-private.pem"
sudo -u codex-deploy test ! -w "$D/releases"
sudo -u codex-deploy-sync test ! -r "$D/keys/config-template-private.pem"
```

A version is immutable. If it already exists, verify its contents. Use a new version for different code. `release.py` signs a local Gateway source archive only. No upload or public release occurs. The [Gateway allowlist](../release-tools/gateway-files.txt) requires all entry points and English and Chinese catalogs. Only the template public key is bundled. Unexpected files, links, sensitive content, invalid Python, mismatched pins or catalogs and archives above **500 KiB (512,000 bytes)** block signing. `SOURCE_DATE_EPOCH` fixes the manifest timestamp for reproducibility tests. Use the same source, public key, Python and zlib versions to compare bytes.

Initialize the separate component manifest explicitly. This contacts PyPI and the Claude Code distribution host and runs SDK and CLI compatibility probes. The current format requires both components even for a Codex-only Gateway. No Bot token, model credential or paid inference is needed for these checks. The systemd signing job sends candidate metadata over a private Unix socket. A temporary, unprivileged probe executes upstream code without access to keys, the Web environment, releases or the database. A missing or incomplete probe report blocks signing. Review the upstream sources before enabling automatic checks. A standalone run of the legacy CLI outside the managed installation uses local probes, so keep that mode confined to isolated test systems.

```bash
sudo systemctl start codex-deploy-component-bootstrap.service
"$PY" -I -B "$TOOLS/component_sync_cli.py" verify --json
sudo /usr/bin/python3 -I -B "$TOOLS/center_host.py" check
```

Expect `present=true`, `signature_valid=true` and a nonempty component release ID. `check` also verifies the database and the signed Gateway archive. A failed or blocked baseline means installation is **not ready**. Inspect `sudo journalctl -u codex-deploy-component-bootstrap.service -n 60 --no-pager` and fix upstream connectivity, free space or compatibility before retrying. Never replace a failed check with an unsigned manifest.

### Process Web requests

A fresh installation leaves both triggers off. Enable the path unit to process committed Web checks and rollbacks. It starts `codex-deploy-component-sync.service` with `component_sync_cli.py sync --no-empty-check`. Manual `component_sync_cli.py sync` has the same queue-only default. Both reconcile interrupted work and leave an empty queue idle, even after a duplicate notification or a failed database commit. To drain the queue once with the service account and its sandbox, start `codex-deploy-component-sync.service` manually.

```bash
sudo systemctl enable --now codex-deploy-component-sync.path
```

### Optional daily checks

Only enable the timer if you want automatic checks and publication after successful verification. It runs at 04:15 UTC with up to 15 minutes of jitter. A missed run can fire when the persistent timer starts. The timer alone starts `codex-deploy-component-scheduled.service` (`component_sync_cli.py scheduled`). The service requires an enabled, active timer. It skips a busy publisher, drains queued work first and starts one upstream check only if the queue was empty. To request an immediate upstream check, use the Web action or the explicit `check` command.

```bash
sudo systemctl enable --now codex-deploy-component-sync.timer
```

Check `systemctl is-enabled` and `systemctl is-active` separately for each trigger. To stop automatic checks and keep the path watcher, run `sudo systemctl disable --now codex-deploy-component-sync.timer`. Wait for any running job to finish.

## 3. Configure HTTPS and verify the public route

Use a dedicated HTTPS virtual host. Restrict administrative access to trusted operators and keep port 8787 off the public network. Ensure installers can reach the install, template and release endpoints. Place the first include **once** inside Nginx `http`, before the server configuration. Put the second inside the matching TLS `server`. Use your own certificate paths. Keep the one-time URL out of CDN, load-balancer, error and access logs. The supplied configuration expects Nginx to receive the actual client IP. Configure trusted proxy addresses separately if another proxy is present.

```nginx
# Inside http, before server blocks
include /opt/codex-deploy/current/release-tools/nginx-http.conf;

server {
    listen 443 ssl;
    server_name center.example.org;
    ssl_certificate /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;
    include /opt/codex-deploy/current/deployment-center/nginx-location.conf;
}
```

```bash
sudo nginx -t && sudo systemctl reload nginx
curl -fsS "$BASE/health"
curl -fsS "$BASE/releases/latest.json" | cmp - "$D/releases/latest.json"
curl -fsS "$BASE/releases/components.json.sig" | cmp - "$D/releases/components.json.sig"
curl -sS -o /dev/null -w '%{http_code}\n' "$BASE/releases/release-private.pem"  # 404
```

Compare both public responses with the already verified local files. Check HTTPS without `-k`. Open `$BASE/`, sign in, select a language, review the signed versions and templates, and bind a dedicated Bot before issuing a one-time installer. Verifying a Bot and taking over an existing webhook are separate decisions. Review the script and its displayed digest on the target. Treat the command and URL as temporary credentials. Use the visible expiry and never paste them into an issue. A deployed Gateway continues running if the center goes offline.

**Reinstalling a Gateway.** Back up the target first and use the same Bot and private owner. You can rotate its token if the numeric Bot ID stays the same. A different Bot needs its own installation and inbox. When the installer rejects a change with `BOT_ID_CONFLICT_REQUIRES_MANUAL_MIGRATION`, do not reset the cursor or edit the database.

With the official provider selected, leaving its key blank preserves the current host binding, including a custom endpoint or a CLI login. On a new host that engine stays unconfigured. Select **Codex CLI sign-in** or provide a complete key and endpoint to change the binding. **Disable this engine on the host** requires confirmation before issuing the installer. It deactivates the binding, retains historical revisions and stops the installation if matching tasks remain. Older API clients can omit an engine’s `*_auth_mode`, endpoint and key to keep its binding. Explicit `unconfigured` disables it. Review the signed templates and model choices separately, since a reinstall can apply new settings.

[View the Deployment Center dashboard](assets/center-en.png) for an example of the Bot setup and signed component versions. The screenshot uses synthetic data on a local HTTP connection. If you see the HTTP warning on a remote server, check your HTTPS configuration before entering credentials.

## 4. Upgrade and recover

### Check both Gateway versions before switching

For a managed 4.x center with a signed download channel, close public access **including static downloads** for the whole window. Drain installs and component jobs. Pause other publishers, pruning and both triggers after recording their states. Back up the keys, environment, database and entire `releases/` tree. Work from the reviewed target checkout in one Bash session. Stop on any failed command or unexpected digest. A first publication follows section 2.

The center snapshot covers code, the database and the active component pair. **Neither upgrade nor rollback selects a Gateway archive.** `center_host.py check` uses the running installation’s release tools against `latest.json`. Adding required files such as `LICENSE` and `THIRD_PARTY_NOTICES.md` can make two correctly signed packages incompatible in both directions.

```bash
D=/opt/codex-deploy
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight &&
PREVIOUS=$(readlink -e "$D/current") &&
"$PREVIOUS/.venv/bin/python" -I -B "$PREVIOUS/release-tools/release.py" verify --require-runtime \
  --keys-dir "$D/keys" --release-dir "$D/releases"
```

Save the resolved `PREVIOUS` directory, its venv and the verified archive name, size and SHA-256. Set `OLD_GW` to that Gateway’s `X.Y.Z` from the verified name, which can differ from the center’s `VERSION`. Keep the matching versioned archive, manifest and signature for recovery.

Set `TARGET_ROOT` to the reviewed target center checkout, `NEXT_GW` to the intended Gateway version, `TARGET_PY` to a trusted Python with that checkout’s locked center dependencies, `TARGET_KEYS` to the existing root-controlled signing-key directory, and `STAGE_RELEASES` to a new non-served directory. Use the target checkout’s **own** `release-tools/release.py`. Passing `--project-root` to another copy still uses that copy’s allowlist.

- **Existing version.** Compare the signed archive’s size and SHA-256 with the approved release record. A matching version or a successful format check alone cannot identify a build. If content differs, stop. `release` refuses to overwrite versioned files. Assign an unused higher version in the reviewed source and rebuild. Never rename, delete or replace an existing triplet.
- **New version.** Have the authorized signer use the target tools and create the three versioned files in a fresh, non-served directory. `release` immediately updates `latest` in that directory. Strictly verify the staged pair there, then copy only the three versioned files into `$D/releases` as new regular files. Refuse any existing destination and leave both live `latest` files alone.

```bash
TARGET_ROOT=/srv/reviewed/codex-tg-target
TARGET_PY=/srv/reviewed/codex-tg-target/.venv/bin/python
TARGET_KEYS="$D/keys"
STAGE_RELEASES="$D/.staged-releases-${NEXT_GW:?}"
test ! -e "$STAGE_RELEASES"
sudo -u codex-deploy-sync mkdir -m 0700 "$STAGE_RELEASES"
sudo -u codex-deploy-sync "$TARGET_PY" -I -B "$TARGET_ROOT/release-tools/release.py" release --version "$NEXT_GW"   --project-root "$TARGET_ROOT" --keys-dir "$TARGET_KEYS" --release-dir "$STAGE_RELEASES"
sudo -u codex-deploy-sync "$TARGET_PY" -I -B "$TARGET_ROOT/release-tools/release.py" verify --require-runtime --version "$NEXT_GW"   --keys-dir "$TARGET_KEYS" --release-dir "$STAGE_RELEASES"
for name in "codex-tg-${NEXT_GW}.tar.gz" "codex-tg-${NEXT_GW}.json" "codex-tg-${NEXT_GW}.json.sig"; do
  test ! -e "$D/releases/$name"
  sudo -u codex-deploy-sync install -m 0644 "$STAGE_RELEASES/$name" "$D/releases/$name"
done


Verify the **named** release in its final directory, even if you intend to keep the current Gateway. Compare the printed archive, size and digest with the approved signed build. On failure leave the active pair unchanged and resolve the mismatch before upgrading.

```bash
"${TARGET_PY:?}" -I -B release-tools/release.py verify --require-runtime --version "${NEXT_GW:?}" \
  --keys-dir "$D/keys" --release-dir "$D/releases"
```

### Switch the center, then the download channel

`preflight` and `upgrade` compare the installed and candidate `VERSION` numerically as `X.Y.Z`. They reject older or unrecognized versions before staging or stopping services. A changed source digest may refresh the same version. To go back to an older version, use `rollback` with the matching code and database snapshot and `--accept-data-loss`.

```bash
sudo /usr/bin/python3 -I -B release-tools/center_host.py upgrade
```

The helper refuses to switch while a queue, scheduled or bootstrap worker is busy. It stops Web, snapshots the database under `backups/`, installs units, switches `current` and waits for local health. Record the printed `SNAPSHOT_ID` alongside `PREVIOUS` and `OLD_GW`. If startup fails, it attempts to restore the previous code, database and component pair. Check which center actually runs before doing anything to the channel. If recovery fails, keep all writers offline.

Confirm `current` points to the intended center. If the selected Gateway differs, use its newly installed tools now. Skip activation when the verified channel already matches.

```bash
sudo -u codex-deploy-sync "$D/current/.venv/bin/python" -I -B "$D/current/release-tools/release.py" \
  activate --require-runtime --version "${NEXT_GW:?}" --keys-dir "$D/keys" --release-dir "$D/releases"
```

### Check the active pair before reopening

Run these checks after a switch **or a rollback**. Omit `--version` here so verification checks the live manifest and detached signature against the versioned files.

```bash
D=/opt/codex-deploy
PY="$D/current/.venv/bin/python"
TOOLS="$D/current/release-tools"
"$PY" -I -B "$TOOLS/release.py" verify --require-runtime --keys-dir "$D/keys" --release-dir "$D/releases" &&
"$PY" -I -B "$TOOLS/component_sync_cli.py" verify --json &&
sudo /usr/bin/python3 -I -B release-tools/center_host.py check
```

Confirm the expected Gateway version and digest, `present=true`, `signature_valid=true` and the expected component release ID. Repeat the Nginx and HTTPS checks in section 3 with access still restricted. Only then reopen traffic and restore the recorded trigger states. The helper resumes triggers active at switch time and leaves enablement unchanged. A manually stopped trigger stays stopped until restarted.

### Restore the previous pair

Each completed `backups/SNAPSHOT_ID/` contains `snapshot.json`, `version`, `deploy.db` and any captured `deploy.db-wal` or `deploy.db-journal`. If the database has an `ACTIVE` component release, the snapshot also contains `components.json` and `components.json.sig` at its top level. Without an `ACTIVE` row both files must be absent. The format 1 manifest binds the ID to the retained code directory and its verified source digest. It records each file’s size and SHA-256, with `null` for absent files. The temporary `deploy.db-shm` index is always excluded and rebuilt by SQLite. Keep the original directory name and the entire set together, root-owned and private. The checksums detect changes. Trust in the manifest depends on protecting the directory.

`rollback` verifies the manifest, retained code and SQLite contents **before stopping services**. The restore path rechecks the files before replacing live data, including during automatic recovery. SQLite opens only disposable copies, with the captured journals, and checks integrity, core tables and the migration version. Allow space for staging and temporary copies. A main database can pass an integrity check and still lack committed rows held in the WAL. An unsealed legacy snapshot, a missing or extra file, or a digest mismatch blocks recovery. Retrieve the intact original or a separately verified backup. Never manufacture a manifest, drop a journal or mix files from different snapshots.

Restoring an old database discards subsequent writes and may revive spent installer tokens or sessions. Keep traffic closed and never roll back across accepted requests without reconciling those records. Back up keys, the environment, Nginx and the complete `releases/` tree separately with encryption. Only the active component pair is copied from that tree into the upgrade snapshot. Never point old code at a migrated database without the matching snapshot.

Before reopening traffic, use the recorded `PREVIOUS` directory under `$D/versions`, `OLD_GW` and matching `SNAPSHOT_ID`. First use the **retained** center’s verifier to check the old Gateway against its recorded digest. Stop if the old pair cannot be verified.

```bash
D=/opt/codex-deploy
"${PREVIOUS:?}/.venv/bin/python" -I -B "$PREVIOUS/release-tools/release.py" \
  verify --require-runtime --version "${OLD_GW:?}" --keys-dir "$D/keys" --release-dir "$D/releases"
```

Use the new reviewed maintenance helper to restore the center and database. Only after the restored directory matches the record, use the restored center’s release tool to repoint the channel. Repeat **Check the active pair before reopening** with the old digest. A successful database restore alone is insufficient. If any step fails, keep access closed and inspect `current` and the signed channel separately.

```bash
sudo /usr/bin/python3 -I -B release-tools/center_host.py rollback \
  --snapshot "${SNAPSHOT_ID:?}" --accept-data-loss &&
test "$(readlink -e "$D/current")" = "${PREVIOUS:?}" &&
sudo -u codex-deploy-sync "$D/current/.venv/bin/python" -I -B "$D/current/release-tools/release.py" \
  activate --require-runtime --version "${OLD_GW:?}" --keys-dir "$D/keys" --release-dir "$D/releases"
```

When restoring an older version that shared a single `sync` worker, this helper keeps the two triggers separate. It installs the queue worker with `sync --no-empty-check` and reserves that version’s bare `sync` for the guarded timer service. The retained source stays unchanged. Use the new reviewed `center_host.py` for subsequent maintenance and start the queue service for manual consumption. An old CLI may still check upstream on bare `sync`.

### Change only the Gateway download channel

`verify --require-runtime` and `activate --require-runtime` enforce the selected tool’s file list, modes, Python syntax, catalog pairs, dependency pins and template public key. Plain `verify` can authenticate historical bytes but cannot establish runtime compatibility. Never drop `--require-runtime` to force a switch.

For a compatible signed 4.x release, keep the center in place. Use its tools for the named precheck, activation and active checks above, with downloads closed. This changes future downloads without downgrading installed Gateways. Roll back component versions independently via the Web history after enabling the path unit.

`latest.json` and its detached signature are individually replaced. Two requests spanning a switch can observe different versions. Retry both files together after the switch and always reject an invalid pair. On a power loss keep the site offline. Check for an active writer before inspecting `.gateway-release.lock` and `.gateway-*`. Preserve recovery files, verify a complete version with `verify --require-runtime --version X.Y.Z`, and only clear a stale empty lock after confirming no writer is running. Use `activate --require-runtime --version X.Y.Z` with the matching tools to repair the pointers. Preview retention with `prune_releases.py --release-dir "$D/releases"`. Stop publishing, the path, the timer and any running worker before `--apply`. Preserve rollback versions separately.

## Migrate a v3 center

Use a **fresh replacement host** with the same public HTTPS origin. Keep the old VM as the rollback point. Do not overlay the new helper on an unmanaged directory. Stop new requests, wait for existing claims and jobs to finish, note which triggers are enabled, then stop the old writers. Export a consistent SQLite backup plus the original environment, four PEM files and signed releases. Run the exporter from the new reviewed checkout on the old host with Python 3.10+ and the original standard paths. Use a new private directory each time. Wait for the queue, scheduled and bootstrap workers to finish. Older hosts may lack the scheduled unit. Confirm that each installed worker is inactive before continuing. Keep publishing and all writers stopped until the export is complete.

```bash
sudo systemctl stop codex-deploy-component-sync.timer codex-deploy-component-sync.path
sudo systemctl is-active codex-deploy-component-sync.service \
  codex-deploy-component-scheduled.service codex-deploy-component-bootstrap.service
sudo systemctl stop codex-deploy.service
B=/root/center-export
sudo mkdir -m 0700 "$B"
sudo install -m 0600 /etc/codex-deploy.env "$B/codex-deploy.env"
sudo cp -a /opt/codex-deploy/keys /opt/codex-deploy/releases "$B/"
sudo /usr/bin/python3 -I -B release-tools/center_restore.py \
  --data-dir /opt/codex-deploy/data --output "$B"
sudo sha256sum "$B/snapshot.json"
```

Point `--data-dir` at the original stopped data directory. `--output` must initially contain only `codex-deploy.env`, `keys/` and `releases/`. The exporter reads the database and any WAL or rollback journal on a private copy, uses SQLite’s backup API to produce a checked standalone `deploy.db`, then seals it with the environment, keys and release history in `snapshot.json`. It refuses to seal a pre-copied database. Keep this migration export separate from the upgrade snapshots.

Transfer the entire export privately with encryption. Send the source manifest digest through a separate trusted channel. On the replacement host keep the export root-owned, mode 0700, with no links. Compare the first command’s output with the trusted digest before continuing. Run the checks from the reviewed checkout using the original `BASE`.

```bash
sudo sha256sum /root/center-export/snapshot.json
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight --public-base-url "$BASE" --from-backup /root/center-export
sudo /usr/bin/python3 -I -B release-tools/center_host.py install --public-base-url "$BASE" --from-backup /root/center-export
```

`preflight` and `install` check the sealed inventory and SQLite copy before staging or creating accounts. Import checks the staged data again. An old unsealed export or an unexpected WAL, SHM or rollback journal requires a new export from the intact source. The importer requires the original quoted environment format, matching keys, a standalone database and a signed Gateway release. Include `releases/latest.json`, `releases/latest.json.sig` and the matching versioned manifest, signature and archive. Include `releases/components.json` and `releases/components.json.sig` together only when the database has an `ACTIVE` component release. The pair must match that row. Without an active release, omit both and initialize components before opening installs. It preserves the password hash, encryption key, pepper, database, trusted keys and verified release history. It rebuilds service paths and ignores extra environment variables. Reapply reviewed customizations separately. The first Web startup performs the normal database migration on the new copy. Publish the matching 4.x Gateway before issuing new install commands. Repeat the checks above and verify a representative existing template and client. If migration fails, keep the new host isolated and restore routing to the intact old host and its previously enabled services. Never serve both databases simultaneously.

### What a snapshot can restore

Rollback restores the component state recorded in SQLite. An unpublished snapshot removes the live pair. When an active release exists, rollback restores the verified pair and can reconstruct a missing active archive from it. A conflicting archive blocks recovery. An older snapshot without the signed pair cannot restore a database that names an active component release. A center with no published components can still migrate. The Gateway packages and personal workspaces on deployed hosts do not change.

Before an export or upgrade, let the signer finish reconciling any pending switch. Stop new requests and all writers. If the signer lost its connection before the switch began, its next run records `COMPONENT_SYNC_INTERRUPTED`. Review the active version and history before submitting again. If the Web request cannot write the trigger file, it rolls back the new job. If the result is unknown, refresh the job history before retrying.

The offline check verifies the SQLite write-ahead log (WAL) header, frame boundaries, salt and checksum chain. It conservatively refuses ambiguous tails, including older frames left by some normal checkpoint cycles. A WAL alone cannot prove that whole transactions were never removed. Preserve the original database and sidecars together. Use a verified complete backup or collect a new snapshot from a known-good, quiescent source. Never delete or truncate a suspect WAL, copy an unrelated journal or regenerate `snapshot.json`.

## Troubleshooting and removal

- After an interrupted restore or failed automatic recovery, keep traffic closed and verify that Web, workers and triggers are stopped. Preserve `backups/`, `.restore-data/`, `releases/.gateway-release.lock/`, any `.restore-*` staging directories, `data/` and the original export. The helper blocks further maintenance while `.restore-data/` exists. Do not clear it to force a retry. Recover a verified matching code and database set in isolation and reconcile writes before reopening. For an interrupted migration, use the intact source and a fresh target.
- For login errors verify HTTPS origin and path, cookies and proxy headers. For 502 responses inspect `sudo journalctl -u codex-deploy.service -n 60 --no-pager` and loopback health. Avoid sharing raw logs.
- For permissions errors check `stat` on the two key files and SQLite database and `systemctl cat codex-deploy.service`. Do not give the Web account access to the release key or run it as root.
- Help is available with `--locale en --help` or `--locale zh-CN --help`. `CODEX_TG_LANGUAGE` overrides the system locale. Unknown languages fall back to English. `--json` retains the existing field names and status codes.
- To take the center out of service, remove both Nginx includes, validate and reload, disable and stop both triggers, wait for all three workers to finish, then `sudo systemctl disable --now codex-deploy.service`. Remove only the reviewed `codex-deploy` unit files from `/etc/systemd/system/` and run `sudo systemctl daemon-reload`. Keep `/opt/codex-deploy`, `/etc/codex-deploy.env` and the locked service identities until backups and retention have been verified. Existing Gateways continue operating but cannot fetch releases or templates here.

## References

Checked 2026-12-18 — [Python venv](https://docs.python.org/3/library/venv.html), [gzip](https://docs.python.org/3/library/gzip.html), [tarfile](https://docs.python.org/3/library/tarfile.html), [Ed25519](https://cryptography.io/en/latest/hazmat/primitives/asymmetric/ed25519/), [systemd sockets](https://www.freedesktop.org/software/systemd/man/latest/systemd.socket.html), [systemd process isolation](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html), [Uvicorn settings](https://uvicorn.dev/settings/), [Nginx request limiting](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html) and [proxy headers](https://nginx.org/en/docs/http/ngx_http_proxy_module.html).
