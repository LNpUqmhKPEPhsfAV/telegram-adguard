from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


def _fernet(secret: str) -> Fernet:
    # A purpose-separated derivation so the same WEBUI_SECRET_KEY is never used
    # directly as both a session-signing key and an encryption key.
    digest = hashlib.sha256(f"adguard-ai-key-v1:{secret}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str, secret: str) -> str:
    return _fernet(secret).encrypt(value.strip().encode("utf-8")).decode("ascii")


def decrypt_secret(token: str, secret: str) -> str:
    try:
        return _fernet(secret).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ValueError("AI API Key 无法解密（WEBUI_SECRET_KEY 是否发生变化？）") from exc


def secret_hint(value: str) -> str:
    value = value.strip()
    if len(value) <= 4:
        return "••••"
    return f"…{value[-4:]}"
