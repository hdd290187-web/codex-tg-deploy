"""Start the user-facing launcher in a temporary home, verify UI and automatic cleanup."""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
def test_demo_browser(tmp_path: Path, locale: str) -> None:
    from playwright.sync_api import expect, sync_playwright

    output = tmp_path / "launcher.log"
    snapshots = Path(os.getenv("CODEX_TG_SCREENSHOTS", str(tmp_path / "captures")))
    snapshots.mkdir(exist_ok=True, parents=True)
    work = tmp_path / "ephemeral"
    work.mkdir()
    env = {**os.environ, "PYTHONUTF8": "1", "TMPDIR": str(work), "TEMP": str(work), "TMP": str(work)}
    executable = os.getenv("CODEX_TG_DEMO_PYTHON", sys.executable)
    with output.open("w", encoding="utf-8") as stream:
        proc = subprocess.Popen([executable, str(ROOT / "scripts/demo.py"), "--timeout", "100"],
                                cwd=tmp_path, env=env, stdout=stream, stderr=stream)
    try:
        for _ in range(400):
            text = output.read_text("utf-8", errors="replace")
            url = re.search(r"http://127\.0\.0\.1:\d+/", text)
            if url or proc.poll() is not None:
                break
            time.sleep(0.05)
        assert url, text
        assert len(list(work.glob("codex-tg-demo-*"))) == 1
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(locale=locale, color_scheme="light", reduced_motion="reduce",
                                          viewport={"width": 1440, "height": 1000})
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.on("request", lambda req: errors.append("External URL") if not req.url.startswith(url[0]) else None)
            page.goto(url[0])
            expect(page.locator("html")).to_have_attribute("lang", locale)
            expect(page.locator("#run")).to_be_enabled()
            page.screenshot(path=snapshots / f"demo-{locale}-start.png", full_page=True)
            expect(page.locator("#original-language")).to_be_hidden()
            submitted = page.locator(".message").inner_text()
            page.locator("#run").focus()
            page.keyboard.press("Enter")
            expect(page.locator("#state")).to_have_attribute("data-status", "running", timeout=10000)
            expect(page.locator("#report")).to_be_visible(timeout=20000)
            expect(page.locator("#state")).to_have_attribute("data-status", "done")
            expect(page.locator("#telegram")).to_contain_text("Demo")
            card = page.locator("#telegram").inner_text()
            assert "sample" in card and str(tmp_path)[:18] not in card and "pytest-of-" not in card
            expect(page.locator("#reply")).to_contain_text("Empty labels" if locale == "en" else "已过滤")
            assert "exit 0" in card and "exit 1" in card
            expect(page.locator("#after")).to_contain_text("3 / 3")
            expect(page.locator("#before")).to_contain_text("1 / 3")
            with page.expect_download() as event:
                page.locator("#report").click()
            report_path = tmp_path / "report.txt"
            event.value.save_as(report_path)
            report = report_path.read_bytes()
            assert b"FAILED (failures=1)" in report and b"\nOK" in report
            assert hashlib.sha256(report).hexdigest() in page.locator("#digest").inner_text()
            for width in (1440, 768, 390, 360):
                page.set_viewport_size({"width": width, "height": 960})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
                for selector in ("#stop", "#report", ".language", "#patch", "#telegram"):
                    box = page.locator(selector).bounding_box()
                    assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 0.1, (selector, width)
                page.screenshot(path=snapshots / f"demo-{locale}-{width}.png", full_page=True)
            page.emulate_media(color_scheme="dark")
            page.locator("summary").click()
            expect(page.locator("#log")).to_contain_text("test_blank_fields")
            page.screenshot(path=snapshots / f"demo-{locale}-dark.png", full_page=True)
            page.locator(".language").click()
            expect(page.locator("html")).to_have_attribute("lang", "zh-CN" if locale == "en" else "en")
            expect(page.locator("#report")).to_be_visible()
            expect(page.locator("#original-language")).to_be_visible()
            expect(page.locator(".message")).to_have_text(submitted)
            expect(page.locator("#telegram")).to_have_attribute("lang", locale)
            expect(page.locator("#telegram")).to_have_text(card)
            expect(page.locator("#digest")).to_contain_text(hashlib.sha256(report).hexdigest())
            # Exercise the error renderer separately after the real journey and download.
            status = page.request.get(url[0] + "api/status").json()
            status.update(state="ERROR", sha256="", reply="", stage="after")
            status["after"].update(exit_code=1, failures=1)
            page.route("**/api/status", lambda route: route.fulfill(json=status))
            page.reload()
            expect(page.locator("#failed")).to_be_visible()
            expect(page.locator("#after")).to_have_attribute("data-outcome", "failed")
            expect(page.locator("#after")).to_contain_text("1 / 3")
            expect(page.locator("#report")).to_be_hidden()
            page.once("dialog", lambda dialog: dialog.accept())
            page.locator("#stop").click()
            expect(page.locator("#end")).to_be_visible()
            assert errors == []
            browser.close()
        assert proc.wait(timeout=14) == 0, output.read_text("utf-8", errors="replace")
        assert not list(work.glob("codex-tg-demo-*"))
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=10)
