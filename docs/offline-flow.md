# Offline Gateway acceptance

[简体中文](offline-flow.zh-CN.md) · [Gateway lock](../gateway/requirements.lock) · [Source installer](../installer/README.md)

[The runner](../tests/offline_flow/run.py) sends one fixed private-chat update through the real Gateway, durable inbox, scheduler, Codex Python SDK, bundled app-server and SQLite database. Two standard-library HTTP fixtures simulate Telegram and the Responses API on a single loopback port. The model name `gpt-5.4`, token counts and assistant text are **simulated**. No account, paid request, CLI login, public Bot or Deployment Center is needed.

## Prepare a reproducible source snapshot

**The dependency builder needs a full Git checkout of the reviewed commit.** Confirm the full `HEAD` commit ID against a trusted record before preparing the media. If you have only `*-source.tar.gz`, obtain the matching checkout first. The archive has a versioned top-level directory and contains no `.git` metadata. Do not run `git init`, invent a commit ID or substitute the download for `source.tar`. The [local demo](demo.md) works directly from the extracted source.

**Use disposable Linux VMs without personal data, shared folders, credentials or forwarded agents.** Target Ubuntu 22.04, Ubuntu 24.04 or Debian 12 with the system Python 3.10, 3.12 or 3.11 respectively. Provision systemd, cgroup v2 and `ca-certificates git openssl python3 python3-venv passwd util-linux iproute2 tar hostname diffutils`. Disconnect external network adapters before acceptance and use the VM console. The service test creates an account and installs system files. Never run it on a workstation, in a container or on an existing server.

### Prepare offline media

Use a separate dependency builder with `pip` and the same OS, architecture and Python minor version as the target. Run from the repository root. Only the download step needs public package access. For an offline builder with trusted local wheels, add `--no-index --find-links=/srv/approved-wheels` to `download`. Repeat for each target with the same commit. Verify the source and wheel publishers independently. Matching versions alone cannot establish provenance.

```sh
set -eu
if [ ! -e .git ] || [ ! -f gateway/requirements.lock ]; then
  printf '%s\n' 'Start in the root of the verified Git checkout. An extracted source archive cannot prepare this media.' >&2
  exit 1
fi
rev=$(git rev-parse --verify 'HEAD^{commit}')
out=$(mktemp -d)
git archive --format=tar --output="$out/source.tar" "$rev"
git show "$rev:gateway/requirements.lock" > "$out/requirements.lock"
printf '%s\n' "$rev" > "$out/COMMIT"
python3 -IB -m pip --isolated --disable-pip-version-check download \
  --no-cache-dir --only-binary=:all: --no-deps -d "$out/wheels" -r "$out/requirements.lock"
(cd "$out" && sha256sum COMMIT source.tar requirements.lock wheels/*.whl > SHA256SUMS)
printf '%s\n' "$rev" "$out"
sha256sum "$out/SHA256SUMS"
```

Copy the contents of `$out`, including `wheels`, to a root-controlled `/srv/test-input` inside the VM using offline media. Compare `sha256sum /srv/test-input/SHA256SUMS` and `COMMIT` with the separately recorded values. Stop on any mismatch. Never execute an unreviewed archive as root.

### Prepare each fresh guest

Run this block at the disposable VM's root console. The `qa` user and group must be new. They need no sudo privileges. Save this clean state as a starting point and use a fresh copy for each scenario. Keep external networking disconnected throughout.

```sh
set -eu
test "$(id -u)" = 0 && test "$(id -g)" = 0 || exit 3
systemd-detect-virt --quiet --vm
test "$(cat /proc/1/comm)" = systemd
test -f /sys/fs/cgroup/cgroup.controllers
cd /srv/test-input
sha256sum --check --status SHA256SUMS
test "$(git get-tar-commit-id < source.tar)" = "$(cat COMMIT)"
umask 022
mkdir -m 0755 /srv/codex-tg-test /srv/wheels
tar --no-same-owner --no-same-permissions -xf source.tar -C /srv/codex-tg-test
cmp requirements.lock /srv/codex-tg-test/gateway/requirements.lock
install -m 0644 wheels/*.whl /srv/wheels/
useradd --create-home --user-group --shell /bin/bash qa
cd /srv/codex-tg-test
```

## Run one unprivileged turn

This path requires no service installation. The command creates a network namespace with only loopback, drops to `qa`, installs pinned local wheels, runs the contracts and then exercises the real CLI.

