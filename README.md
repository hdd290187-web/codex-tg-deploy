# Codex TG

**Manage coding agents on your own server from Telegram.** Send a maintenance task, follow one live progress card and get a test report back in the same chat.

[简体中文](README.zh-CN.md) · [Install on Linux](installer/README.md) · [Telegram commands](docs/telegram.md) · [Upgrade from v3](docs/operations.md) · [Contribute](CONTRIBUTING.md) · [MIT License](LICENSE)

## Try it locally

From the root of this checkout, with [uv](https://docs.astral.sh/uv/) installed, run one command as an ordinary user.

```sh
uv run --no-project --python 3.12 --with-requirements requirements-center.lock python -IB -X utf8 scripts/demo.py
```

Open the printed `127.0.0.1` address and choose **Submit task**. Watch one of three tests fail, review the one-line fix and download the report after all three pass. **Telegram and the agent are simulated.** Python actually runs both test suites in a temporary copy. The first run may download Python and packages. The exercise itself makes no external requests and needs no account or key. **Stop demo** or Ctrl+C cleans up. It also stops after 15 minutes.

![Running local demo with the edited Telegram card, failing and passing checks, actual diff, and report](docs/assets/demo-en.png)

[Use Python without uv](docs/demo.md) · [Inspect the sample and reproduce the result](examples/maintenance/README.md) · [See the Chinese interface](docs/assets/demo-zh-CN.png)

## Choose a setup

| You want to… | Start here | What you need |
| --- | --- | --- |
| See the workflow on a laptop | [Local demo](docs/demo.md) | Python 3.10+ and the Center dependencies, or the command above |
| Run tasks on a server you control | [One Gateway](installer/README.md) | A dedicated systemd Linux host, a Telegram Bot, an owner account and a configured engine |
| Manage signed releases on several machines | [Optional Deployment Center](docs/center.md) | Your own HTTPS endpoint, signing keys and an administrator |

**[v4.0.0](https://github.com/hdd290187-web/codex-tg-deploy/releases/tag/v4.0.0) has been released.** Older versions used a different service account and execution policy. If you already run a Gateway, read [migration and recovery](docs/operations.md) before changing any files. Use the instructions that match your checkout, which may differ from the published release.

### Run your first real task

1. Review the [standalone installer](installer/self_host.py) and [locked Gateway dependencies](gateway/requirements.lock). On a dedicated Ubuntu 22.04/24.04 or Debian 12 host, run `python3 -I installer/self_host.py preflight` from the repository root. The [install guide](installer/README.md) lists prerequisites, platforms and conflict checks.
2. Create a dedicated Bot with `@BotFather`. **Choose authentication before the first installation.** For Codex CLI sign-in, run `sudo python3 -I installer/self_host.py install`. For an official API key, run `sudo python3 -I installer/self_host.py install --auth api` instead. Use the hidden prompts. An existing webhook requires a separate takeover decision.
3. Complete the private owner challenge. Messages up to and including the challenge are not run as tasks. If using CLI login, complete [device sign-in as the service user](installer/README.md). Check local health and send `/status` in private chat. Model access and credit remain unverified. Already installed? [Change credentials on the host](docs/operations.md).
4. [Copy the sample into a disposable workspace](examples/maintenance/README.md), select it with `/cd` and ask Codex to reproduce `test_blank_fields`. Verify the report locally and receive it with `/sendfile`. **Real inference can cost money and share project content with the provider.**

Codex can run on its own. Claude Code is optional and needs its own CLI and credentials. Use the provider's default Codex model or select one in `/models`. Unknown capabilities stay unverified. For custom endpoints, supply a separate key for that exact service. Review [authentication and permissions](docs/architecture.md) before choosing a provider.

## Work from Telegram

- **Keep projects separate.** A private chat remembers sessions by directory and engine. Each topic in an authorized group has its own queue, directory and preferences. Only the bound owner can direct the bot. Group members may see results.
- **Check work in progress.** Open `/tasks`, reply to a running card to steer where supported, or use `/goal` for a longer task. Check `/context` for reported usage. For provider-side spending limits, use your provider's controls.
- **Move files deliberately.** Use `/batch` and `/run` for related uploads. Use `/files` to check outgoing receipts. If delivery fails, resend the file without rerunning the agent.
- **Recover carefully.** Queued work survives a restart. Work that might already have run is marked interrupted. Inspect the workspace before confirming `/retry`. A restored snapshot cannot reverse changes to a project or a third-party service.
- **Choose a language.** `/language en`, `/language zh-CN` and `/timezone UTC` apply to the current workspace. The Web interface has separate language and theme settings. Existing Chinese workspaces keep their preferences.

## Trust and limits

The Gateway runs as `codex-tg`, with a default workspace under `/var/lib/codex-tg/workspaces`. Only the machine administrator can grant and revoke full execution. The installer and signed updater have separate administrative duties. A project can contain code and instructions that influence an agent. Start with a trusted, disposable copy and keep unrelated data off the host. Topic routing is not a security boundary between mutually untrusted tenants.

The optional Center distributes signed artifacts and templates. Tasks and live agent sessions run on each Gateway. There is no required hosted control plane, invitation or author-operated service.

[Architecture and data flow](docs/architecture.md) · [Backups, troubleshooting and removal](docs/operations.md) · [Performance measurements](docs/performance.md) · [All guides](docs/README.md)

## Project status

Codex TG is an independent community project. It is not affiliated with or endorsed by OpenAI, Anthropic or Telegram. The project’s own code, documentation and artwork are covered by the [MIT License](LICENSE). Keep its copyright and permission notice when redistributing the software. [Third-party materials](THIRD_PARTY_NOTICES.md), external CLIs and services retain their own terms.

[Changelog](CHANGELOG.md) · [Contribution guide](CONTRIBUTING.md) · [Security reporting](SECURITY.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Historical Chinese documentation](docs/history.zh-CN.md)
