"""AES-256-GCM encryption for OAuth/BYOK secrets and deterministic idempotency keys."""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
from uuid import UUID

import redis.asyncio as aioredis
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.core.config import get_settings

logger = logging.getLogger(__name__)
_LOCALHOST_REDIS_RE = re.compile(r"^(rediss?://(?:[^/@]+@)?)localhost(?=[:/]|$)", re.IGNORECASE)


def normalize_local_redis_url(redis_url: str) -> str:
    """Rewrite localhost to IPv4 127.0.0.1 to avoid Windows IPv6 ::1 loopback timeouts."""
    return _LOCALHOST_REDIS_RE.sub(r"\g<1>127.0.0.1", redis_url)


def _open_redis_client(redis_url: str):
    """Open an async Redis client with normalized loopback host and fast socket bounds."""
    return aioredis.from_url(
        normalize_local_redis_url(redis_url),
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )


class ReplayStoreUnavailableError(RuntimeError):
    """Raised when the shared Redis replay store cannot be reached (fail-closed)."""


class RateLimitStoreUnavailableError(RuntimeError):
    """Raised when the shared Redis rate-limit store cannot be reached (fail-closed)."""


async def consume_replay_token(
    namespace: str,
    token_id: str,
    ttl_seconds: int = 900,
) -> bool:
    """Record a single-use token in shared Redis; fails closed if Redis is unavailable."""
    cache_key = f"replay:{namespace}:{token_id}"
    ttl = max(1, int(ttl_seconds))
    redis_url = get_settings().redis_url
    if not redis_url:
        raise ReplayStoreUnavailableError(
            "Shared replay protection store is not configured."
        )

    client = None
    try:
        client = _open_redis_client(redis_url)
        was_set = await client.set(cache_key, "1", ex=ttl, nx=True)
        return bool(was_set)
    except Exception as exc:
        logger.error("Shared Redis replay store unavailable (%s); failing closed.", exc)
        raise ReplayStoreUnavailableError(
            "Replay protection store is temporarily unavailable."
        ) from exc
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


async def consume_rate_limit_bucket(key: str, window_seconds: int = 60) -> int:
    """Increment a shared fixed-window rate-limit counter, failing closed on Redis errors."""
    redis_url = get_settings().redis_url
    if not redis_url:
        raise RateLimitStoreUnavailableError("Shared rate-limit store is not configured.")

    script = """
    local count = redis.call('INCR', KEYS[1])
    if count == 1 or redis.call('TTL', KEYS[1]) < 0 then
        redis.call('EXPIRE', KEYS[1], ARGV[1])
    end
    return count
    """
    client = None
    try:
        client = _open_redis_client(redis_url)
        count = await client.eval(
            script,
            1,
            f"rate-limit:{key}",
            max(1, int(window_seconds)),
        )
        return int(count)
    except Exception as exc:
        logger.error("Shared Redis rate-limit store unavailable; failing closed.")
        raise RateLimitStoreUnavailableError(
            "Rate limiting is temporarily unavailable."
        ) from exc
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


def derive_hmac_signing_key(purpose: str, master_key: str | None = None) -> bytes:
    """Derive a domain-separated 32-byte HMAC key so signing never reuses raw AES key material."""
    raw = (master_key or get_settings().encryption_master_key).strip()
    return hashlib.sha256(f"{purpose}:{raw}".encode()).digest()


def _derive_aes256_key(raw_key: str) -> bytes:
    """Decode a 32-byte key from base64url/hex or derive 32 bytes via SHA-256."""
    candidate = raw_key.strip()
    try:
        decoded = base64.urlsafe_b64decode(candidate + "=" * (-len(candidate) % 4))
        if len(decoded) == 32:
            return decoded
    except (ValueError, binascii.Error):
        pass

    try:
        decoded_hex = bytes.fromhex(candidate)
        if len(decoded_hex) == 32:
            return decoded_hex
    except ValueError:
        pass

    return hashlib.sha256(candidate.encode("utf-8")).digest()


def encrypt_secret(plaintext: str, master_key: str | None = None) -> str:
    """Encrypt a secret string using AES-256-GCM; returns 'v1:<b64url(nonce + ciphertext)>'."""
    if plaintext == "":
        return ""
    key_bytes = _derive_aes256_key(master_key or get_settings().encryption_master_key)
    aesgcm = AESGCM(key_bytes)
    nonce = os.urandom(12)
    ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)
    token = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
    return f"v1:{token}"


def decrypt_secret(encrypted_value: str, master_key: str | None = None) -> str:
    """Decrypt an AES-256-GCM encrypted payload produced by encrypt_secret."""
    if not encrypted_value:
        return ""
    payload = encrypted_value
    payload = payload.removeprefix("v1:")
    raw = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    if len(raw) < 13:
        raise ValueError("Invalid encrypted payload length.")
    nonce, ciphertext = raw[:12], raw[12:]
    key_bytes = _derive_aes256_key(master_key or get_settings().encryption_master_key)
    aesgcm = AESGCM(key_bytes)
    return aesgcm.decrypt(nonce, ciphertext, None).decode("utf-8")


def encrypt_byok_keys(
    keys: dict[str, str],
    master_key: str | None = None,
) -> dict[str, str]:
    """Encrypt a dictionary of provider -> API key strings."""
    return {
        provider: encrypt_secret(secret, master_key=master_key)
        for provider, secret in keys.items()
        if secret
    }


def decrypt_byok_keys(
    encrypted_keys: dict[str, str] | None,
    master_key: str | None = None,
) -> dict[str, str]:
    """Decrypt a dictionary of provider -> encrypted API key strings."""
    if not encrypted_keys:
        return {}
    return {
        provider: decrypt_secret(cipher, master_key=master_key)
        for provider, cipher in encrypted_keys.items()
        if cipher
    }


def compute_idempotency_key(
    tenant_id: UUID | str,
    campaign_id: UUID | str,
    platform: str,
) -> str:
    """Compute deterministic sha256(f'{tenant_id}:{campaign_id}:{platform}')."""
    normalized = f"{tenant_id!s}:{campaign_id!s}:{platform.lower().strip()}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
