# Codex TG guides

[简体中文](README.zh-CN.md) · [Project home](../README.md) · [Changes](../CHANGELOG.md)

**New here?** [Try the local demo](demo.md), then [repeat the maintenance exercise](../examples/maintenance/README.md) by hand. The demo needs no Bot, paid provider or administrator access. For a real task, start with a dedicated Linux host and your own Bot.

| I want to… | Read |
| --- | --- |
| Run one Gateway | [Preflight, Bot verification, owner binding, Codex sign-in and optional Claude Code](../installer/README.md) |
| Understand what leaves my machine | [Architecture, authentication, default permissions and configuration](architecture.md) |
| Work from a phone | [Telegram commands, Topics, queues, files, language and time zone](telegram.md) |
| Recover or change a host | [Key rotation, migration, backups, signed updates, rollback, troubleshooting and removal](operations.md) |
| Distribute signed releases to several hosts | [Optional Deployment Center, HTTPS, templates, release signing and restore](center.md) |
| Verify the real CLI without paying for inference | [One loopback-only Codex turn with simulated external responses](offline-flow.md) |
| Estimate resource use | [Repeatable idle, startup and concurrent task measurements](performance.md) |
| Test an installation or contribute a change | [Installation scenarios](../tests/installer_matrix/README.md) and [contributor guide](../CONTRIBUTING.md) |

## Reference and reporting

- [Security reporting](../SECURITY.md) · [Code of conduct](../CODE_OF_CONDUCT.md) · [Third-party notices](../THIRD_PARTY_NOTICES.md)
- [Gateway packages](../gateway/requirements.lock) · [Center packages](../requirements-center.lock) · [Development tools](../requirements-dev.lock) · [Quality workflow](../.github/workflows/quality.yml)
- [Earlier Chinese manuals](history.zh-CN.md) describe earlier versions. Check the version before using any operational command.
