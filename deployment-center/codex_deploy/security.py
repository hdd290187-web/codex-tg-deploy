"""Cryptographic, password hashing, redaction, and atomic file primitives."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PASSWORD_HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)


def random_token(size: int = 32) -> str:
    return secrets.token_urlsafe(size)


def token_hash(token: str, pepper: bytes) -> str:
    return hmac.new(pepper, token.encode("utf-8"), hashlib.sha256).hexdigest()


def derive_csrf_token(session_id_hash: str, pepper: bytes) -> str:
    """Derive a stable per-session CSRF token keyed by server pepper.

    Because the token is deterministically derived from the session ID hash and
    the secret server pepper, multiple concurrent tabs in the same browser
    session share the same valid CSRF token without mutating SQLite on GET.
    """
    digest = hmac.new(
        pepper,
        b"csrf:v1:" + session_id_hash.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return PASSWORD_HASHER.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


class SecretBox:
    """AES-256-GCM authenticated encryption box with explicit AAD purpose."""

    def __init__(self, key: bytes) -> None:
        self._aes = AESGCM(key)

    def seal(self, value: dict[str, Any], *, purpose: str) -> str:
        nonce = os.urandom(12)
        raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        encrypted = self._aes.encrypt(nonce, raw, purpose.encode("ascii"))
        return base64.urlsafe_b64encode(nonce + encrypted).decode("ascii")

    def open(self, value: str, *, purpose: str) -> dict[str, Any]:
        packed = base64.urlsafe_b64decode(value.encode("ascii"))
        raw = self._aes.decrypt(packed[:12], packed[12:], purpose.encode("ascii"))
        decoded = json.loads(raw)
        if not isinstance(decoded, dict):
            raise ValueError("encrypted payload is not an object")
        return decoded


def redact(text: str, *secrets_to_hide: str) -> str:
    """Hide credentials in API errors, command URLs, free text and HTTP diagnostics."""
    result = text
    for secret in secrets_to_hide:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    result = re.sub(r"(?i)(https?://)[^\s/@]+@", r"\1[REDACTED]@", result)
    result = re.sub(r"(?i)(/(?:api/install/claim|i)/)[^\s?\"'<>]+", r"\1[REDACTED]", result)
    result = re.sub(r"(?i)(/bot)[0-9]{6,15}(?::|%3a)[A-Za-z0-9_-]+", r"\1[REDACTED]", result)
    result = re.sub(r"(?i)(/start(?:@\w+)?\s+|[?&]start=)[A-Za-z0-9_-]+", r"\1[REDACTED]", result)
    result = re.sub(r"(?i)(\bbearer\s+)[^\s,;\"']+", r"\1[REDACTED]", result)
    result = re.sub(
        r"(?i)([\w-]{0,64}(?:api[-_]?key|token|password|passwd|secret|codex_deploy_session|authorization)"
        r"[\"']?\s*[:=]\s*[\"']?)(?!bearer\s)[^\s\"'&,;}]+", r"\1[REDACTED]", result,
    )
    result = re.sub(r"\b[0-9]{6,15}(?::|%3[Aa])[A-Za-z0-9_-]{20,}", "[REDACTED_BOT_TOKEN]", result)
    result = re.sub(r"\bsk-[A-Za-z0-9._-]{8,}", "[REDACTED_API_KEY]", result)
    result = re.sub(r"(?i)([?&]after_id=)[^\s&]+", r"\1[REDACTED]", result)
    return result


class _CredentialFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn's AccessFormatter unpacks the original five positional arguments.
        if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
            client, method, path, version, status = record.args
            record.args = (client, method, redact(str(path)), version, status)
        else:
            original = record.getMessage()
            cleaned = redact(original)
            if original != cleaned:
                record.msg, record.args = cleaned, ()
        return True


_CREDENTIAL_FILTER = _CredentialFilter()


def install_log_redaction() -> None:
    """Install once per logger, including when the ASGI app is constructed more than once."""
    # Propagated records bypass filters on the parent logger. Starlette's
    # TestClient can use httpx2 while deployed services still use httpx.
    for name in ("httpx", "httpx2", "uvicorn.access", "uvicorn.error"):
        logging.getLogger(name).addFilter(_CREDENTIAL_FILTER)
    for family in ("httpcore", "httpcore2"):
        for suffix in ("", ".http11", ".http2", ".connection", ".proxy", ".socks"):
            logging.getLogger(family + suffix).addFilter(_CREDENTIAL_FILTER)


def load_ed25519_public_key(path: Path) -> Ed25519PublicKey:
    key = serialization.load_pem_public_key(path.read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError(f"{path} is not an Ed25519 public key")
    return key


def load_ed25519_private_key(path: Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError(f"{path} is not an Ed25519 private key")
    return key


def public_key_pem(path: Path) -> str:
    key = load_ed25519_public_key(path)
    return key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def verify_ed25519_signature(public_key_path: Path, payload: bytes, signature: bytes) -> bool:
    if len(signature) != 64:
        return False
    try:
        key = load_ed25519_public_key(public_key_path)
        key.verify(signature, payload)
        return True
    except (OSError, ValueError, InvalidSignature):
        return False


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Atomically write bytes to ``path`` safely across POSIX and Windows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
