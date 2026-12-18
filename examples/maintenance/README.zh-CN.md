# 维护练习 · 过滤空白标签

[English](README.md) · [本地演示](../../docs/demo.zh-CN.md) · [单机网关](../../installer/README.zh-CN.md) · [命令速查](../../docs/telegram.zh-CN.md)

`unique_labels("docs, , cli,")` 应返回 `["cli", "docs"]`。当前[解析器](labels.py)会额外保留一个空字符串。三项[标准库测试](checks.py)分别检查空白项、去掉两端空格和去重。请在副本上练习，以便重复验证。

## 本机复现

在已安装 Git 和 Python 3.10 及以上版本的 POSIX 终端中，进入仓库根目录，创建临时 Git 仓库。样例文件只在本机暂存，便于用 `git diff` 对照修改。无需创建提交或配置远端。

```sh
sample=$(mktemp -d)
cp examples/maintenance/labels.py examples/maintenance/checks.py examples/maintenance/fix.patch "$sample/"
git -C "$sample" init -q --template=
git -C "$sample" add labels.py checks.py
python3 -I -B "$sample/checks.py"
```

**预期失败**为 `test_blank_fields`，测试输出 `FAILED (failures=1)`，退出码 `1`。如果失败原因不同，请先查明原因。阅读[参考补丁](fix.patch)后，在副本中应用并复验。

```sh
git -C "$sample" apply --check fix.patch
git -C "$sample" apply fix.patch
git -C "$sample" diff -- labels.py
python3 -I -B "$sample/checks.py"
```

**预期结果**为 `labels.py` 修改一行，三项测试全部通过，输出 `OK`，退出码 `0`。修复后先去除两端空格，再决定是否保留这个标签。原始源码中的演示样例仍保留故障。完成后可删除刚才创建的临时副本。

## 通过真实网关操作

先[安装并配置 Codex 网关](../../installer/README.zh-CN.md)。请使用全新目录。若 `maintenance` 已存在，以下命令会在创建目录时停止。打包只读取本机样例，解压以服务账户执行。工作区只放源码和测试，不放参考补丁。

```sh
sample=/var/lib/codex-tg/workspaces/maintenance
sudo -u codex-tg -H mkdir -m 700 "$sample" &&
  tar -C examples/maintenance -cf - labels.py checks.py |
  sudo -u codex-tg -H tar --no-same-owner -C "$sample" -xf - &&
  sudo -u codex-tg -H git -C "$sample" init -q --template= &&
  sudo -u codex-tg -H git -C "$sample" add labels.py checks.py
```

在所有者私聊中依次发送 `/status`、`/cd /var/lib/codex-tg/workspaces/maintenance`，核对目录与引擎。练习需要允许执行测试和编辑文件的 Codex 工作区。**使用真实服务可能产生费用，并将样例与提示发送给服务商。**

将以下内容作为一条普通消息发给网关。

> 运行 `python3 -I -B checks.py`，记录失败的测试和退出码。只修改 `labels.py`，过滤空白标签，保留去掉两端空格和去重的行为。重新运行同一组测试。把两次退出码、测试数量和一句原因说明写入 `report.txt`。不要包含主机路径、凭据或其他项目数据。命令被阻止就停下说明原因。不要提交或推送。

查看进度卡和 `/tasks`。模型可能采用不同的实现。请求投递前请先在主机上独立验收。

```sh
sudo -u codex-tg -H git -C "$sample" diff -- labels.py checks.py
sudo -u codex-tg -H python3 -I -B "$sample/checks.py"
sudo -u codex-tg -H cat "$sample/report.txt"
sudo -u codex-tg -H sha256sum "$sample/report.txt"
```

确认 `checks.py` 未改动。报告应显示首轮退出码 `1`，修复后为 `0`，每轮均执行三项测试。阅读报告后，发送 `/sendfile /var/lib/codex-tg/workspaces/maintenance/report.txt`。用 `/files` 查看回执，下载附件并与主机上的摘要比较。真实任务取决于主机、CLI 和服务商。如果任务被阻止，请参照[故障排查](../../docs/operations.zh-CN.md)或按上文手动复现，保留工作区限制。
