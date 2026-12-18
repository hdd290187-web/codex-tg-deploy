# Local demo

[简体中文](demo.zh-CN.md) · [Home](../README.md) · [Run the sample by hand](../examples/maintenance/README.md)

**Goal** — Watch an ordinary message become a queued job, an edited progress card, a verified code change and a downloadable report. You do not need a Telegram Bot, a provider account, admin privileges or access to a VPS. Run this from a trusted source checkout on the computer where you will open the browser.

## Start

From the repository root, choose one of the following. They run the same [launcher](../scripts/demo.py).

**With uv**, a single command selects Python and installs the [small dependency set](../requirements-center.lock) into an isolated environment. The first run may download packages.

```sh
uv run --no-project --python 3.12 --with-requirements requirements-center.lock python -IB -X utf8 scripts/demo.py
```

**With Python 3.10 or later**, create a dedicated virtual environment once. Use an unused `.venv-demo` directory. Python 3.10 and 3.12 are exercised in testing.

```sh
python3 -m venv .venv-demo
.venv-demo/bin/python -m pip install -r requirements-center.lock
.venv-demo/bin/python -IB -X utf8 scripts/demo.py
```

In **Windows PowerShell** use the following commands. No shell activation or execution policy changes are required.

```powershell
py -3.12 -m venv .venv-demo
.\.venv-demo\Scripts\python.exe -m pip install -r requirements-center.lock
.\.venv-demo\Scripts\python.exe -IB -X utf8 scripts\demo.py
```

If the dependencies are already installed in your active environment, just run `python -IB -X utf8 scripts/demo.py`.

## What to check

1. Open the **exact** `http://127.0.0.1:…/` URL printed in your terminal. The port is chosen automatically. The browser language seeds the page. Select **简体中文** or pass `--lang en` or `--lang zh-CN` to the launcher.
2. Select **Submit task**. A fixed request about empty labels goes through the Gateway message router, per-workspace scheduler, SQLite store and progress renderer. The simulated Telegram peer receives edits to one card. Reloading the page does not submit another task.
3. Expand **Test output**. `test_blank_fields` should fail in the first run, which exits with `1`. A simulated coding engine applies a fixed one-line change. The second run exits with `0` and all three tests pass. No model generated the change. The Python interpreter actually ran the [checks](../examples/maintenance/checks.py) twice.
4. Review the diff and choose **Download report**. The Gateway scans the file, creates an immutable copy and checks a simulated delivery receipt. The download contains the bytes received by that local peer. Compare its SHA-256 with the page using `sha256sum codex-tg-demo.txt` on Linux or `Get-FileHash .\codex-tg-demo.txt -Algorithm SHA256` on Windows, from your download folder. Timings and digests can vary between runs.

Switching the interface language keeps the submitted message, progress card, reply and report in their original language.

5. Choose **Stop demo** and confirm, or use Ctrl+C in the terminal. The temporary sandbox, databases, test keys, logs and vault are removed on normal shutdown. The report you saved, your virtual environment and package caches remain. Closing a tab alone leaves the server running until its deadline. By default it exits after 900 seconds. You can set `--timeout` to 1–3600 seconds. Relaunch for a new exercise.

The local app uses the Deployment Center's real startup and signed template cache. It exposes only the demo routes on loopback. It accepts a fixed action with same-origin checks, no command text, attachments, paths or model credentials. Never forward the port or expose it via a reverse proxy. It uses the two sample files shipped in this checkout, so review modified copies before running them.

## If it does not work

- **No URL appeared.** Check the Python version, run from the project root and install the Center lock with the interpreter that will run the demo. Supply `--port 0` to have the OS select a free port.
- **Cannot connect.** Use the exact loopback URL on the same host. Do not substitute `localhost`. If the process exited, run the launcher again. If it is running, choose **Reconnect**.
- **The exercise failed.** Check the [sample](../examples/maintenance/README.md) against an unmodified checkout. A different failure, an altered patch or an unexpected test count must not be reported as a successful run.
- **Looking for a real CLI turn?** [Offline Gateway acceptance](offline-flow.md) uses the pinned SDK and CLI in a disposable Linux network namespace. The [single-host setup](../installer/README.md) connects your own Telegram Bot and provider.
