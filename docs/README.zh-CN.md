# Codex TG 文档

[English](README.md) · [项目首页](../README.zh-CN.md) · [变更记录](../CHANGELOG.md)

**第一次使用**，可以先[启动本机演示](demo.zh-CN.md)，再按[维护样例](../examples/maintenance/README.zh-CN.md)手工复现。演示不需要 Bot、付费账户或管理员权限。要执行真实任务，再准备一台独立的 Linux 主机和自有 Bot。

| 目标 | 入口 |
| --- | --- |
| 单机运行 Gateway | [预检、验证 Bot、绑定所有者、Codex 登录与可选 Claude Code](../installer/README.zh-CN.md) |
| 了解哪些数据会离开机器 | [架构、认证、默认权限和配置](architecture.zh-CN.md) |
| 用手机处理任务 | [Telegram 命令、话题、队列、文件、语言和时区](telegram.zh-CN.md) |
| 恢复或维护主机 | [换绑、迁移、备份、签名升级、回滚、故障排查与卸载](operations.zh-CN.md) |
| 为多台主机分发签名版本 | [可选部署中心、HTTPS、模板、签发和恢复](center.zh-CN.md) |
| 不调用付费模型验证真实 CLI | [仅使用回环网络的 Codex 任务，外部响应由本机模拟](offline-flow.zh-CN.md) |
| 估算资源开销 | [复现空闲、启动和并发任务测量](performance.zh-CN.md) |
| 测试安装或贡献改动 | [安装场景](../tests/installer_matrix/README.md)和[贡献指南](../CONTRIBUTING.zh-CN.md) |

## 参考与反馈

- [安全报告](../SECURITY.md) · [行为准则](../CODE_OF_CONDUCT.md) · [第三方声明](../THIRD_PARTY_NOTICES.md)
- [Gateway 依赖](../gateway/requirements.lock) · [部署中心依赖](../requirements-center.lock) · [开发工具](../requirements-dev.lock) · [质量检查](../.github/workflows/quality.yml)
- [中文历史手册](history.zh-CN.md)保留旧版本的设计和操作记录。执行命令前请先核对版本。
