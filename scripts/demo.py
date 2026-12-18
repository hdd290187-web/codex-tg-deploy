"""Run a single, isolated maintenance exercise with the local Deployment Center."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import socket
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[0:0] = [str(ROOT / "deployment-center"), str(ROOT / "gateway")]


async def serve(directory: Path, port: int, timeout: int, language: str) -> None:
    import uvicorn

    from codex_deploy.demo.server import demo_app

    zh = language == "zh-CN"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", port))
        port = sock.getsockname()[1]
        done = asyncio.Event()
        demo = demo_app(directory, port, done)
        server = uvicorn.Server(uvicorn.Config(
            demo, host="127.0.0.1", port=port, log_level="error", access_log=False,
            proxy_headers=False, ws="none", timeout_graceful_shutdown=10, timeout_keep_alive=3,
        ))

        async def deadline() -> None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(done.wait(), timeout)
            server.should_exit = True

        watcher = asyncio.create_task(deadline())
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not (server.started or task.done()):
                await asyncio.sleep(0.02)
            if server.started:
                url = f"http://127.0.0.1:{port}/" + (f"?lang={language}" if language else "")
                print(f"Codex TG Demo   {url}", flush=True)
                print((f"按 Ctrl+C 或点击页面上的停止按钮清理演示。{timeout} 秒后自动退出。" if zh else
                       f"Stop and clean up with Ctrl+C or the Stop button. Exits after {timeout} seconds."), flush=True)
            await task
            if not server.started:
                raise RuntimeError("Demo startup failed")
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline exercise / 本地演示")
    parser.add_argument("--port", type=int, default=0, help="Loopback port, default auto / 回环端口，默认自动选择")
    parser.add_argument("--lang", choices=("en", "zh-CN"), default="", help="Initial language / 初始语言")
    parser.add_argument("--timeout", type=int, default=900, help="Lifetime in seconds, 1-3600 / 自动退出秒数")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535 or not 1 <= args.timeout <= 3600:
        parser.error("Invalid port or timeout / 端口或超时设置无效")
    # This process owns its environment. Do not let any existing Gateway or engine settings leak in.
    for key in list(os.environ):
        if key.upper().startswith(("CODEX_", "CLAUDE_", "ANTHROPIC_", "OPENAI_", "TELEGRAM_", "PUBLIC_BASE_URL")):
            del os.environ[key]
    try:
        with tempfile.TemporaryDirectory(prefix="codex-tg-demo-") as tmp:
            directory = Path(tmp).resolve()
            os.environ.update(CODEX_HOME=str(directory / "codex-home"), CLAUDE_CONFIG_DIR=str(directory / "claude-home"),
                              CODEX_TG_WORKSPACE_ROOT=str(directory / "sample"), CODEX_TG_EXECUTION_MODE="workspace")
            asyncio.run(serve(directory, args.port, args.timeout, args.lang))
    except KeyboardInterrupt:
        pass
    except ModuleNotFoundError as exc:
        print(f"Missing dependency / 缺少依赖 {exc.name}. Run / 执行\n"
              "python -m pip install -r requirements-center.lock", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Demo unavailable / 演示无法启动 ({exc.errno}). Check --port and temporary storage / 请检查端口与临时目录。",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