```sh
cd /srv/codex-tg-test
unshare -n -- /bin/bash -eu <<'NET'
ip link set dev lo up
exec /usr/sbin/runuser -u qa -- /usr/bin/env -i HOME=/home/qa PATH=/usr/bin:/bin \
  LANG=C.UTF-8 OTEL_SDK_DISABLED=true DO_NOT_TRACK=1 /bin/bash -eu <<'USER'
python3 -IB -m venv /home/qa/py
py=/home/qa/py/bin/python
"$py" -IB -m pip --isolated --disable-pip-version-check install \
  --no-index --no-cache-dir --find-links=/srv/wheels --only-binary=:all: --no-deps -r gateway/requirements.lock
"$py" -IB -m pip --isolated --disable-pip-version-check check
"$py" -IB -m unittest discover -s tests/offline_flow -t tests
exec "$py" -IB tests/offline_flow/run.py
USER
NET
```

A dedicated test user with the locked environment already installed can run `python -IB tests/offline_flow/run.py` directly in a private namespace with only `lo` up. Every run starts with an empty database, a new port and a fresh repository. A successful run exits `0` and prints this receipt.

```text
PASS OFFLINE_FLOW sdk=0.173.0 cli=0.173.0 sse=1 progress=edited sqlite=DONE reply=acknowledged
```

## What the receipt proves

1. The lock, installed distributions, package metadata and bundled CLI version agree on `0.173.0`. The runner checks the actual app-server launch, provider URL, read-only sandbox, disabled search and analytics. It compares the first version token in the SDK handshake because the SDK may append platform details.
2. The Gateway checks the Bot identity and empty webhook, registers the default and Chinese menus, gets an empty first poll, then receives a fresh update from the fixed owner. The next offset must be `102`. The inbox must finish with its encrypted payload cleared.
3. The Responses fixture requires the synthetic bearer, example model, fixed user text and streaming mode. It checks that SQLite already shows the corresponding task as `RUNNING`. It sends the first text delta and waits up to ten seconds for a writing update on the original progress card before completing the server-sent event stream.
4. The same card must become complete, lose its stop button and be followed by exactly one matching reply. A separate read-only SQLite connection checks integrity, source, owner, session mapping, endpoint revision reference, timestamps, final text, one `DONE` event and `reply_pending=0`. A tool event, duplicate request or deferred reply fails the check. Shutdown can cancel a pending empty poll after delivery.
5. The harness checks its own fixed `numbers.json` sum before and after the task. The synthetic assistant emits text only. It never requests shell, file, MCP or other tool execution. The scope covers integration and delivery. Model quality and live provider access remain untested.

The supervisor creates a private directory under `/tmp` and removes it on exit. The isolated worker gets a new `HOME`, `CODEX_HOME`, temporary directories and an explicit environment without inherited tokens, proxies or login state. Its local config disables updates, discovery, feedback and telemetry exporters. A Python audit hook restricts Gateway connections to the fixture port. **The network namespace contains the native CLI.** The hook alone cannot confine a native process. The runner accepts no input, URL, model or command arguments. It suppresses raw subprocess output and HTTP request logs.

## Troubleshooting

| Exit | What to check |
| --- | --- |
| `2` | Remove all command-line arguments. |
| `3` | Use Linux, a non-root worker and a namespace containing only `lo`. Bring `lo` up inside that namespace. |
| `4` | Check both distributions, the platform wheel and the bundled executable against the lock. |
| `5` | Inspect the isolated paths, SDK wrapper and provider or sandbox overrides. Keep the network guard enabled. |
| `6` | Gateway startup or the task failed. Check the version and run the local contract tests below. |
| `7`, `13` | Check the HTTP contract, then the Responses authorization, model, input and SSE request. |
| `8`, `14` | Check the live writing edit, terminal keyboard, recipient, reply and offset. |
| `9`, `10` | Inspect the [SQLite checks](../tests/offline_flow/check.py) and the fixed workspace self-check. |
| `11`, `12`, `130` | Check the timeout, worker, cleanup or interruption. Use a fresh run directory. |
| `15`, `16` | Check Gateway health or the exact first app-server version token. |

The following contracts also run on Windows with the locked environment. They exercise the HTTP protocol, real SDK notification parsing, progress rendering, SQLite and an intentionally denied app-server launch. They never start the CLI. Full acceptance still requires the separate Linux command.

```sh
python -IB -m unittest discover -s tests/offline_flow -t tests
```

## Production service in a disposable VM

For the Ubuntu 24.04 tool scenario, review the default failure and the distribution AppArmor profile procedure at the end of this guide before provisioning. Report the two configurations separately.

