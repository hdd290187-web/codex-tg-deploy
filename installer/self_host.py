#!/usr/bin/env python3
"""Bootstrap an independent Gateway from a reviewed local checkout, using stdlib only."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SOURCE = Path(__file__).resolve().parents[1]
# -I ignores the caller's cwd, PYTHONPATH and user site. These two reviewed modules
# have no package dependencies and are also shipped inside every signed Gateway.
sys.dont_write_bytecode = True
sys.path.insert(0, str(SOURCE / "gateway/codex_tg/updater"))
import host  # noqa: E402
from messages import CommandParser, language, text  # noqa: E402

BOT_TOKEN = re.compile(r"[0-9]{5,16}:[A-Za-z0-9_-]{20,128}")
OFFICIAL = "https://api.openai.com/v1"
API_BASE = "https://api.telegram.org"


def parse_args(argv: list[str]) -> argparse.Namespace:
    lang = CommandParser(add_help=False, allow_abbrev=False)
    lang.add_argument("--locale", choices=("en", "zh-CN"))
    locale = language(lang.parse_known_args(argv)[0].locale)
    parser = CommandParser(locale=locale, description=text("source.help", locale), allow_abbrev=False)
    parser.add_argument("action", choices=("preflight", "verify-bot", "takeover", "install", "check", "upgrade",
                                           "rollback", "mode", "uninstall"))
    parser.add_argument("mode", nargs="?", choices=("workspace", "full"))
    parser.add_argument("--locale", default=locale, choices=("en", "zh-CN"), help=text("source.locale", locale))
    parser.add_argument("--bot-language", choices=("en", "zh-CN"), help=text("source.bot_language", locale))
    parser.add_argument("--config", type=Path, help=text("source.config", locale))
    parser.add_argument("--auth", choices=("login", "api", "api_key"), default="login", help=text("source.auth", locale))
    parser.add_argument("--port", type=int, default=host.DEFAULT_PORT, help=text("source.port", locale))
    parser.add_argument("--claude-bin", type=Path, help=text("source.claude", locale))
    parser.add_argument("--claude-sha256", help=text("source.digest", locale))
    parser.add_argument("--confirm-bot", help=text("source.confirm", locale))
    parser.add_argument("--accept-full-access", action="store_true", help=text("source.full", locale))
    parser.add_argument("--accept-rollback", action="store_true", help=text("source.confirm_rollback", locale))
    parser.add_argument("--manifest", type=Path, help=text("source.manifest", locale))
    parser.add_argument("--public-key", type=Path, help=text("source.pubkey", locale))
    args = parser.parse_args(argv)
    if args.action == "install" and args.bot_language is None:
        args.bot_language = os.environ.get("CODEX_TG_BOT_LANGUAGE") or None
        if args.bot_language and args.bot_language not in {"en", "zh-CN"}:
            parser.error("invalid bot language")
    if args.auth == "api_key":
        args.auth = "api"
    if args.bot_language and args.action != "install":
        parser.error("bot language is an installation preference")
    if (args.mode and args.action != "mode") or (args.accept_full_access and args.mode != "full"):
        parser.error("invalid mode")
    if args.action == "mode" and args.mode == "full" and not args.accept_full_access:
        parser.exit(2, text("source.danger", locale) + "\n")
    if args.action == "rollback" and not args.accept_rollback:
        parser.exit(2, text("source.confirm_rollback", locale) + "\n")
    if bool(args.claude_bin) != bool(args.claude_sha256):
        parser.error("missing SHA-256")
    return args


def api_origin() -> str:
    # Credentials may only go to the Bot API, or an explicit loopback test server.
    test = os.environ.get("CODEX_TG_TELEGRAM_API_BASE", "").rstrip("/")
    if test and test != API_BASE:
        if os.environ.get("CODEX_TG_ALLOW_INSECURE_TEST_URLS") != "1" or not re.fullmatch(
            r"http://127\.0\.0\.1:[0-9]{1,5}", test
        ):
            raise RuntimeError("UNTRUSTED_TELEGRAM_API")
        return test
    return API_BASE


def telegram(token: str, method: str, **body: object) -> Any:
    base = urlsplit(api_origin())
    connection = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
    conn = connection(base.netloc, timeout=15)
    try:
        conn.request("POST", f"/bot{token}/{method}", json.dumps(body), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"TELEGRAM_{method}_HTTP_{response.status}")
        data = json.loads(response.read(1024 * 1024))
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise RuntimeError(f"TELEGRAM_{method}_FAILED")
        return data["result"]
    finally:
        conn.close()


def read_settings(path: Path | None) -> dict[str, Any]:
    if path is None:
        if not sys.stdin.isatty():
            raise RuntimeError("SECURE_TERMINAL_OR_CONFIG_REQUIRED")
        return {"telegram_bot_token": getpass.getpass(text("source.token")).strip()}
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise RuntimeError("UNSAFE_CONFIG_PATH")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_nlink != 1 or info.st_mode & 0o077
                or info.st_size > 65536):
            raise RuntimeError("UNSAFE_CONFIG_PERMISSIONS")
        config = json.load(handle)
    if not isinstance(config, dict) or set(config) - {
        "telegram_bot_token", "owner_id", "api_key", "base_url", "model", "claude_api_key", "claude_base_url",
    }:
        raise RuntimeError("INVALID_CONFIG_KEYS")
    return config


def verify_bot(config: Mapping[str, Any], action: str, confirm: str | None, *,
               request: Callable[..., Any] = telegram) -> str:
    token = config.get("telegram_bot_token")
    if not isinstance(token, str) or not BOT_TOKEN.fullmatch(token):
        raise RuntimeError("INVALID_BOT_TOKEN")
    identity = request(token, "getMe")
    if (not isinstance(identity, dict) or identity.get("is_bot") is not True
            or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", str(identity.get("username", "")))):
        raise RuntimeError("INVALID_BOT_IDENTITY")
    name = str(identity["username"])
    info = request(token, "getWebhookInfo")
    if not isinstance(info, dict) or not isinstance(info.get("url"), str):
        raise RuntimeError("WEBHOOK_UNKNOWN")
    print(text("source.bot", bot=name, webhook=text("yes" if info["url"] else "no")))
    if info["url"]:
        if action == "takeover" and confirm == name:
            if request(token, "deleteWebhook", drop_pending_updates=False) is not True:
                raise RuntimeError("WEBHOOK_NOT_REMOVED")
            print(text("source.taken", bot=name))
        elif action != "verify-bot":
            print(text("source.hook", bot=name), file=sys.stderr)
            raise RuntimeError("WEBHOOK_PRESENT")
    if action == "install" and config.get("owner_id") is not None:
        # A preselected ID supplies no /start boundary. Never let an unattended
        # bootstrap turn messages left by a previous consumer into new tasks.
        pending = info.get("pending_update_count")
        if type(pending) is not int or pending != 0:
            print(text("source.pending"), file=sys.stderr)
            raise RuntimeError("PENDING_BOT_UPDATES")
    return name


def bind_owner(token: str, bot: str, *, request: Callable[..., Any] = telegram) -> tuple[int, int]:
    command = "/start " + secrets.token_urlsafe(18)
    print(text("source.owner", command=command, bot=bot), flush=True)
    deadline = time.monotonic() + 120
    offset = 0
    while time.monotonic() < deadline:
        updates = request(token, "getUpdates", timeout=8, offset=offset, allowed_updates=["message"])
        if not isinstance(updates, list):
            raise RuntimeError("BINDING_FAILED")
        for update in updates:
            if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                raise RuntimeError("BINDING_FAILED")
            if not offset <= update["update_id"] < 2**63 - 1:
                raise RuntimeError("BINDING_FAILED")
            offset = update["update_id"] + 1
            msg = update.get("message")
            if not isinstance(msg, dict) or "forward_origin" in msg or "forward_date" in msg:
                continue
            sender, chat = msg.get("from"), msg.get("chat")
            if (isinstance(sender, dict) and isinstance(chat, dict) and msg.get("text") == command
                    and chat.get("type") == "private" and not sender.get("is_bot")
                    and type(chat.get("id")) is int and chat["id"] == sender.get("id")
                    and type(sender.get("id")) is int and 0 < sender["id"] < 2**52
                    and time.monotonic() < deadline):
                # Persist this exact boundary. Messages later in this batch must
                # remain available to the Gateway after installation.
                return int(sender["id"]), offset
    raise RuntimeError("BINDING_EXPIRED")


def make_claim(args: argparse.Namespace, version: str) -> dict[str, Any]:
    config = read_settings(args.config)
    bot = verify_bot(config, args.action, args.confirm_bot)
    if args.action != "install":
        return {}
    owner = config.pop("owner_id", None)
    if owner is None:
        owner, config["telegram_offset"] = bind_owner(config["telegram_bot_token"], bot)
    if type(owner) is not int or not 0 < owner < 2**52:
        raise RuntimeError("INVALID_OWNER_ID")
    if args.auth == "login" and (config.get("base_url") or config.get("api_key")):
        raise RuntimeError("LOGIN_API_CONFLICT")
    if args.auth == "api":
        config.setdefault("base_url", OFFICIAL)
        if not config.get("api_key") and args.config is None:
            config["api_key"] = getpass.getpass(text("source.key", origin=OFFICIAL)).strip()
        if not config.get("api_key") or not config["base_url"]:
            raise RuntimeError("API_PAIR_REQUIRED")
    if config.get("claude_api_key"):
        config.setdefault("claude_base_url", "https://api.anthropic.com")
    if bool(config.get("claude_base_url")) != bool(config.get("claude_api_key")):
        raise RuntimeError("CLAUDE_PAIR_REQUIRED")
    if config.get("claude_api_key") and not args.claude_bin:
        raise RuntimeError("CLAUDE_BINARY_REQUIRED")
    return dict(config, allowed_user_id=owner, allowed_chat_id=owner, release_base_url="",
                gateway_version=version, health_port=args.port, auth=args.auth, codex_auth=args.auth)


def source_version() -> str:
    version = (SOURCE / "VERSION").read_text("ascii").strip()
    if not host.VERSION_RE.fullmatch(version):
        raise RuntimeError("INVALID_SOURCE_VERSION")
    for item in ("LICENSE", "THIRD_PARTY_NOTICES.md", "codex_tg/__init__.py", "requirements.lock",
                 "bin/codex-tg-manage", "systemd/codex-tg.service",
                 "bin/codex-tg-gateway", "bin/codex-tg-updater", "bin/codex-tg-selftest", "systemd/codex-tg-update@.service",
                 "systemd/" + host.REQUEST_SOCKET, "systemd/" + host.REQUEST_HANDLER, "codex_tg/updater/update_request.py",
                 "codex_tg/locales/en.json", "codex_tg/locales/zh-CN.json"):
        if (SOURCE / "gateway" / item).is_symlink():
            raise RuntimeError("UNSAFE_SOURCE_LINK")
        if not (SOURCE / "gateway" / item).is_file():
            raise RuntimeError("SOURCE_INCOMPLETE")
    validate_lock(SOURCE / "gateway/requirements.lock")
    return version


def validate_lock(lock: Path) -> str:
    packages = {}
    for line in lock.read_text("utf-8").splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*==[0-9][a-zA-Z0-9_.+-]*", value):
            raise RuntimeError("UNPINNED_REQUIREMENT")
        name, version = value.split("==")
        name = name.lower().replace("_", "-")
        if name in packages:
            raise RuntimeError("DUPLICATE_REQUIREMENT")
        packages[name] = version
    if not packages.get("openai-codex") or packages["openai-codex"] != packages.get("openai-codex-cli-bin"):
        raise RuntimeError("CODEX_VERSION_MISMATCH")
    if not host.VERSION_RE.fullmatch(packages["openai-codex"]):
        raise RuntimeError("UNKNOWN_CODEX_VERSION")
    return packages["openai-codex"]


def copy_source(stage: Path, version: str) -> None:
    for name in ("codex_tg", "bin", "systemd"):
        source = SOURCE / "gateway" / name
        for path in [source, *source.rglob("*")]:
            if path.is_symlink():
                raise RuntimeError("UNSAFE_SOURCE_LINK")
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if name == "codex_tg" and path.suffix != ".py" and not (
                "locales" in path.relative_to(source).parts and path.name in {"en.json", "zh-CN.json"}
            ):
                continue
            if name in {"bin", "systemd"} and path.relative_to(source).as_posix() not in {
                "codex-tg-manage", "codex-tg-selftest", "codex-tg-gateway", "codex-tg-updater", host.SERVICE, host.UPDATE,
                host.REQUEST_SOCKET, host.REQUEST_HANDLER,
            }:
                continue
            output = stage / name / path.relative_to(source)
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, output)
            output.chmod(0o755 if name == "bin" else 0o644)
    for filename in ("LICENSE", "THIRD_PARTY_NOTICES.md", "requirements.lock"):
        shutil.copyfile(SOURCE / "gateway" / filename, stage / filename)
        (stage / filename).chmod(0o644)
    (stage / "VERSION").write_text(version + "\n", encoding="ascii")


def run_checked(command: list[str], env: Mapping[str, str], *, capture: bool = True) -> None:
    result = subprocess.run(command, env=env, cwd="/", capture_output=capture, timeout=900)
    if result.returncode:
        if "-m" in command:
            step = command[command.index("-m") + 1]
            if step == "pip":
                print(text("source.pip"), file=sys.stderr)
        else:
            step = Path(command[0]).name
        raise RuntimeError(f"STEP_FAILED {step} {result.returncode}")


def build(stage: Path) -> None:
    validate_lock(stage / "requirements.lock")
    print(text("source.build"), flush=True)
    env = host.clean_build_env({})
    wheelhouse = os.environ.get("CODEX_TG_TEST_PIP_FIND_LINKS", "")
    if wheelhouse and os.environ.get("CODEX_TG_TEST_NO_INDEX") == "1" and api_origin() != API_BASE:
        if not Path(wheelhouse).is_absolute() or not Path(wheelhouse).is_dir():
            raise RuntimeError("INVALID_TEST_WHEELHOUSE")
        env.update(PIP_FIND_LINKS=wheelhouse, PIP_NO_INDEX="1")
    run_checked([sys.executable, "-I", "-m", "venv", str(stage / ".venv")], env)
    python = str(stage / ".venv/bin/python")
    run_checked([python, "-I", "-m", "pip", "install", "--only-binary=:all:", "--no-deps", "-r",
                 str(stage / "requirements.lock")], env)
    run_checked([python, "-I", "-m", "pip", "check"], env)


def verify_upgrade(manifest: Path | None, supplied_key: Path | None, stage: Path) -> str:
    """Use a locally pinned key, never a key advertised inside the archive."""
    key = host.ENV.with_name("codex-tg-release.pub")
    if not key.exists() and supplied_key:
        key = supplied_key
    if not manifest or not key.is_absolute():
        raise RuntimeError("SIGNED_MANIFEST_REQUIRED")
    host.check_directory(key.parent)
    host.check_file(key, must_exist=True)
    signature = manifest.with_name(manifest.name + ".sig")
    # Copy only the verified bytes into private staging. Do not reopen mutable inputs.
    with tempfile.TemporaryDirectory(dir=stage.parent) as name:
        tmp = Path(name)
        if manifest.stat().st_size > 1024 * 1024 or signature.stat().st_size != 64:
            raise RuntimeError("INVALID_MANIFEST_OR_SIGNATURE")
        raw = manifest.read_bytes()
        (tmp / "manifest").write_bytes(raw)
        (tmp / "sig").write_bytes(signature.read_bytes())
        (tmp / "public.pem").write_bytes(key.read_bytes())
        env = host.clean_build_env({})
        der = subprocess.check_output(["openssl", "pkey", "-pubin", "-in", str(tmp / "public.pem"), "-outform", "DER"],
                                      env=env, stderr=subprocess.DEVNULL)
        if len(der) != 44 or not der.startswith(bytes.fromhex("302a300506032b6570032100")):
            raise RuntimeError("ED25519_KEY_REQUIRED")
        run_checked(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(tmp / "public.pem"), "-rawin",
                     "-in", str(tmp / "manifest"), "-sigfile", str(tmp / "sig")], env)
        payload = json.loads(raw)
        version = payload["version"]
        if not host.VERSION_RE.fullmatch(version) or payload["archive"] != f"codex-tg-{version}.tar.gz":
            raise RuntimeError("INVALID_RELEASE")
        installed = host.ROOT / "current/VERSION"
        if installed.exists():
            current = installed.read_text("ascii").strip()
            if not host.VERSION_RE.fullmatch(current) or tuple(map(int, version.split("."))) < tuple(map(int, current.split("."))):
                raise RuntimeError("DOWNGRADE_REFUSED")
        archive = manifest.parent / payload["archive"]
        if archive.stat().st_size > 128 * 1024 * 1024:
            raise RuntimeError("ARCHIVE_TOO_LARGE")
        data = archive.read_bytes()
        if len(data) != payload["size"] or hashlib.sha256(data).hexdigest() != payload["sha256"]:
            raise RuntimeError("SHA256_MISMATCH")
        import io
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
            host.extract_release(bundle, stage)
        if (stage / "VERSION").read_text("ascii").strip() != version:
            raise RuntimeError("RELEASE_VERSION_MISMATCH")
        pinned = validate_lock(stage / "requirements.lock")
        if installed.parent.exists():
            if not installed.is_file():
                raise RuntimeError("UNKNOWN_GATEWAY_VERSION")
            host.require_codex_upgrade(installed.parent, pinned)
        shutil.copyfile(tmp / "public.pem", stage / "verified-release.pub")
    return str(version)


def run(args: argparse.Namespace) -> None:
    os.environ["CODEX_TG_LANGUAGE"] = args.locale
    os.environ["PATH"] = host.SYSTEM_PATH
    os.umask(0o077)
    if args.action in {"verify-bot", "takeover"}:
        host.require_root()
        make_claim(args, "")
        return
    host.check_dependencies()
    version = source_version()
    marker = host.ROOT / "installation.json"
    fresh = not marker.is_file()
    pending = host.ROOT / "pending.json"
    if args.action != "rollback" and pending.exists():
        raise RuntimeError("PENDING_RECOVERY")
    if args.action in {"preflight", "install", "check"} and host.restricted_user_namespaces():
        print(text("source.sandbox_notice"), file=sys.stderr)
    if args.action == "preflight":
        host.check_layout(fresh=fresh and not host.retryable_install())
        if fresh:
            host.assert_port_free(args.port)
        else:
            print(text("source.existing"))
        print(text("source.preflight", version=version, port=args.port))
        return
    host.require_root()
    host.check_layout(fresh=fresh and args.action == "install" and not host.retryable_install())
    if args.action == "install" and not fresh:
        # Run the retained manager. A repeated install cannot replace code, credentials or owner.
        if json.loads(marker.read_bytes()).get("uninstalled") is True:
            print(text("source.resume"), flush=True)
            args.action = "resume"
        else:
            print(text("source.existing"))
            args.action = "check"
    if args.action in {"check", "mode", "rollback", "uninstall", "resume"}:
        current = host.ROOT / "current"
        if pending.exists() and args.action == "rollback":
            manager = json.loads(pending.read_bytes()).get("manager")
            if manager:
                if not isinstance(manager, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-f0-9]+)?", manager):
                    raise RuntimeError("UNSAFE_RECOVERY_MANAGER")
                current = host.ROOT / "releases" / manager
                host.check_directory(current)
        if not (current / "bin/codex-tg-manage").is_file():
            raise RuntimeError("NO_INSTALLATION")
        command = [str(current / ".venv/bin/python"), "-I", "-B", str(current / "bin/codex-tg-manage"), args.action]
        if args.mode:
            command.extend(["--mode", args.mode])
        if args.accept_full_access:
            command.append("--accept-full-access")
        if args.accept_rollback:
            command.append("--accept-rollback")
        run_checked(command, {**host.clean_build_env({}), "CODEX_TG_LANGUAGE": args.locale}, capture=False)
        return
    if args.action == "install":
        host.assert_port_free(args.port)
    elif not host.ENV.exists() or not (host.ROOT / "current").is_symlink():
        raise RuntimeError("NO_INSTALLATION")
    with tempfile.TemporaryDirectory(prefix="codex-tg-source-") as name:
        work = Path(name)
        stage = work / "candidate"
        stage.mkdir()
        options = ["--env-file", str(work / "new.env")]
        if args.action == "install":
            copy_source(stage, version)
            claim = make_claim(args, version)
            target = work / "claim.json"
            target.write_text(json.dumps(claim), encoding="utf-8")
            options += ["--claim", str(target), "--auth", args.auth]
            if args.bot_language:
                options += ["--bot-language", args.bot_language]
        else:
            version = verify_upgrade(args.manifest, args.public_key, stage)
            options += ["--public-key", str(stage / "verified-release.pub")]
        if args.claude_bin:
            options += ["--claude-bin", str(args.claude_bin.resolve()), "--claude-sha256", args.claude_sha256]
        build(stage)
        env = {**host.clean_build_env({}), "CODEX_TG_LANGUAGE": args.locale}
        if api_origin() != API_BASE:
            env.update(CODEX_TG_TELEGRAM_API_BASE=api_origin(), CODEX_TG_ALLOW_INSECURE_TEST_URLS="1")
        run_checked([str(stage / ".venv/bin/python"), "-I", "-B", str(stage / "bin/codex-tg-manage"),
                     args.action, "--stage", str(stage), *options], env, capture=False)
    if args.action == "install" and args.auth == "login":
        print(text("source.login"))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        run(args)
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        reason = str(exc) if isinstance(exc, RuntimeError) and re.fullmatch(r"[A-Z][A-Z0-9_]+(?: [\w/.:@-]+)*", str(exc)) else type(exc).__name__
        print(text("source.failure", args.locale, reason=reason), file=sys.stderr)
        if args.action == "preflight":
            print(text("source.requirements", args.locale), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
