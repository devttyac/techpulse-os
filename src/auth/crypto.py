"""Cryptographic primitives for TP24 sole-admin auth, TOTP MFA, and AES-256-GCM seed protection."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import time
from typing import Optional, Tuple
from urllib.parse import quote

import argon2
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.auth.contracts import RECOVERY_CODE_COUNT, TOTP_DIGITS, TOTP_STEP_SECONDS, TOTP_WINDOW_STEPS


_ARGON2_HASHER = argon2.PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=1,
    hash_len=32,
    salt_len=16,
    type=argon2.Type.ID,
)

# Precomputed dummy Argon2id hash to equalize timing when the admin username mismatches.
_DUMMY_ARGON2_HASH = _ARGON2_HASHER.hash("dummy-timing-equalizer-not-a-credential")

_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_HEX_64_RE = re.compile(r"[0-9a-fA-F]{64}\Z")
_URLSAFE_B64_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}\Z")
_STD_B64_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}\Z")
_TOTP_CODE_RE = re.compile(r"[0-9]{6}\Z")


class MfaKeyError(RuntimeError):
    """MFA encryption key is missing, invalid, or conflicts with provider key."""


class MfaCryptoError(RuntimeError):
    """MFA seed ciphertext is corrupt, tampered, or mismatched."""


def constant_time_equals(a: str | bytes, b: str | bytes) -> bool:
    """Compare two strings or byte sequences in constant time without TypeError on non-ASCII."""
    if isinstance(a, str):
        a_bytes = a.encode("utf-8")
    elif isinstance(a, (bytes, bytearray)):
        a_bytes = bytes(a)
    else:
        return False
    if isinstance(b, str):
        b_bytes = b.encode("utf-8")
    elif isinstance(b, (bytes, bytearray)):
        b_bytes = bytes(b)
    else:
        return False
    return hmac.compare_digest(a_bytes, b_bytes)


def sha256_hex(value: str | bytes) -> str:
    """Return lowercase SHA-256 hex digest."""
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return hashlib.sha256(raw).hexdigest()


def generate_opaque_token(nbytes: int = 32) -> str:
    """Generate a cryptographically random URL-safe opaque token."""
    if nbytes < 16:
        raise ValueError("token entropy must be at least 128 bits")
    return secrets.token_urlsafe(nbytes)


def token_verifier(token: str) -> str:
    """Compute SHA-256 verifier for opaque session, CSRF, or bootstrap tokens."""
    if not isinstance(token, str) or not token:
        raise ValueError("token must be a non-empty string")
    return sha256_hex(token)


def verify_token_digest(token: str, expected_digest: str) -> bool:
    """Verify an opaque token against its stored SHA-256 hex digest in constant time."""
    if not isinstance(token, str) or not token or not isinstance(expected_digest, str):
        return False
    return constant_time_equals(sha256_hex(token), expected_digest)


def hash_password(password: str) -> str:
    """Hash a password using Argon2id (t=3, m=65536 KiB, p=1)."""
    if not isinstance(password, str) or not password or len(password) > 1024:
        raise ValueError("password must be a non-empty bounded string")
    return _ARGON2_HASHER.hash(password)


def verify_password(stored_hash: Optional[str], candidate: Optional[str]) -> bool:
    """Verify candidate password against stored Argon2id hash; equalizes missing hash timing."""
    if not isinstance(candidate, str) or not candidate or len(candidate) > 1024:
        return False
    target = stored_hash if isinstance(stored_hash, str) and stored_hash.startswith("$argon2id$") else _DUMMY_ARGON2_HASH
    try:
        verified = _ARGON2_HASHER.verify(target, candidate)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False
    return bool(verified) and isinstance(stored_hash, str) and stored_hash.startswith("$argon2id$")


def normalize_recovery_code(code: str) -> str:
    """Normalize a single-use recovery code for verifier comparison."""
    if not isinstance(code, str):
        return ""
    return re.sub(r"[\s-]+", "", code.strip()).upper()


def recovery_code_verifier(code: str) -> str:
    """Return SHA-256 verifier for a normalized recovery code."""
    normalized = normalize_recovery_code(code)
    if not normalized:
        raise ValueError("recovery code must be non-empty")
    return sha256_hex(normalized)


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> Tuple[str, ...]:
    """Generate distinct formatted single-use recovery codes (XXXX-XXXX-XXXX)."""
    if count < 1:
        raise ValueError("recovery code count must be positive")
    codes = []
    seen = set()
    while len(codes) < count:
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(12))
        if raw in seen:
            continue
        seen.add(raw)
        codes.append(f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}")
    return tuple(codes)


def generate_totp_secret(nbytes: int = 20) -> str:
    """Generate an unpadded Base32 TOTP secret (160-bit default)."""
    if nbytes < 16:
        raise ValueError("TOTP secret must be at least 128 bits")
    return base64.b32encode(secrets.token_bytes(nbytes)).decode("ascii").rstrip("=")


def _decode_base32_secret(secret_b32: str) -> bytes:
    if not isinstance(secret_b32, str) or not secret_b32.strip():
        raise ValueError("invalid Base32 TOTP secret")
    cleaned = re.sub(r"\s+", "", secret_b32).upper()
    pad_len = (-len(cleaned)) % 8
    padded = cleaned + ("=" * pad_len)
    try:
        return base64.b32decode(padded, casefold=False)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid Base32 TOTP secret") from exc


def totp_step_for_time(timestamp: Optional[float] = None, step_seconds: int = TOTP_STEP_SECONDS) -> int:
    """Return integer TOTP time step for UTC epoch seconds."""
    ts = time.time() if timestamp is None else float(timestamp)
    if ts < 0:
        raise ValueError("timestamp must be non-negative")
    return int(ts // step_seconds)


def compute_totp(secret_b32: str, step: int, digits: int = TOTP_DIGITS) -> str:
    """Compute RFC 6238 HMAC-SHA1 TOTP code for an explicit integer step."""
    if type(step) is not int or step < 0:
        raise ValueError("TOTP step must be a non-negative integer")
    key = _decode_base32_secret(secret_b32)
    msg = struct.pack(">Q", step)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    truncated = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{truncated % (10 ** digits):0{digits}d}"


def verify_totp_code(
    secret_b32: str,
    code: str,
    *,
    now: Optional[float] = None,
    window_steps: int = TOTP_WINDOW_STEPS,
    min_valid_step: Optional[int] = None,
) -> Optional[int]:
    """Verify a 6-digit TOTP code within +-window_steps; reject steps <= min_valid_step."""
    if not isinstance(code, str):
        return None
    cleaned = code.strip()
    if not _TOTP_CODE_RE.fullmatch(cleaned):
        return None
    current_step = totp_step_for_time(now)
    matched_step: Optional[int] = None
    for delta in range(-window_steps, window_steps + 1):
        step = current_step + delta
        if step < 0:
            continue
        expected = compute_totp(secret_b32, step)
        if constant_time_equals(cleaned, expected):
            matched_step = step
    if matched_step is None:
        return None
    if min_valid_step is not None and matched_step <= min_valid_step:
        return None
    return matched_step


def build_otpauth_uri(secret_b32: str, account_name: str, issuer: str = "TechPulse OS") -> str:
    """Build an RFC-compatible otpauth://totp/ URI for QR/authenticator enrollment."""
    if not isinstance(account_name, str) or not account_name.strip():
        raise ValueError("account_name required")
    _decode_base32_secret(secret_b32)
    label = f"{quote(issuer, safe='')}:{quote(account_name.strip(), safe='')}"
    return (
        f"otpauth://totp/{label}"
        f"?secret={secret_b32}&issuer={quote(issuer, safe='')}"
        f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP_SECONDS}"
    )