Start a fresh copy of the prepared guest for each scenario. Set `scenario=systemd` for the text turn. In a second clean guest, change that line to `scenario=systemd-tool` for the workspace check. Run at the root console and preserve the command's exit status.

```sh
set -eu
cd /srv/codex-tg-test
scenario=systemd
(umask 077 && set -C && hostname > /run/codex-tg-disposable)
unshare -n -- /bin/bash -eu -c '
  ip link set dev lo up
  exec /usr/bin/env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8 \
    /usr/bin/python3 -IB tests/offline_flow/systemd_guest.py "$1"
' offline "$scenario"
```

The [supervisor](../tests/offline_flow/systemd_guest.py) requires `systemd-detect-virt` to identify a VM and exclude containers, systemd as PID 1, cgroup v2, root-owned source with no group or world write access, and unused installation paths. `/run/codex-tg-disposable` is a one-use opt-in for this boot. It must be root-owned, mode `0600`, and contain this guest's hostname. The supervisor also requires a network namespace different from PID 1 with only `lo`. Stop if a prerequisite fails. Never spoof the checks.

### Offline wheels and disk space

Put `/srv/wheels` on the guest disk. The supervisor reads each ZIP directory and package metadata in place, then points the installer’s offline pip at that same directory. `/run` holds only small control files, synthetic settings and the runtime unit drop-in. It needs no space for a second wheel set. Allow disk space for the offline media, temporary unpacking and the installed virtual environment. Check the available capacity on each mount with `df -h /srv /tmp /opt /run`.

Root must own `/srv`, `/srv/wheels` and every wheel. Group and world write access are forbidden. Put exactly one regular `.whl` file per pinned package in the directory. The supervisor rejects symbolic links, hard links, subdirectories and extra files. Keep `SHA256SUMS` in `/srv/test-input` and leave the wheel directory unchanged after verification. The original filenames retain all platform tags.

### Required checks

1. The [synthetic settings](../tests/offline_flow/install.json) are copied unchanged into a root-owned `0600` file. Only trusted wheels in `/srv/wheels` are eligible. Supply exactly one per [locked package](../gateway/requirements.lock). Missing, duplicate or mismatched wheels fail the test. With pip indexes disabled and the installer's local test switches enabled, the real `installer/self_host.py` runs `preflight`, `install --auth api --bot-language en --config …` and `check`.
2. A runtime-only systemd drop-in under `/run` joins the service to that namespace and disables telemetry. The installed unit, entry point, execution policy and code stay intact. The unprivileged [server](../tests/offline_flow/installed_api.py) binds the synthetic Bot API and `/v1/responses` on `127.0.0.1:18765`. Health is on `127.0.0.1:17654`.
3. The owner ID is preset. Both the installer and the Gateway initially see an empty `url` and integer `pending_update_count=0` from `getWebhookInfo`. Only after installation, health, privilege and workspace checks pass and SQLite has no inbound updates or tasks does the supervisor open the gate. The first `getUpdates` poll after that gate returns an empty list. Only the next poll gets a fresh update. Owner-binding polls can never receive a task. The pending count is `1` until the `offset=102` acknowledgment returns it to `0`. An existing backlog blocks a preset-owner install. Never delete pending messages to pass the check.
4. On every accepted request, the supervisor independently reads the service database in read-only mode and requires `RUNNING`. It locates the actual bundled binary in the service cgroup, compares executable inodes and verifies the Gateway and CLI share the private namespace, `codex-tg` IDs, no extra groups, `NoNewPrivs=1` and zero capabilities. It checks the same main PID, zero restarts and private service directories. Final delivery must pass the durable checks above. The service must stop cleanly before the final receipt.
5. The default installed CLI can send one separate memory consolidation request. The fixture recognizes its no-tool envelope, returns HTTP 400, and reports `memory_requests_denied=0` or `1`. This request never receives simulated inference or counts toward the turn. A duplicate or an unrelated request fails the check. Only the fixed foreground model and prompt can receive SSE.

| Scenario | Required evidence |
| --- | --- |
| `systemd` | A single assistant SSE stream, no tool events, an unchanged empty workspace and `QA PASS SYSTEMD_TEXT`. |
| `systemd-tool` | The first SSE stream requests exactly `python3 -I -B checks.py` once. The second requires the same call ID, command, zero exit and a digest of the fresh synthetic input. SQLite must also contain the tool start and successful completion. The final receipt is `QA PASS SYSTEMD_TOOL`. |

