# 本地演示

[English](demo.md) · [首页](../README.zh-CN.md) · [手动复现样例](../examples/maintenance/README.zh-CN.md)

**目标**为跟踪一条普通消息从排队、更新进度卡，到验证代码改动、下载报告的全过程。无需 Telegram Bot、服务商账号、管理员权限或 VPS。请在打开浏览器的同一台电脑上运行可信源码。

## 启动

进入仓库根目录，任选以下一种方式运行[启动器](../scripts/demo.py)。

**已安装 uv** 时，一条命令即可选择 Python 并在隔离环境中安装[演示依赖](../requirements-center.lock)。首次运行可能需要下载软件包。

```sh
uv run --no-project --python 3.12 --with-requirements requirements-center.lock python -IB -X utf8 scripts/demo.py --lang zh-CN
```

**使用 Python 3.10 及以上版本**时，首次运行先创建独立虚拟环境。请选择尚未使用的 `.venv-demo` 目录。自动化测试覆盖 Python 3.10 和 3.12。

```sh
python3 -m venv .venv-demo
.venv-demo/bin/python -m pip install -r requirements-center.lock
.venv-demo/bin/python -IB -X utf8 scripts/demo.py --lang zh-CN
```

**Windows PowerShell** 可直接运行以下命令，无需激活脚本或修改执行策略。

```powershell
py -3.12 -m venv .venv-demo
.\.venv-demo\Scripts\python.exe -m pip install -r requirements-center.lock
.\.venv-demo\Scripts\python.exe -IB -X utf8 scripts\demo.py --lang zh-CN
```

当前 Python 环境已有依赖时，直接运行 `python -IB -X utf8 scripts/demo.py --lang zh-CN`。

## 如何验收

1. 打开终端打印的**完整** `http://127.0.0.1:…/` 地址。端口自动选择。未指定语言时默认读取浏览器偏好，也可点击 **English** 切换，或用 `--lang en`、`--lang zh-CN` 指定启动语言。
2. 点击**提交任务**。固定的空白标签修复请求会经过网关消息路由、工作区调度、SQLite 存储和进度渲染。模拟 Telegram 接收同一张进度卡的更新。刷新页面不会重复提交任务。
3. 展开**测试输出**。首轮应看到 `test_blank_fields` 失败，退出码为 `1`。模拟代理应用预先写好的一行补丁。第二轮退出码为 `0`，三项测试全部通过。补丁由演示程序提供，Python 解释器真实执行了两轮[测试](../examples/maintenance/checks.py)。
4. 核对改动后点击**下载报告**。网关扫描文件、生成不可变副本并检查模拟投递回执。下载内容来自本机模拟接收端。进入下载目录，Linux 运行 `sha256sum codex-tg-demo.txt`，Windows 运行 `Get-FileHash .\codex-tg-demo.txt -Algorithm SHA256`，将结果与页面上的 SHA-256 比较。每次测试耗时和报告摘要可能不同。

切换界面语言后，已提交的消息、进度卡、回复和报告仍使用提交时的语言。

5. 点击**停止演示**并确认，或在终端按 Ctrl+C。正常退出会清除临时工作区、数据库、测试密钥、日志和投递副本。你保存的报告、虚拟环境和软件包缓存会保留。仅关闭标签页时，服务会运行至超时。默认 900 秒后自动退出，`--timeout` 可设为 1–3600 秒。重新启动即可再试一次。

演示复用了部署中心的真实启动流程和签名模板缓存，只在回环地址上开放演示所需的路由。它校验同源请求，只接受固定操作，无法输入命令、附件、路径或模型凭据。不要转发端口或放在反向代理后。演示使用本仓库附带的两个样例文件，启动前请检查本地修改。

## 常见问题

- **没看到地址。** 核对 Python 版本和当前目录，确认使用同一解释器安装部署中心依赖并启动演示。指定 `--port 0` 可由系统自动选择空闲端口。
- **无法连接。** 请在同一台电脑打开完整回环地址，不要替换成 `localhost`。进程已退出时重新启动，进程还在运行时点击**重新连接**。
- **演示失败。** 对照未修改的源码检查[样例](../examples/maintenance/README.zh-CN.md)。遇到其他失败原因、补丁被修改或测试数量不符时，演示应报告失败。
- **希望验证真实 CLI。** [离线网关验收](offline-flow.zh-CN.md)在一次性 Linux 网络命名空间中使用锁定版本的 SDK 和 CLI。接入自己的 Telegram Bot 和服务商，请阅读[单机安装](../installer/README.zh-CN.md)。
