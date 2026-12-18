# Run an optional Deployment Center

[简体中文](center.zh-CN.md) · [Project home](../README.md) · [Documentation](README.md)

Use this path to distribute signed Gateway releases and configuration templates to several Linux hosts you administer. For one Gateway use [the standalone installer](../installer/self_host.py). Each Gateway runs independently. The center has a privileged administrative Web interface, a one-time installer endpoint and a public download directory. The [local demo](../scripts/demo.py) runs separately and is excluded from this installation.

**4.0.0 is an unreleased candidate.** Start on a disposable VM with a dedicated test domain, synthetic data and new test keys. Never promote rehearsal signatures or reuse an author's infrastructure. Keep an existing center offline and intact during a migration.

## 1. Prepare the host

Use a fresh systemd host with Python 3.10 or newer, x86-64 or arm64, and a DNS name and TLS certificate you control. The commands target Ubuntu 22.04/24.04 and Debian 12. Install from a reviewed, trusted local checkout. Running these files with `sudo` gives that checkout administrative privileges. Review the two file lists and run the project's [quality checks](../CONTRIBUTING.md) in a separate development environment first.

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl nginx passwd python3 python3-venv
BASE=https://center.example.org/codex-deploy
D=/opt/codex-deploy
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight --public-base-url "$BASE"
sudo /usr/bin/python3 -I -B release-tools/center_host.py install --public-base-url "$BASE"
curl -fsS http://127.0.0.1:8787/codex-deploy/health
```

Replace `center.example.org` before running. Keep the `/codex-deploy` path. Preflight checks the platform, tools, service identities, paths, source manifest and local port without creating files or contacting providers. DNS, certificates, upstream availability, package compatibility and available disk space need separate checks. An existing unmanaged installation, unexpected unit override or occupied port blocks setup. For a previous installation see [migration](#migrate-a-v3-center). The script leaves Nginx configuration to the operator.

At the hidden prompt enter and repeat a unique 12–256 character password. An isolated provisioner can set `CODEX_DEPLOY_BOOTSTRAP_PASSWORD` for this one invocation. Do not put the password in shell history or on the command line. `install` creates an Argon2id hash, random master key and token pepper, and separate Ed25519 pairs. It starts one loopback-only Web process. Expect `status=ok` and `database=true`. Release fields are initially empty. Repeating `install` on a healthy managed installation preserves data, configuration and keys. If dependency setup fails, fix the problem and retry. The next attempt builds a new venv at its permanent path.

The host installs [requirements-center.lock](../requirements-center.lock) into a version-specific venv with binary wheels only. To install from a reviewed wheel directory, pass `--wheelhouse /absolute/wheels` to `preflight` and `install` or `upgrade`. Include transitive dependencies for the target Python and architecture. The wheel directory covers the Web service. Component checks still need upstream access.

| Owner or identity | Access |
| --- | --- |
| root | Owns `versions/`, the `current` link, units, `/etc/codex-deploy.env` (0600), `keys/` and `backups/`. Never `source` the environment file. |
| `codex-deploy` | Reads the template signing key via its private group, serves the Web app and writes `data/`. Cannot read `release-private.pem` or modify `releases/`. |
| `codex-deploy-sync` | Reads the release signing key via its own group and writes `releases/`. The service cannot access Web secrets or the template private key. |
| Dynamic probe user | Runs compatibility checks in a private temporary directory. Only the signer can connect to the socket. |
| `codex-deploy-data` | Supplementary group of both systemd jobs for the SQLite database, WAL and queue trigger. No interactive users belong here. |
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

Expect `present=true`, `signature_valid=true` and a nonempty component release ID. `check` also verifies the database and the signed Gateway archive. A failed or blocked baseline means installation is **not ready**. Inspect `sudo journalctl -u codex-deploy-component-bootstrap.service -n 60 --no-pager` and fix upstream connectivity, free space or compatibility before retrying. Never replace a failed check with an unsigned manifest. To process Web requests for component checks and rollbacks, enable the path unit. The daily timer is optional.

```bash
sudo systemctl enable --now codex-deploy-component-sync.path
# Optional daily upstream checks, 04:15 UTC with up to 15 minutes of jitter
sudo systemctl enable --now codex-deploy-component-sync.timer
```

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

[View the Deployment Center dashboard](assets/center-en.png) for an example of the Bot setup and signed component versions. The screenshot uses synthetic data on a local HTTP connection. If you see the HTTP warning on a remote server, check your HTTPS configuration before entering credentials.

## 4. Upgrade and recover

Close public access for the entire maintenance window. Drain installs and component jobs. Back up keys, environment, signed artifacts and data before changing anything. Run from the new reviewed checkout. A new source digest creates a new version directory. The helper stops active triggers, refuses a busy signer, stops the Web service, saves the offline database and WAL under `backups/`, replaces `current`, installs the matching units, then waits for local health. On startup failure it restores the prior code and database. Previously active triggers resume after a successful switch or recovery.

```bash
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight
sudo /usr/bin/python3 -I -B release-tools/center_host.py upgrade
sudo nginx -t && sudo systemctl reload nginx
sudo /usr/bin/python3 -I -B release-tools/center_host.py check
```

`preflight` and `upgrade` compare the installed and candidate `VERSION` numerically as `X.Y.Z`. They reject older or unrecognized versions before staging or stopping services. A changed source digest may refresh the same version. To go back to an older version, use `rollback` with the matching code and database snapshot and `--accept-data-loss`.

Center upgrades preserve published releases. Sign a new Gateway separately in step 2. If you need to undo the center upgrade **before reopening traffic**, use the snapshot ID printed by `upgrade`.

```bash
sudo /usr/bin/python3 -I -B release-tools/center_host.py rollback \
  --snapshot SNAPSHOT_ID --accept-data-loss
