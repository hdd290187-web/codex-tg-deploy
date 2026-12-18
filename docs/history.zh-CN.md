# 中文历史手册与迁移索引

[中文首页](../README.zh-CN.md) · [当前文档](README.zh-CN.md) · [English guides](README.md) · [变更记录](../CHANGELOG.md)

[原版中文长手册](https://github.com/hdd290187-web/codex-tg-deploy/blob/3b5c31342b465761321219bfbce16b7967db15cf/README.md)固定到 3.2.0 发布后的文档修订，保留旧命令、架构图、部署过程和排障说明。需要核对发布当时的源码时，请看 [v3.2.0](https://github.com/hdd290187-web/codex-tg-deploy/tree/v3.2.0)。旧版设计、进度记录和历史操作环境留在 Git 中，源码发布包不包含两份历史运维笔记。

**历史命令只供比对。** 旧手册曾假设特定站点、root 主目录、默认全权执行和已配置的中转服务。切勿照抄旧下载地址、远程提权命令、手工软链接回滚或个人凭据路径。新装和升级请使用对应版本的操作指南。

| 旧手册章节 | 当前入口与变化 |
| --- | --- |
| 1–2 架构与双引擎 | [信任边界](architecture.zh-CN.md)。Gateway 仍独立运行，默认使用专用服务账户和受限工作区。Codex 可以单独启用，Claude Code 可选。 |
| 3–5 Telegram、命令和可靠性 | [命令速查](telegram.zh-CN.md)。保留私聊目录会话、话题队列、批量文件、进度卡和长任务。普通指令、旧别名和恢复路径分别列出。 |
| 6 部署中心和组件巡检 | [多机部署](center.zh-CN.md)。区分版本签名、配置模板签名、组件巡检与一次性安装，已有中心请先阅读数据迁移步骤。 |
| 7 安装与更新 | [单机安装](../installer/README.zh-CN.md)和[受管升级](operations.zh-CN.md)。新用户可直接从自己审阅的源码开始。旧版有签名中心的用户沿用已核实的信任链。 |
| 8–9 排障、目录和回滚 | [运维手册](operations.zh-CN.md)。先检查版本与服务身份，再决定恢复配置还是整套安装。旧版程序与新版数据库不可混用。 |
| 10 开发与质量检查 | [贡献指南](../CONTRIBUTING.zh-CN.md)、[安装矩阵](../tests/installer_matrix/README.md)、[离线 CLI 验收](offline-flow.zh-CN.md)和[性能测量](performance.zh-CN.md)。 |

首次升级前，单独备份主机与项目，确认没有待投递文件或未完成任务。原有中文工作区保留语言和时区偏好。原来位于新根目录以外的项目需要复制到允许的目录，再用 `/cd` 选择。先用[维护样例](../examples/maintenance/README.zh-CN.md)核对执行与文件回传，再处理实际项目。