The [workspace test](../tests/offline_flow/checks.py) checks the service identity, Python isolation flags, absence of selected credential variables and `2 + 3 + 5 = 10`. It reads only its own `numbers.json` fixture. Both files are root-owned, read-only and compared before and after the turn. The CLI executes the command under the installed workspace policy. No user-supplied command, path, URL, model or prompt is accepted. A blocked sandbox is a failure. Keep the OS and unit protections in place.

Require `QA bot=pending_zero first_poll=empty`, `QA service_stopped`, the scenario's PASS and exit `0` together. Record only the commit, media digest, OS version, sanitized statuses and exit code. Never attach raw arguments, HTTP payloads, journals, credential files or tool output. Power off and discard the VM after success or failure. Retry on a fresh copy.

| Additional exit | Meaning |
| --- | --- |
| `20` | `INCOMPLETE_WHEELS` means a package is missing. `INVALID_WHEEL_LOCK` or `INVALID_WHEEL` indicates a lock or package validation failure. `UNSAFE_WHEELHOUSE` covers directory, file type, size or permission errors. `WHEELHOUSE_IO` indicates a read failure. |
| `21`–`23` | Installer preflight, installation or check failed. |
| `24`–`25` | systemd control, identity, confinement, source or executable verification failed. |
| `26`–`28` | Fixture protocol, clean stop or guest runtime failure. |
| `29` | The tool request or result did not pass verification. |
| `30` | The sandbox denied the tool. The scenario failed. |

### Ubuntu 24.04 tool sandbox and the distribution AppArmor profile

**The default tool run failed with exit `30`.** Installation and service checks passed and the first Responses request arrived. `SANDBOX_LOOPBACK_DENIED` then indicated an `RTM_NEWADDR` denial while configuring loopback inside the tool sandbox. A separate run with only `bubblewrap` added also exited `30` with `SANDBOX_DENIED`. Keep both failures in the results. The records do not isolate a single cause for the initial denial.

**Among the Ubuntu 24.04 configurations tested, only the run with the additional stock distribution profile loaded passed `systemd-tool`.** Record the default result first. Use a fresh disposable Ubuntu 24.04 VM for the steps below. Run them as the guest administrator. The `qa` account needs no sudo privileges. Never apply these steps to the host or an existing server.

1. During dependency preparation, install both packages from Ubuntu’s official APT repositories. The tested amd64 versions were `bubblewrap` `0.9.0-1ubuntu0.3` and `apparmor-profiles` `4.0.1really4.0.1-0ubuntu0.24.04.9`. The disconnected run used official `.deb` files downloaded in advance through APT, verified by SHA-256 in the guest and installed with `dpkg -i`. For a guest provisioned directly through APT, use the following commands.

```sh
set -eu
systemd-detect-virt --quiet --vm
test "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1
sudo apt install --no-install-recommends bubblewrap apparmor-profiles
```

2. Disconnect external networking. In the same disposable VM, confirm the global restriction is `1`, load the unmodified distribution profile into the running kernel, verify both profiles are in `enforce` mode and recheck the global restriction. Stop if any check fails.

```sh
set -eu
systemd-detect-virt --quiet --vm
test -x /usr/bin/bwrap
test -r /usr/share/apparmor/extra-profiles/bwrap-userns-restrict
test "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1
sudo apparmor_parser -r /usr/share/apparmor/extra-profiles/bwrap-userns-restrict
sudo grep -Fxq 'bwrap (enforce)' /sys/kernel/security/apparmor/profiles
sudo grep -Fxq 'unpriv_bwrap (enforce)' /sys/kernel/security/apparmor/profiles
test "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" = 1
```

3. During the same boot, follow the production service procedure above with `scenario=systemd-tool`. Require the same workspace policy, loopback-only network, service privileges, two requests, tool digest and SQLite receipt. Require `QA PASS SYSTEMD_TOOL` and exit `0`. Label the result as using the distribution profile. A successful text turn cannot satisfy the tool check.

Loading the profile changes the guest’s active kernel policy. Do not copy it into `/etc/apparmor.d` or enable it at boot. Keep AppArmor, the global restriction, the sandbox and service privileges intact. Power off and discard the VM after the run.

### Debian 12 with limited memory

The same working-tree snapshot also passed `systemd-tool` on a Debian 12 guest with 1792 MiB of RAM. That run used 20 checksum-verified wheels directly from `/srv/wheels` without the Ubuntu-specific steps. Both passing runs verified the real `0.173.0` SDK and CLI, zero service capabilities, an unchanged workspace and final delivery. Results cover only that snapshot and those environments. Repeat acceptance for the pinned commit.
