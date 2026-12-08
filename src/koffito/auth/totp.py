"""TOTP codes (RFC 6238: HMAC-SHA1, 30-second steps, 6 digits) — what authenticator apps do.

The shared secret is kept encrypted at rest with AES-GCM under a key derived from
AUTH_JWT_SECRET, so a database dump alone does not give away anyone's second factor.
"""

import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
from urllib.parse import quote, urlencode

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

STEP = 30
DIGITS = 6
WINDOW = 1  # accept the previous/next step too (clock drift)


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii")


def code_at(secret: str, step: int) -> str:
    key = base64.b32decode(secret, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def matching_step(
    secret: str, code: str, *, after: int | None, now: float | None = None
) -> int | None:
    """The time step `code` is valid for, or None. Steps <= `after` (already used) never match."""
    code = code.strip().replace(" ", "")
    if len(code) != DIGITS or not code.isdigit():
        return None
    current = int((now if now is not None else time.time()) // STEP)
    for step in range(current - WINDOW, current + WINDOW + 1):
        if (after is None or step > after) and hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def otpauth_uri(secret: str, email: str, issuer: str = "Koffito") -> str:
    label = quote(f"{issuer}:{email}")
    return f"otpauth://totp/{label}?" + urlencode(
        {"secret": secret, "issuer": issuer, "digits": DIGITS, "period": STEP}
    )


def _key(master: str) -> bytes:
    return hashlib.sha256(b"koffito-totp:" + master.encode("utf-8")).digest()


def encrypt(secret: str, master: str) -> str:
    nonce = os.urandom(12)
    sealed = AESGCM(_key(master)).encrypt(nonce, secret.encode("ascii"), b"totp")
    return base64.urlsafe_b64encode(nonce + sealed).decode("ascii")


def decrypt(blob: str, master: str) -> str:
    raw = base64.urlsafe_b64decode(blob.encode("ascii"))
    return AESGCM(_key(master)).decrypt(raw[:12], raw[12:], b"totp").decode("ascii")
