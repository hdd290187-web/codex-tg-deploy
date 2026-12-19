# Contributing to Codex TG

[简体中文](CONTRIBUTING.zh-CN.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Security policy](SECURITY.md) · [Third-party notices](THIRD_PARTY_NOTICES.md)

English and Chinese are both welcome. A small, reproducible bug report, a tested correction to a command example or a clearer translation is a useful first contribution. For a stable starting point, check out [v4.0.0](https://github.com/hdd290187-web/codex-tg-deploy/releases/tag/v4.0.0). Identify the revision you tested with `git rev-parse HEAD` and mention any local changes.

[Setup](#run-a-first-check) · [Tests by area](#match-the-change-to-the-tests) · [CI](#reproduce-the-quality-workflow) · [Review](#propose-and-review-a-change) · [Release rehearsal](#rehearse-a-gateway-release-locally)

## Before sharing anything

- For a public [bug report](.github/ISSUE_TEMPLATE/01-bug.yml), give the component, OS and architecture, Python and relevant engine or browser versions, language, installation or upgrade path, minimal steps, expected result and actual result. For a [feature request](.github/ISSUE_TEMPLATE/02-feature.yml), describe the blocked task and one observable acceptance check. Search existing reports first.
- For a suspected vulnerability, follow [SECURITY.md](SECURITY.md). Keep details offline until a private channel is verified. Never put sensitive details in a public issue, pull request, commit or screenshot. Remove tokens, one-time commands, private URLs, cookies, user and chat IDs, prompts, personal paths and secrets. Share only short, redacted excerpts. Keep databases, uploads, backups, signing keys and release packages out of Git.
- The project uses the [MIT License](LICENSE) for its own work. Only submit material you have the right to contribute under those terms. Identify any [third-party material](THIRD_PARTY_NOTICES.md), its origin, terms and required notices. Flag uncertain rights for review before merging. Calling a separately installed tool and redistributing it have different requirements.

## Run a first check

Use a clean checkout and a disposable environment without personal CLI logins, provider keys or service configuration. Work from the repository root. Check `git --version` first. The first test suite applies a sample patch in a temporary repository. These Bash examples use Python 3.12. On Windows use `py -3.12 -m venv .venv` and `.venv\Scripts\python.exe` for the Python steps. Run the Linux checks in an isolated Linux environment.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements-center.lock -r gateway/requirements.lock -r requirements-dev.lock
.venv/bin/python -m pip check
.venv/bin/python -m pytest tests/test_command_reference.py tests/demo/
```

The first checks compare both quick references with the real command registry and exercise a simulated Bot and engine in both languages. The demo runs the sample tests before and after a fix in a temporary copy. Expect `test_blank_fields` to fail in that copy initially and all three sample tests to pass after the fix. The outer pytest run should succeed. To try the same exercise in a browser, run `.venv/bin/python scripts/demo.py`, open the printed loopback URL and use **Stop demo** or Ctrl+C to finish.

Reuse the project’s fakes and pytest `tmp_path`. Use synthetic identities, fresh temporary test keys and isolated loopback ports. Never point tests at a real Bot, webhook, paid model endpoint, production database or running service. Package downloads, dependency audits and installer checks can require network access. Keep credentials and personal data out of those environments.

## Match the change to the tests

### Telegram commands

Check [the registry](gateway/codex_tg/router/context.py), [routing](gateway/codex_tg/router/commands.py), [message handling](gateway/codex_tg/app.py) and callbacks. Update both help catalogs and the [English](docs/telegram.md) and [Chinese](docs/telegram.zh-CN.md) references. Give each supported command one table row and mark menu entries with ★. Include working examples of all four `/goal` options, `/update check` and each update mode. Exercise old buttons, owner checks, cross-topic isolation, expiry and repeat clicks.

```bash
.venv/bin/python -m pytest tests/test_command_reference.py tests/gateway/test_commands_callbacks.py \
  tests/gateway/test_telegram_command_safety.py tests/gateway/test_telegram_workspaces.py \
  tests/gateway/test_telegram_i18n.py \
  tests/gateway/test_commander_flow.py tests/gateway/test_router_callbacks_and_ops.py
```

### Web and translations

Update templates, static assets and both [Web catalogs](deployment-center/codex_deploy/locales). Match keys, named placeholders and formatting in `en` and `zh-CN`, including [Gateway](gateway/codex_tg/locales), [updater](gateway/codex_tg/updater/locales) and [release tool](release-tools/locales) messages where affected. Preserve user text, command names, `callback_data`, links, API codes and stored enum values. Check fallback, escaping and concurrent users. Keep Telegram callback payloads within 64 UTF-8 bytes and test long messages across chunk boundaries. Run `tests/center/` and `tests/e2e_web/`. Inspect both languages at 360, 390, 768 and 1440 px, keyboard navigation, themes, errors, unsaved changes and console output.

### Storage and migration

Review [Gateway migrations](gateway/codex_tg/storage/migrations.py) and the [center database](deployment-center/codex_deploy/db.py) separately. Use synthetic fresh and legacy fixtures. Test repeat startup, interrupted migration, rollback with matching code and data, permissions, credentials, history and locale retention. Run `tests/gateway/test_storage_migrations.py`, `tests/gateway/test_migrate_helper.py`, `tests/center/test_db_v241_migration.py` and the installer matrix. Document incompatible changes, backup requirements and recovery limits.

### Engines and jobs

Keep defaults and validators in [config_defaults.py](gateway/codex_tg/config_defaults.py). Test actual launch arguments and environment, Codex alone, optional Claude, custom endpoints, directory boundaries, file delivery, restart and explicit retry. Start with `tests/gateway/test_engine_policy.py` and `tests/gateway/test_task_recovery.py`. Never silently grant broader permissions, forward keys to a new endpoint or replay work with possible side effects.

### Compatibility and dependencies

Keep Python 3.10 compatibility. Follow [pyproject.toml](pyproject.toml) for Ruff’s `py310` target and module-specific strict mypy checks. Use `from __future__ import annotations` and `timezone.utc`. For string enums inherit from `str` and `Enum`. On 3.10 use `tomli` as a fallback for `tomllib`. Keep service definitions under `gateway/systemd/` and `deployment-center/systemd/`. The Web process must not read the release private key or write to the releases directory. Keep template signing separate from release signing. Exercise Bot verification and webhook takeover as separate actions with simulated Telegram responses.

Update only relevant pins in [Gateway](gateway/requirements.lock), [center](requirements-center.lock) and [development](requirements-dev.lock) locks. After editing the center lock, copy it to `deployment-center/requirements.txt` so GitHub can read that directory on its own. `scripts/check_project.py` checks that the two files match. Pin `openai-codex` and `openai-codex-cli-bin` to the same version, review the baseline and update compatibility tests together. Explain dependency changes, review transitive changes and notices, then install all three locks together in fresh environments on both Python versions. Avoid replacing them with a workstation-wide freeze.

## Reproduce the quality workflow

[quality.yml](.github/workflows/quality.yml) runs on pushes and pull requests targeting `main` or `v3.0`, and on manual dispatch. Use a fresh environment per job. The following commands assume the three locks are installed. Stop on a failed check and record the failure.

### Static checks and repository checks

Use Python 3.12, Bash and ShellCheck. Run all four static mypy checks on Linux, targeting Python 3.10 and 3.12 on both Linux and Windows. Report any Windows runtime tests separately.

```bash
.venv/bin/ruff check .
.venv/bin/mypy --platform linux gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/mypy --platform linux --python-version 3.10 gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/mypy --platform win32 gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/mypy --platform win32 --python-version 3.10 gateway/codex_tg/ deployment-center/codex_deploy/ release-tools/
.venv/bin/python -m compileall -q gateway/ deployment-center/ release-tools/ scripts/ installer/ examples/
shell_files=(installer/*.sh tests/installer_matrix/*.sh tests/installer_matrix/fake-systemctl)
for script in "${shell_files[@]}"; do bash -n "$script" || exit 1; done
shellcheck "${shell_files[@]}"
.venv/bin/python scripts/secret_scan.py --tracked
.venv/bin/python scripts/check_project.py
```

The tracked scan misses new files until Git tracks them. Use `scripts/secret_scan.py --working` with the same interpreter to include non-ignored new files and `--staged` to check the index. Review the diff and images manually too. `scripts/check_project.py` checks project resources, metadata and documentation.

Run `pip-audit` in a separate temporary environment. Audit both runtime locks and the installed project environment before adding browser tools. Dispose of the audit environment afterwards.

```bash
audit_dir=$(mktemp -d) || exit 1
python3.12 -m venv "$audit_dir"
"$audit_dir/bin/python" -m pip install --upgrade pip pip-audit
"$audit_dir/bin/pip-audit" -r gateway/requirements.lock --no-deps
"$audit_dir/bin/pip-audit" -r requirements-center.lock --no-deps
site_pkgs=$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
"$audit_dir/bin/pip-audit" --path "$site_pkgs"
```

### Runtime and browser checks

Repeat setup and `pip check` with Python **3.10 and 3.12** in separate clean checkouts or jobs. Use `python3.10 -m venv .venv` for the 3.10 job. Run this command in each. The 80% coverage gate includes branches across the Gateway and Deployment Center. Keep the threshold and existing assertions intact.

The suite invokes the pinned Codex CLI in its workspace sandbox without a provider login. Ubuntu 24.04 may block loopback setup with `RTM_NEWADDR`. Check the [disposable VM procedure](docs/offline-flow.md) and keep the system restriction enabled. The hosted CI job loads Ubuntu’s packaged `bwrap-userns-restrict` profile when required. It does so before checkout. The same tests and assertions run on both Python versions.

```bash
.venv/bin/python -m pytest --ignore=tests/e2e_web --cov --cov-report=term-missing --cov-fail-under=80
```

After the coverage gate, CI also runs one [offline CLI check](docs/offline-flow.md) on each Python version. It starts the real pinned CLI with loopback fixtures for Telegram and model responses. Run as an ordinary user on a disposable Linux runner with Git, `ip`, `unshare`, `runuser` and non-interactive `sudo`. This command brings up only loopback in a new network namespace and returns to the original user before running the test.

```bash
sudo -n unshare --net -- /bin/bash -ec '
  ip link set dev lo up
  exec /usr/sbin/runuser -u "$1" -- "$2" -IB tests/offline_flow/run.py
' bash "$(id -un)" "$PWD/.venv/bin/python"
```

Require exit code 0 and `PASS OFFLINE_FLOW`. If privileges or network isolation are unavailable, report this step separately as blocked. Keep isolation enabled even when pytest passes.

For browser tests, CI adds Playwright on Python 3.12 and installs Chromium with OS dependencies. Use a disposable Linux runner because `--with-deps` can install system packages. Check that the browser cases actually ran.

```bash
.venv/bin/python -m pip install playwright==1.65.3
.venv/bin/playwright install --with-deps chromium
.venv/bin/python -m pytest tests/e2e_web/ -v
```

### Installer checks

Use a disposable Docker runner with full Git history for the pinned 3.2.0 fixture. Run the repository harness. Never run `run_scenario.sh` directly on a workstation. The cases write system paths and create service accounts in the guest.

```bash
bash tests/installer_matrix/run_matrix.sh --os ubuntu:22.04,ubuntu:24.04,debian:12 --scenarios A,B,C,D,E,F,G,H
```

CI splits those **24 cases** by distribution. A covers fresh installation, B legacy overwrite, C integrity rejection, D automatic rollback, E in-place migration from 2.4.1, F upgrade from 3.2.0, G standalone installation with an API key and H interactive source installation with a private Bot challenge. Docker uses `fake-systemctl`. Report real systemd runs separately using the [disposable guest procedure](tests/installer_matrix/README.md).

## Propose and review a change

1. When authorized to make changes, work on a focused branch from the intended base. For a fix, reproduce the failure on that base with a small test or documented sequence. Keep the change focused, repeat the same check and run the affected suites. Preserve the previous behavior in regression tests where compatibility matters.
2. Check the target branch and review `git diff --check` and the complete diff, including new files. Follow the [pull request template](.github/PULL_REQUEST_TEMPLATE.md). Include the rationale, base revision, environment, exact steps, expected and observed results, commands and outcomes. Mark skipped, blocked or unrun checks with reasons. For UI changes include redacted examples in both languages. Explain migration, privilege changes, rollback and any data that recovery cannot restore. Update both language versions of affected docs and the [Unreleased notes](CHANGELOG.md) for user-visible changes.
3. Maintainers should reproduce the report independently on the base, inspect the diff before executing it and repeat the reproduction on the proposed revision in a fresh, unprivileged sandbox. Use no signing or deployment secrets. Check negative cases, legacy data, both languages, packaging, attribution and recovery. Compare logs and CI results with the exact revision under review. Record remaining risks and request missing evidence before merging.

## Rehearse a Gateway release locally

Release preparation is a separate maintainer task. Reconcile `VERSION`, `pyproject.toml`, both package `__version__` values, installer assumptions and the changelog. Keep the candidate under **Unreleased**. Update [Gateway](release-tools/gateway-files.txt) and [center](release-tools/center-files.txt) file lists when runtime files change. Check that extracted artifacts load both catalogs. A missing, unexpected or sensitive file warrants investigation.

Maintain the `gateway-notes` comment immediately below the current release heading in the [changelog](CHANGELOG.md). Write one plain-text line per language, starting with `[en]` then `[zh-CN]`, each followed by a space. Keep both lines together within 800 characters, including labels and the newline. Cover backup and rollback requirements and keep the full changelog outside the comment. Run `tests/center/test_release_tools.py` and `tests/center/test_release_integrity.py` to verify signed manifests, both previews and older single-language notes.

After the full checks above, use a clean disposable checkout with browser dependencies installed. This Bash example keeps two disposable Ed25519 key pairs, output and version metadata outside the checkout. Stop on error. Never use live keys, upload rehearsal artifacts or make clients trust these keys.

```bash
scratch=$(mktemp -d) || exit 1
version=$(cat VERSION)
.venv/bin/python release-tools/bootstrap_keys.py --keys-dir "$scratch/keys"
.venv/bin/python release-tools/release.py release --version "$version" \
  --version-file "$scratch/VERSION" --keys-dir "$scratch/keys" --release-dir "$scratch/output"
.venv/bin/python release-tools/release.py verify --require-runtime --keys-dir "$scratch/keys" --release-dir "$scratch/output"
.venv/bin/python scripts/secret_scan.py --archive "$scratch/output/codex-tg-$version.tar.gz"
```

`release` runs its own checks and writes local files. `verify` checks the signed `latest.json`, its versioned counterpart, the archive name, size and SHA-256 digest. `--require-runtime` also checks installer entry points, package versions, catalogs, SDK and CLI pins and the template public key. The Gateway archive limit is 500 KiB. Record the version, revision, digest and test results, then dispose of the rehearsal environment. Treat a version as immutable. `activate` changes local release pointers and is unnecessary for verification. Component manifests have a separate workflow. Keep publication on hold until rights, review, migration and verification are resolved and release authorization is explicit.