sudo nginx -t && sudo systemctl reload nginx
sudo /usr/bin/python3 -I -B release-tools/center_host.py check
```

Restoring an old database discards subsequent writes and may revive spent installer tokens or sessions. Keep traffic closed and never roll back across accepted requests without reconciling those records. The snapshot excludes keys, environment, Nginx and `releases/`. Keep a separate encrypted backup. Never point old code at a migrated database without the matching snapshot.

`verify --require-runtime` and `activate --require-runtime` enforce the current file list, modes, Python syntax, catalog pairs, dependency pins and template public key. Use plain `verify` for a historical signature and hash check when the file list has changed. Keep the matching center code available for rollback.

To repoint the Gateway download channel, use a compatible previous signed **4.x** archive. This changes what the center serves. It does not downgrade running Gateways. Roll back component versions independently via the Web history after enabling the path unit.

```bash
sudo -u codex-deploy-sync "$PY" -I -B "$TOOLS/release.py" activate --require-runtime --version X.Y.Z \
  --keys-dir "$D/keys" --release-dir "$D/releases"
"$PY" -I -B "$TOOLS/release.py" verify --require-runtime --keys-dir "$D/keys" --release-dir "$D/releases"
```

`latest.json` and its detached signature are individually replaced. Two requests spanning a switch can observe different versions. Retry both files together after the switch and always reject an invalid pair. On a power loss keep the site offline. Check for an active writer before inspecting `.gateway-release.lock` and `.gateway-*`. Preserve recovery files, verify a complete version with `verify --version X.Y.Z`, and only clear a stale empty lock after confirming no writer is running. Use `activate` to repair the pointers. Preview retention with `prune_releases.py --release-dir "$D/releases"`. Stop publishing, the path, the timer and any running worker before `--apply`. Preserve rollback versions separately.

## Migrate a v3 center

Use a **fresh replacement host** with the same public HTTPS origin. Keep the old VM as the rollback point. Do not overlay the new helper on an unmanaged directory. Stop new requests, wait for existing claims and jobs to finish, note which triggers are enabled, then stop the old writers. Export a consistent SQLite backup plus the original environment, four PEM files and signed releases. The example assumes the original standard paths and the `sqlite3` utility. Use a new private directory each time.

```bash
sudo systemctl stop codex-deploy-component-sync.timer codex-deploy-component-sync.path
sudo systemctl is-active codex-deploy-component-sync.service  # wait until inactive
sudo systemctl stop codex-deploy.service
B=/root/center-export
sudo mkdir -m 0700 "$B"
sudo install -m 0600 /etc/codex-deploy.env "$B/codex-deploy.env"
sudo sqlite3 -readonly /opt/codex-deploy/data/deploy.db ".backup '$B/deploy.db'"
sudo cp -a /opt/codex-deploy/keys /opt/codex-deploy/releases "$B/"
```

Move the export through a private encrypted channel and verify its integrity independently. On the replacement VM keep the export root-owned, mode 0700, with no links. Run the following from the new source tree, using the original `BASE`.

```bash
sudo /usr/bin/python3 -I -B release-tools/center_host.py preflight --public-base-url "$BASE" --from-backup /root/center-export
sudo /usr/bin/python3 -I -B release-tools/center_host.py install --public-base-url "$BASE" --from-backup /root/center-export
```

The importer requires the original quoted environment format, matching keys, a standalone database and signed Gateway and component manifests. It preserves the password hash, encryption key, pepper, database, trusted keys and verified release history. It rebuilds service paths and ignores extra environment variables. Reapply reviewed customizations separately. The first Web startup performs the normal database migration on the new copy. Publish the matching 4.x Gateway before issuing new install commands. Repeat the checks above and verify a representative existing template and client. If migration fails, keep the new host isolated and restore routing to the intact old host and its previously enabled services. Never serve both databases simultaneously.

## Troubleshooting and removal

- For login errors verify HTTPS origin and path, cookies and proxy headers. For 502 responses inspect `sudo journalctl -u codex-deploy.service -n 60 --no-pager` and loopback health. Avoid sharing raw logs.
- For permissions errors check `stat` on the two key files and SQLite database and `systemctl cat codex-deploy.service`. Do not give the Web account access to the release key or run it as root.
- Help is available with `--locale en --help` or `--locale zh-CN --help`. `CODEX_TG_LANGUAGE` overrides the system locale. Unknown languages fall back to English. `--json` retains the existing field names and status codes.
- To take the center out of service, remove both Nginx includes, validate and reload, disable active triggers, wait for the worker to finish, then `sudo systemctl disable --now codex-deploy.service`. Remove only the reviewed `codex-deploy` unit files from `/etc/systemd/system/` and run `sudo systemctl daemon-reload`. Keep `/opt/codex-deploy`, `/etc/codex-deploy.env` and the locked service identities until backups and retention have been verified. Existing Gateways continue operating but cannot fetch releases or templates here.

## References

Checked 2026-12-18 — [Python venv](https://docs.python.org/3/library/venv.html), [gzip](https://docs.python.org/3/library/gzip.html), [tarfile](https://docs.python.org/3/library/tarfile.html), [Ed25519](https://cryptography.io/en/latest/hazmat/primitives/asymmetric/ed25519/), [systemd sockets](https://www.freedesktop.org/software/systemd/man/latest/systemd.socket.html), [systemd process isolation](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html), [Uvicorn settings](https://uvicorn.dev/settings/), [Nginx request limiting](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html) and [proxy headers](https://nginx.org/en/docs/http/ngx_http_proxy_module.html).
