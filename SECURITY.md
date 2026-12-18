# Security policy · 安全政策

## Reporting a vulnerability

**Keep details out of public issues, pull requests, commits and screenshots.** A bug that lets someone run a task as another user, cross a workspace boundary, read a token or bypass an update check belongs here. Only reproduce it on systems you control with synthetic data.

1. Check the [repository Security page](https://github.com/hdd290187-web/codex-tg-deploy/security). On 2026-12-18 GitHub private vulnerability reporting was disabled for this repository. No alternative private project address has been verified.
2. If [Advisories](https://github.com/hdd290187-web/codex-tg-deploy/security/advisories) now offers **Report a vulnerability**, use that private form. Check the repository name and visibility before submitting. See [GitHub’s reporting instructions](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately).
3. If the button is absent, keep the report offline. If you are comfortable making your GitHub identity public, you may open [Issues](https://github.com/hdd290187-web/codex-tg-deploy/issues), select **New issue** and choose **Request a private contact**, if available. Otherwise, ask only “Please provide a private reporting channel.” Do not name the affected component, people or symptoms. Wait for a maintainer to document a verifiable channel here. Ignore unsolicited requests for credentials or files.

Once a private route is verified, share the affected version or commit, installation method, minimum permissions needed, expected and observed behavior, impact, and the smallest safe reproduction. Include only a short, redacted excerpt if necessary. Remove Bot tokens, API keys, one-time commands, webhook URLs, cookies, signing material, hostnames, personal paths, chat IDs and message content. Never attach live configuration, databases, backups or entire logs.

If credentials may already be exposed, stop affected jobs, restrict access and revoke or rotate them with the issuing service. Remove exposed material where possible. Editing a public post cannot invalidate a copied secret. For an unsafe update, pause rollout and preserve the last verified installation. Do not disable signature verification.

Report the exact version even if it is old. No fixed support window, backport schedule or response time is promised. Coordinate disclosure privately before publishing reproduction details. For harassment or other conduct concerns, see the [code of conduct](CODE_OF_CONDUCT.md).

## 报告安全漏洞

**请勿在公开 Issue、拉取请求、提交或截图中披露漏洞细节。** 例如，能冒用他人身份执行任务、跨工作区读取文件、取得令牌或绕过更新校验，都属于安全问题。只在自己有权测试的隔离环境里用合成数据复现。

1. 查看[仓库安全页](https://github.com/hdd290187-web/codex-tg-deploy/security)。截至 2026-12-18，本仓库尚未启用 GitHub 私密漏洞报告，也没有经核实的其他项目私密联系方式。
2. 如果[安全公告页](https://github.com/hdd290187-web/codex-tg-deploy/security/advisories)已出现 **Report a vulnerability** 按钮，请确认仓库名称和可见性，再通过该私密表单报告。参见 [GitHub 报告说明](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/report-privately)。
3. 没有按钮时，请将报告留在本地。如果愿意公开自己的 GitHub 身份，可在 [Issues](https://github.com/hdd290187-web/codex-tg-deploy/issues) 选择 **New issue**，再选「请求私密联系方式」。没有该选项时，只写「请提供私密报告渠道」。不要提及组件、当事人或现象。等待维护者在此公布可核验的渠道。请勿应陌生人要求提供凭据或文件。

确认私密渠道后，可提供受影响版本或提交、安装方式、所需最低权限、预期与实际表现、影响及最小安全复现步骤。确有必要时仅附简短的脱敏片段。删除 Bot 令牌、API 密钥、一次性命令、webhook 地址、Cookie、签名材料、主机名、个人路径、聊天标识及消息内容。请勿附上真实配置、数据库、备份或整份日志。

怀疑凭据泄露时，请暂停相关任务、限制访问，到签发服务撤销或轮换凭据，并尽可能移除公开内容。编辑帖子无法使已复制的凭据失效。怀疑更新有问题时暂停部署，保留上次验证通过的安装，切勿关闭验签。

即使版本较旧，也请注明准确版本。项目未承诺固定支持期限、旧版修复安排或响应时限。在公开复现细节前，请先私下协调披露。骚扰等社区行为问题请参阅[行为准则](CODE_OF_CONDUCT.md)。
