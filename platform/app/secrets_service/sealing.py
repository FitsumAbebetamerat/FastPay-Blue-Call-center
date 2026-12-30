"""Sealing saved secrets with versioned keys (9.3).

Format v2:  <prefix>2.<key id>.<base64url(nonce 12 bytes + AES-256-GCM ciphertext and tag)>
  prefix    m = mail, channel and single sign-on secrets; v = two-step sign-in seeds (each has its own derived key)
  key id    first 8 hex characters of HMAC-SHA256(master, "fastcc-key-id"): names the master key without revealing it
  key       HMAC-SHA256(master, "fastcc-seal-v2|" + purpose)

Readers accept v2 under any key of the keyring and the 8.x formats (m1., v1.) under any key, so a rotation never makes a saved
secret unreadable; app/rotate.py re-seals everything with the current key in v2."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Callable



def key_id(master: str) -> str:
    return hmac.new(master.encode(), b"fastcc-key-id", hashlib.sha256).hexdigest()[:8]


def _k(master: str, purpose: str) -> bytes:
    return hmac.new(master.encode(), b"fastcc-seal-v2|" + purpose.encode(), hashlib.sha256).digest()


def seal_v2(prefix: str, purpose: str, plain: str, master: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce, kid = os.urandom(12), key_id(master)
    aad = f"{prefix}2.{kid}".encode()
    ct = AESGCM(_k(master, purpose)).encrypt(nonce, plain.encode(), aad)
    return f"{prefix}2.{kid}." + base64.urlsafe_b64encode(nonce + ct).decode().rstrip("=")


def open_v2(prefix: str, purpose: str, token: str, keys: list[str]) -> tuple[str, int]:
    """(plain text, index of the key that opened it: 0 = current)."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _, kid, body = token.split(".", 2)
    raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    order = sorted(range(len(keys)), key=lambda i: key_id(keys[i]) != kid)        # the named key first, then the rest
    for i in order:
        try:
            return AESGCM(_k(keys[i], purpose)).decrypt(raw[:12], raw[12:], f"{prefix}2.{kid}".encode()).decode(), i
        except InvalidTag:
            continue
    raise ValueError("no key in the keyring opens this value")


def open_any(token: str, keys: list[str], legacy: Callable[[str, str], str], prefix: str, purpose: str) -> tuple[str, int]:
    """v2 or the 8.x format, under any key. legacy(token, master) is the old reader for one key."""
    if not keys:
        raise ValueError("no key is set")
    if token.startswith(f"{prefix}2."):
        return open_v2(prefix, purpose, token, keys)
    for i, k in enumerate(keys):
        try:
            return legacy(token, k), i
        except ValueError:
            continue
    raise ValueError("no key in the keyring opens this value")


def platform_keys(purpose: str) -> list[str]:
    from . import keyring
    return keyring("platform/secret-key", purpose)


def phone_keys(purpose: str) -> list[str]:
    from . import keyring
    return keyring("pbx/phone-secret", purpose)