def _decode_aes256_key(raw: str, *, env_name: str) -> bytes:
    if not isinstance(raw, str):
        raise MfaKeyError(f"{env_name} must be a string")
    cleaned = raw.strip()
    if not cleaned:
        raise MfaKeyError(f"{env_name} is missing")
    if _HEX_64_RE.fullmatch(cleaned):
        return bytes.fromhex(cleaned)
    if len(cleaned) % 4 == 1:
        raise MfaKeyError(f"{env_name} must encode exactly 256 bits (32 bytes) as hex or base64")
    padded = cleaned + ("=" * ((-len(cleaned)) % 4))
    candidates = []
    if _URLSAFE_B64_RE.fullmatch(padded):
        candidates.append((_URLSAFE_B64_RE, b"-_"))
    if _STD_B64_RE.fullmatch(padded):
        candidates.append((_STD_B64_RE, None))
    for _pattern, altchars in candidates:
        try:
            if altchars is None:
                candidate = base64.b64decode(padded.encode("ascii"), validate=True)
            else:
                candidate = base64.b64decode(padded.encode("ascii"), altchars=altchars, validate=True)
        except (binascii.Error, UnicodeEncodeError, ValueError):
            continue
        if len(candidate) == 32:
            return candidate
    raise MfaKeyError(f"{env_name} must encode exactly 256 bits (32 bytes) as hex or base64")


