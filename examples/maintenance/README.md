# Maintenance exercise · Empty labels

[简体中文](README.zh-CN.md) · [Local demo](../../docs/demo.md) · [One Gateway](../../installer/README.md) · [Commands](../../docs/telegram.md)

`unique_labels("docs, , cli,")` should return `["cli", "docs"]`. The shipped [parser](labels.py) also keeps an empty string. Three [standard-library checks](checks.py) distinguish this bug from trimming and duplicate removal. Work on a copy so you can repeat the exercise.

## Reproduce locally

From the checkout root, in a POSIX shell with Git and Python 3.10+ installed, prepare a temporary Git repository. The files are staged locally so the patch appears in `git diff`. No commit or remote is needed.

```sh
sample=$(mktemp -d)
cp examples/maintenance/labels.py examples/maintenance/checks.py examples/maintenance/fix.patch "$sample/"
git -C "$sample" init -q --template=
git -C "$sample" add labels.py checks.py
python3 -I -B "$sample/checks.py"
```

**Expected failure** — `test_blank_fields`, `FAILED (failures=1)`, exit `1`. Stop if the output differs. Inspect [the patch](fix.patch), then apply it to the copy and check the result.

```sh
git -C "$sample" apply --check fix.patch
git -C "$sample" apply fix.patch
git -C "$sample" diff -- labels.py
python3 -I -B "$sample/checks.py"
```

**Expected result** — one changed line in `labels.py`, three tests, `OK`, exit `0`. It strips whitespace before deciding whether a field belongs in the set. The original source checkout still has the intentionally failing example. Remove the temporary copy when finished.

## Repeat with a real Gateway

Start with a [configured Codex Gateway](../../installer/README.md). Use a new directory. The following commands deliberately stop at `mkdir` if `maintenance` already exists. The archive is read locally and extracted as the service user. The agent gets the source and tests without the reference patch.

```sh
sample=/var/lib/codex-tg/workspaces/maintenance
sudo -u codex-tg -H mkdir -m 700 "$sample" &&
  tar -C examples/maintenance -cf - labels.py checks.py |
  sudo -u codex-tg -H tar --no-same-owner -C "$sample" -xf - &&
  sudo -u codex-tg -H git -C "$sample" init -q --template= &&
  sudo -u codex-tg -H git -C "$sample" add labels.py checks.py
```

In the owner's private chat, send `/status`, then `/cd /var/lib/codex-tg/workspaces/maintenance`. Verify the displayed directory and engine. This exercise needs a Codex workspace that allows test execution and file edits. **Using a real provider can cost money and transmit the sample and prompt.**

Send the following as a single plain-text task.

> Run `python3 -I -B checks.py` and report the failing test and exit code. Change only `labels.py` to ignore blank labels while preserving trimming and deduplication. Rerun the same checks. Save the two exit codes, test counts and a one-line explanation in `report.txt`. Do not include host paths, credentials or other project data. Stop and explain if a command is blocked. Do not commit or push.

Watch the card and `/tasks`. A model may choose a different implementation. Verify it directly on the host before requesting delivery.

```sh
sudo -u codex-tg -H git -C "$sample" diff -- labels.py checks.py
sudo -u codex-tg -H python3 -I -B "$sample/checks.py"
sudo -u codex-tg -H cat "$sample/report.txt"
sudo -u codex-tg -H sha256sum "$sample/report.txt"
```

Check that `checks.py` is unchanged. The report should show `1` then `0`, with three tests on each run. After reading the file, send `/sendfile /var/lib/codex-tg/workspaces/maintenance/report.txt`. Verify its receipt in `/files`, download the attachment and compare its digest with the host's. The live task depends on your host, CLI and provider. If it cannot run, use [troubleshooting](../../docs/operations.md) or reproduce locally above. Keep workspace restrictions enabled.
