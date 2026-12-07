"""Persistent signing key and expiring HMAC-signed session tokens."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

from backend.config import Settings

SESSION_COOKIE = "bookinistic_session"
SESSION_LIFETIME_SECONDS = 30 * 24 * 60 * 60


def load_signing_key(settings: Settings) -> bytes:
    """Load the configured key or publish a complete generated key atomically."""
    if settings.app_secret_key:
        return settings.app_secret_key.encode("utf-8")

    key_path = settings.resolved_data_dir / ".secret_key"
    try:
        return _read_signing_key(key_path)
    except FileNotFoundError:
        pass

    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_file = NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=key_path.parent, delete=False
    )
    temporary_path = Path(key_file.name)
    try:
        with key_file:
            key_file.write(secrets.token_hex(32) + "\n")
        # Publishing without replacement lets simultaneous starts share one key.
        key_path.hardlink_to(temporary_path)
    except FileExistsError:
        pass
    finally:
        temporary_path.unlink(missing_ok=True)

    return _read_signing_key(key_path)


def _read_signing_key(path: Path) -> bytes:
    key = path.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"Empty session signing key: {path}")
    return key.encode("utf-8")


def _sign(key: bytes, payload: str) -> str:
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def issue_session(key: bytes, user_id: int) -> str:
    expires_at = int(time.time()) + SESSION_LIFETIME_SECONDS
    payload = f"{user_id}.{expires_at}"
    return f"{payload}.{_sign(key, payload)}"


def session_user_id(key: bytes, token: str) -> int | None:
    if len(token) > 128 or not token.isascii():
        return None

    payload, separator, signature = token.rpartition(".")
    if not separator or not hmac.compare_digest(signature, _sign(key, payload)):
        return None

    user_id, separator, expires_at = payload.partition(".")
    if not separator or not user_id.isdecimal() or not expires_at.isdecimal():
        return None
    if int(expires_at) <= int(time.time()):
        return None
    return int(user_id)
