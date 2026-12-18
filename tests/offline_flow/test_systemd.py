"""Portable contract tests. Never install a service, create a VM or run a command from a tool call."""
from __future__ import annotations

import io
import json
import os
import select
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from . import api, run, systemd_guest, wheels


class GuestTests(unittest.TestCase):
    def test_guest_runner_rejects_untrusted_invocations(self) -> None:
        result = subprocess.run([sys.executable, '-IB', str(Path(systemd_guest.__file__)), 'unsafe-argument'],
                                capture_output=True, env=run.bootstrap_env(), timeout=10)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout.strip(), b'FAIL INVALID_SCENARIO')
        self.assertFalse(result.stderr)

    def test_disposable_vm_requires_a_private_boot_marker_and_a_real_vm(self) -> None:
        marker = Mock()
        fields = dict(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_gid=0, st_nlink=1, st_size=6)
        marker.read_bytes.return_value = b"fresh\n"
        with (patch.object(systemd_guest, "CONSENT", marker), patch.object(socket, "gethostname", return_value="fresh"),
              patch.object(subprocess, "run") as probe):
            marker.lstat.return_value = SimpleNamespace(**fields)
            probe.side_effect = [SimpleNamespace(returncode=0), SimpleNamespace(returncode=1)]
            self.assertTrue(systemd_guest.disposable())
            self.assertEqual([call.args[0][-1] for call in probe.call_args_list], ["--vm", "--container"])
            probe.side_effect = [SimpleNamespace(returncode=1)]
            self.assertFalse(systemd_guest.disposable())
            probe.side_effect = [SimpleNamespace(returncode=0), SimpleNamespace(returncode=0)]
            self.assertFalse(systemd_guest.disposable())
            probe.reset_mock()
            for invalid in ({"st_mode": stat.S_IFREG | 0o644}, {"st_mode": stat.S_IFLNK | 0o600},
                            {"st_uid": 1000}, {"st_gid": 1000}, {"st_nlink": 2}, {"st_size": 0}):
                marker.lstat.return_value = SimpleNamespace(**(fields | invalid))
                self.assertFalse(systemd_guest.disposable())
            marker.lstat.return_value = SimpleNamespace(**fields)
            marker.read_bytes.return_value = b"other\n"
            self.assertFalse(systemd_guest.disposable())
            marker.lstat.side_effect = FileNotFoundError
            self.assertFalse(systemd_guest.disposable())
            probe.assert_not_called()

    def wheelhouse(self, root: Path) -> tuple[Path, Path]:
        wheelhouse, lock = root / "wheels", root / "requirements.lock"
        wheelhouse.mkdir()
        names = ("openai_codex", "openai_codex_cli_bin")
        lock.write_text("".join(f"{name.replace('_', '-')}=={api.VERSION}\n" for name in names), "ascii")
        for name in names:
            path = wheelhouse / f"{name}-{api.VERSION}-py3-none-any.whl"
            with zipfile.ZipFile(path, "w") as archive:
                info = f"{name}-{api.VERSION}.dist-info"
                archive.writestr(info + "/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
                archive.writestr(info + "/METADATA", f"Name: {name}\nVersion: {api.VERSION}\n")
        return wheelhouse, lock

    def test_install_uses_validated_wheels_in_place_with_no_runtime_copy(self) -> None:
        with tempfile.TemporaryDirectory(dir=run.HERE if os.name == "nt" else "/tmp") as tmp:
            root = Path(tmp).resolve()
            wheelhouse, lock = self.wheelhouse(root)
            before = {p.name: p.read_bytes() for p in wheelhouse.iterdir()}
            control = root / "run"
            with (patch.object(wheels, "WHEELHOUSE", wheelhouse), patch.object(systemd_guest, "CONTROL", control),
                  patch.object(wheels, "trusted", return_value=True), patch.object(subprocess, "run") as installer,
                  patch.object(Path, "write_bytes", side_effect=OSError(28, "no space")),
                  patch.object(Path, "read_bytes", side_effect=AssertionError("whole wheel buffered")),
                  redirect_stdout(io.StringIO())):
                installer.return_value = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
                self.assertEqual(systemd_guest.verify_wheels(lock), 2)
                systemd_guest.install("install")
                env = installer.call_args.kwargs["env"]
                self.assertEqual(env["CODEX_TG_TEST_PIP_FIND_LINKS"], str(wheelhouse))
                self.assertEqual(env["CODEX_TG_TEST_NO_INDEX"], "1")
            self.assertFalse(control.exists())
            self.assertEqual(before, {p.name: p.read_bytes() for p in wheelhouse.iterdir()})

    def test_explicit_wheelhouse_rejects_missing_unsafe_extra_or_rewrapped_files(self) -> None:
        with tempfile.TemporaryDirectory(dir=run.HERE if os.name == "nt" else "/tmp") as tmp:
            wheelhouse, lock = self.wheelhouse(Path(tmp).resolve())
            path = next(wheelhouse.glob("*.whl"))
            data = path.read_bytes()
            with patch.object(wheels, "WHEELHOUSE", wheelhouse), patch.object(wheels, "trusted", return_value=True) as trust:
                for unsafe in (wheelhouse.parent, wheelhouse, path):
                    trust.side_effect = lambda p, *, directory=False, bad=unsafe: p != bad
                    with self.assertRaisesRegex(wheels.InvalidWheelhouse, "^UNSAFE_WHEELHOUSE$"):
                        wheels.validate(lock)
                trust.side_effect = None
                for extra in ("extra.zip", "unexpected.html", "unverified.whl"):
                    (wheelhouse / extra).write_bytes(data)
                    with self.assertRaises(wheels.InvalidWheelhouse):
                        wheels.validate(lock)
                    (wheelhouse / extra).unlink()
                for invalid in (b"prefix" + data, data + b"suffix", b"not a wheel"):
                    path.write_bytes(invalid)
                    with self.assertRaisesRegex(wheels.InvalidWheelhouse, "^INVALID_WHEEL$"):
                        wheels.validate(lock)
                path.unlink()
                with self.assertRaisesRegex(wheels.InvalidWheelhouse, "^INCOMPLETE_WHEELS$"):
                    wheels.validate(lock)

    def test_direct_wheel_directory_checks_owner_mode_type_and_link_count(self) -> None:
        path = Mock(spec=Path)
        path.resolve.return_value = path
        info = dict(st_mode=stat.S_IFREG | 0o644, st_nlink=1, st_uid=0)
        path.lstat.return_value = SimpleNamespace(**info)
        self.assertTrue(wheels.trusted(path))
        for change in ({"st_uid": 1001}, {"st_nlink": 2}, {"st_mode": stat.S_IFREG | 0o664},
                       {"st_mode": stat.S_IFREG | 0o646}, {"st_mode": stat.S_IFLNK | 0o644}):
            path.lstat.return_value = SimpleNamespace(**(info | change))
            self.assertFalse(wheels.trusted(path))
        path.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_nlink=2)
        self.assertTrue(wheels.trusted(path, directory=True))
        path.resolve.return_value = Path("other-directory")
        self.assertFalse(wheels.trusted(path, directory=True))

    def test_wheel_io_failure_keeps_exit_20_and_omits_exception_text(self) -> None:
        with patch.object(wheels, "trusted", side_effect=OSError(28, "do-not-log")), self.assertRaises(systemd_guest.Rejected) as caught:
            systemd_guest.verify_wheels(run.ROOT / "gateway/requirements.lock")
        self.assertEqual((caught.exception.code, caught.exception.reason), (20, "WHEELHOUSE_IO"))

    def test_installer_settings_are_exact(self) -> None:
        settings = json.loads((run.HERE / 'install.json').read_bytes())
        self.assertTrue(systemd_guest.fixed_settings(settings))
        for change in ({'base_url': 'https://external.invalid/v1'}, {'model': 'different'}, {'extra': 1}, {'owner_id': 3}):
            self.assertFalse(systemd_guest.fixed_settings({**settings, **change}))

    def test_wheel_metadata_and_zip_boundaries(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as archive:
            archive.writestr('openai_codex-0.173.0.dist-info/WHEEL', 'Wheel-Version: 1.0\nTag: py3-none-any\n')
            archive.writestr('openai_codex-0.173.0.dist-info/METADATA', 'Name: openai-codex\nVersion: 0.173.0\n')
        wheel = buf.getvalue()
        for cached in (wheel, b'cc=4,metadata' + wheel + b'other'):
            self.assertEqual(wheels.wheel_bytes(cached, {'openai-codex': api.VERSION}),
                             ('openai_codex-0.173.0-py3-none-any.whl', wheel))
        self.assertIsNone(wheels.wheel_bytes(wheel, {'openai-codex': '0.1.0'}))
        self.assertIsNone(wheels.wheel_bytes(b'no zip', {}))

    def test_every_identity_field_and_privilege_bound_is_checked(self) -> None:
        status = ('Uid: 990 990 990 990\nGid: 980 980 980 980\nGroups: 980\nNoNewPrivs: 1\n'
                  'CapEff: 0\nCapPrm: 0\nCapAmb: 0\nCapBnd: 0\nCapInh: 0\n')
        self.assertTrue(systemd_guest.unprivileged(status, 990, 980))
        for key in ['Uid: 990', 'Gid: 980', 'Groups: 980', 'NoNewPrivs: 1', 'CapEff: 0', 'CapPrm: 0',
                    'CapBnd: 0', 'CapAmb: 0', 'CapInh: 0']:
            self.assertFalse(systemd_guest.unprivileged(status.replace(key, key + '1'), 990, 980))


class ToolTests(unittest.TestCase):
    def request(self) -> dict[str, object]:
        return {"model": api.MODEL, "stream": True, "input": [{"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": api.CHECK_PROMPT}]}], "tools": [{"type": "function", "name": "exec_command",
            "parameters": {"properties": {"cmd": {}, "login": {}, "yield_time_ms": {}}}}]}

    def test_sandbox_denial_reports_only_a_category_and_cannot_become_a_receipt(self) -> None:
        from . import installed_api
        state = installed_api.ToolEvidence("a" * 64)
        data = self.request()
        state.response(data)
        data["input"] = [{"type": "function_call_output", "output": "bwrap: RTM_NEWADDR: operation not permitted PRIVATE"}]
        with self.assertRaises(ValueError):
            state.response(data)
        self.assertEqual(state.error, "SANDBOX_LOOPBACK_DENIED")
        self.assertFalse(state.complete())
        self.assertNotIn("PRIVATE", repr(state))

    def test_loopback_denial_exits_30_without_a_pass_receipt(self) -> None:
        child = Mock(stdout=io.BytesIO(b"SANDBOX_LOOPBACK_DENIED\n"))
        with patch.object(select, "select", return_value=([child.stdout], [], [])), \
                self.assertRaises(systemd_guest.Rejected) as exc:
            systemd_guest.receive(child, 1)
        self.assertEqual((exc.exception.code, exc.exception.reason), (30, "SANDBOX_LOOPBACK_DENIED"))

    def test_only_literal_command_and_bound_challenge_can_complete(self) -> None:
        from . import installed_api
        state = installed_api.ToolEvidence("a" * 64)
        data = self.request()
        wire, tail = state.response(data)
        self.assertFalse(tail)
        events = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith(b"data: ")]
        item, = events[-1]["response"]["output"]
        self.assertEqual(item["type"], "function_call")
        self.assertEqual(json.loads(item["arguments"]), {"cmd": "python3 -I -B checks.py", "login": False, "yield_time_ms": 10000})
        result = {"type": "function_call_output", "call_id": item["call_id"],
                  "output": "Process exited with code 0\nOutput:\nOFFLINE_CHECK_OK_" + "a" * 64 + "\n"}
        inputs = data["input"]
        assert isinstance(inputs, list)
        inputs.extend([item, result])
        self.assertFalse(api.fixed_request(data))
        first, last = state.response(data)
        self.assertTrue(first and last)
        self.assertIn(api.CHECK_FINAL.encode(), last)
        with self.assertRaises(ValueError):
            state.response(data)

    def test_reject_extra_prompt_wrong_tool_and_unverified_output(self) -> None:
        from . import installed_api
        for bad in ("no tool", "extra prompt", "other command", "wrong id", "nonzero", "no proof", "wrong proof", "duplicates"):
            state = installed_api.ToolEvidence("a" * 64)
            data = self.request()
            inputs = data["input"]
            assert isinstance(inputs, list)
            if bad == "no tool":
                data["tools"] = []
            elif bad == "extra prompt":
                inputs.append(inputs[0])
            else:
                wire, _ = state.response(data)
                item = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith(b"data: ")][-1]["response"]["output"][0]
                result = {"type": "function_call_output", "call_id": item["call_id"],
                          "output": "Process exited with code 0\nOutput:\nOFFLINE_CHECK_OK_" + "a" * 64 + "\n"}
                if bad == "other command":
                    item["arguments"] = '{"cmd":"forbidden"}'
                if bad == "wrong id":
                    result["call_id"] = "another"
                if bad == "nonzero":
                    result["output"] = result["output"].replace("code 0", "code 1")
                if bad == "no proof":
                    result["output"] = "Process exited with code 0"
                if bad == "wrong proof":
                    result["output"] = result["output"].replace("a" * 64, "b" * 64)
                inputs.extend([item, result])
                if bad == "duplicates":
                    inputs.append(result)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                state.response(data)
