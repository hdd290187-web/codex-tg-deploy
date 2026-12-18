from __future__ import annotations

import asyncio
import hashlib
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from codex_deploy.demo.engine import SAMPLE
from codex_deploy.demo.server import demo_app

ORIGIN = "http://127.0.0.1:48103"


@pytest.mark.parametrize("locale", ["en", "zh-CN"])
def test_demo_journey(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locale: str) -> None:
    monkeypatch.setenv("CODEX_TG_WORKSPACE_ROOT", str(tmp_path / "sample"))
    monkeypatch.setenv("CODEX_TG_API_KEY", "wrong-inherited-credential")
    monkeypatch.setenv("CODEX_TG_BASE_URL", "https://wrong.invalid")
    before = (SAMPLE / "labels.py").read_bytes()
    app = demo_app(tmp_path, 48103, asyncio.Event())
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/status").json()["state"] == "IDLE"
        response = client.get(f"/?lang={locale}")
        assert f'lang="{locale}"' in response.text
        assert "default-src 'none'" in response.headers["content-security-policy"]
        token = re.search(r'<meta name="demo-token" content="([\w-]+)"', response.text)
        assert token
        headers = {"Origin": ORIGIN, "X-Demo-Token": token[1]}
        assert client.get("/report.txt").status_code == 404
        assert client.get("/demo.js").status_code == client.get("/demo.css").status_code == 200
        assert client.get("/mark.svg").status_code == 200
        assert client.get("/codex-deploy/").status_code == 404
        assert client.get("/", headers={"host": "example.com"}).status_code == 400
        assert client.post("/api/run", headers={**headers, "Origin": "https://example.com"}).status_code == 403
        assert client.post("/api/run", headers={"Origin": ORIGIN}).status_code == 403
        assert client.post("/api/run", headers=headers, json={"command": "arbitrary"}).status_code == 413
        assert client.post("/api/run?lang=no", headers=headers).status_code == 400
        assert client.post(f"/api/run?lang={locale}", headers=headers).status_code == 202
        assert client.post("/api/run", headers=headers).status_code == 409
        assert "wrong-inherited-credential" not in app.state.gateway.credentials.secrets()
        assert client.portal is not None

        async def wait_for_result() -> dict[str, Any]:
            for _ in range(300):
                row = await app.state.gateway.storage.tasks.alast_task()
                if row and row["status"] not in {"RUNNING", "QUEUED"} and not app.state.gateway.scheduler.active_count():
                    return row
                await asyncio.sleep(0.05)
            pytest.fail("Demo task did not settle")

        result = client.portal.call(wait_for_result)
        assert result["status"] == "DONE", (result, app.state.telegram.sent)
        state = client.get("/api/status").json()
        assert state["before"]["exit_code"] == 1 and state["before"]["failures"] == 1
        assert state["after"]["exit_code"] == 0 and state["after"]["count"] == 3
        assert state["edits"] >= 1 and "Demo" in state["card"]
        assert state["diff"] == (SAMPLE / "fix.patch").read_text(encoding="utf-8")
        assert "exit 1" in state["card"] and "exit 0" in state["card"]
        assert ("已过滤" if locale == "zh-CN" else "Empty labels") in state["reply"]
        artifacts = app.state.gateway.storage.artifacts.list_task_artifacts(result["id"], 1)
        assert len(artifacts) == 1 and artifacts[0]["status"] == "DELIVERED"
        assert artifacts[0]["sha256"] == state["sha256"] and artifacts[0]["workspace_key"] == "dm:1"
        report = client.get("/report.txt")
        assert hashlib.sha256(report.content).hexdigest() == state["sha256"]
        assert "test_blank_fields" in report.text and "if part.strip()" in report.text
        assert str(tmp_path) not in report.text and str(tmp_path) not in state["card"]
        assert sys.executable not in report.text
        assert client.post("/api/stop", headers=headers).status_code == 200
    assert (SAMPLE / "labels.py").read_bytes() == before


@pytest.mark.parametrize("failure", ["missing", "substituted", "regression"])
def test_unexpected_sample_cannot_be_reported_as_success(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from codex_deploy.demo import engine

    sample = tmp_path / "changed-sample"
    sample.mkdir()
    (sample / "labels.py").write_bytes((SAMPLE / "labels.py").read_bytes())
    checks = (SAMPLE / "checks.py").read_text("utf-8")
    if failure == "regression":
        # This expectation passes only before the fix. The second run must fail.
        checks = checks.replace('unique_labels("  bug  "), ["bug"]', 'unique_labels("  "), [""]')
    else:
        checks = checks.replace("def test_trim(", "def removed(" if failure == "missing" else "def test_unrelated(")
    (sample / "checks.py").write_text(checks, encoding="utf-8")
    monkeypatch.setattr(engine, "SAMPLE", sample)
    app = demo_app(tmp_path, 48103, asyncio.Event())
    with TestClient(app, base_url=ORIGIN) as client:
        token = re.search(r'<meta name="demo-token" content="([\w-]+)"', client.get("/").text)
        assert token
        headers = {"Origin": ORIGIN, "X-Demo-Token": token[1]}
        assert client.post("/api/run?lang=zh-CN", headers=headers).status_code == 202
        assert client.portal is not None

        async def wait_for_failure() -> None:
            for _ in range(400):
                row = await app.state.gateway.storage.tasks.alast_task()
                if row and row["status"] not in {"RUNNING", "QUEUED"} and not app.state.gateway.scheduler.active_count():
                    return
                await asyncio.sleep(0.05)
            pytest.fail("Modified sample did not settle")

        client.portal.call(wait_for_failure)
        state = client.get("/api/status").json()
        assert state["submission_locale"] == "zh-CN" and state["state"] == "ERROR"
        assert state["settled"] and not state["sha256"] and not state["reply"]
        assert client.get("/report.txt").status_code == 404 and app.state.telegram.report == b""
        if failure == "regression":
            assert state["after"]["exit_code"] == 1 and state["after"]["failures"] == 1
            assert "FAIL: test_trim" in state["after"]["log"]
        else:
            assert not state["after"] and not state["diff"]