def load_mfa_encryption_key(environ=None) -> bytes:
    """Load TECHPULSE_MFA_ENCRYPTION_KEY and enforce strict separation from provider key."""
    env = os.environ if environ is None else environ
    raw_mfa = env.get("TECHPULSE_MFA_ENCRYPTION_KEY", "")
    mfa_key = _decode_aes256_key(raw_mfa, env_name="TECHPULSE_MFA_ENCRYPTION_KEY")
    raw_provider = env.get("TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY", "").strip()
    if raw_provider:
        if constant_time_equals(raw_mfa.strip(), raw_provider):
            raise MfaKeyError(
                "TECHPULSE_MFA_ENCRYPTION_KEY must be strictly distinct from TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY"
            )
        try:
            provider_key = _decode_aes256_key(raw_provider, env_name="TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY")
        except MfaKeyError:
            provider_key = None
        if provider_key is not None and constant_time_equals(mfa_key, provider_key):
            raise MfaKeyError(
                "TECHPULSE_MFA_ENCRYPTION_KEY must be strictly distinct from TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY"
            )
    return mfa_key


def _build_mfa_aad(*, account_id: str, purpose: str, version: int) -> bytes:
    return json.dumps(
        {"account": account_id, "purpose": purpose, "version": version},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def encrypt_mfa_seed(
    seed_b32: str,
    *,
    key: bytes,
    account_id: str,
    purpose: str = "totp_seed",
    version: int = 1,
) -> dict:
    """Encrypt an MFA seed with AES-256-GCM, a fresh 96-bit nonce, and bound AAD."""
    if not isinstance(key, bytes) or len(key) != 32:
        raise MfaKeyError("AES-256-GCM requires a 32-byte key")
    _decode_base32_secret(seed_b32)
    if not isinstance(account_id, str) or not account_id or not isinstance(purpose, str) or not purpose:
        raise ValueError("account_id and purpose are required for AAD binding")
    nonce = os.urandom(12)
    aad = _build_mfa_aad(account_id=account_id, purpose=purpose, version=version)
    ciphertext = AESGCM(key).encrypt(nonce, seed_b32.encode("utf-8"), aad)
    return {
        "v": version,
        "alg": "AES-256-GCM",
        "purpose": purpose,
        "account": account_id,
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
    }


def decrypt_mfa_seed(
    envelope: dict,
    *,
    key: bytes,
    account_id: str,
    purpose: str = "totp_seed",
    version: int = 1,
) -> str:
    """Decrypt and authenticate an AES-256-GCM MFA seed envelope; fail closed on any tamper."""
    if not isinstance(key, bytes) or len(key) != 32:
        raise MfaKeyError("AES-256-GCM requires a 32-byte key")
    expected_keys = {"v", "alg", "purpose", "account", "nonce_b64", "ciphertext_b64"}
    if (
        not isinstance(envelope, dict)
        or set(envelope) != expected_keys
        or type(version) is not int
        or type(envelope.get("v")) is not int
        or envelope.get("v") != version
        or envelope.get("alg") != "AES-256-GCM"
        or envelope.get("purpose") != purpose
        or envelope.get("account") != account_id
    ):
        raise MfaCryptoError("MFA seed envelope metadata mismatch or corrupt")
    try:
        nonce = base64.b64decode(envelope["nonce_b64"], validate=True)
        ciphertext = base64.b64decode(envelope["ciphertext_b64"], validate=True)
    except (binascii.Error, TypeError, ValueError) as exc:
        raise MfaCryptoError("MFA seed envelope encoding is corrupt") from exc
    if len(nonce) != 12 or len(ciphertext) < 17:
        raise MfaCryptoError("MFA seed envelope length is invalid")
    aad = _build_mfa_aad(account_id=account_id, purpose=purpose, version=version)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad).decode("utf-8")
    except (InvalidTag, UnicodeDecodeError) as exc:
        raise MfaCryptoError("MFA seed authentication failed") from exc
    try:
        _decode_base32_secret(plaintext)
    except ValueError as exc:
        raise MfaCryptoError("decrypted MFA seed is invalid") from exc
    return plaintext
