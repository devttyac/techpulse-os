"""TP38 AES-256-GCM managed provider-key envelope crypto, key separation, rotation, and server-only resolution."""

import base64
import binascii
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Mapping, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.auth.crypto import (
    _HEX_64_RE,
    _STD_B64_RE,
    _URLSAFE_B64_RE,
    constant_time_equals,
)
from src.state_store import StateStore, StoreIntegrityError


ENVELOPE_VERSION = 1
ALLOWED_PROVIDERS = frozenset({"gemini", "openrouter"})
PROVIDER_ENV_VARS = {
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}
PROVIDER_KEY_ENV_VAR = "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY"
PROVIDER_KEY_NEXT_ENV_VAR = "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT"
PROVIDER_KEY_VERSION_ENV_VAR = "TECHPULSE_PROVIDER_KEY_VERSION"
PROVIDER_KEY_VERSION_NEXT_ENV_VAR = "TECHPULSE_PROVIDER_KEY_VERSION_NEXT"
MFA_KEY_ENV_VAR = "TECHPULSE_MFA_ENCRYPTION_KEY"

_KEY_VERSION_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
_B64_ASCII_RE = re.compile(r"[A-Za-z0-9+/=_-]+\Z")
_ENVELOPE_KEYS = frozenset({
    "v",
    "alg",
    "provider",
    "record_id",
    "key_version",
    "nonce_b64",
    "ciphertext_b64",
})


class ProviderKeyError(RuntimeError):
    """Provider encryption key is missing, invalid, or violates key separation."""

    def __init__(self, message: str, *, reason: str = "missing_protection_key"):
        self.reason = reason
        super().__init__(message)


class ProviderKeyCryptoError(RuntimeError):
    """Provider key envelope is corrupt, tampered, or fails authentication."""

    def __init__(self, message: str, *, reason: str = "envelope_unreadable"):
        self.reason = reason
        super().__init__(message)


@dataclass(frozen=True)
class ResolvedProviderCredential:
    """Server-only effective provider credential; never serialized to browser or logs."""

    provider: str
    source: str
    status: str
    available: bool
    credential_revision: str
    key_version: Optional[str]
    reason: Optional[str]
    api_key: Optional[str]

    def __repr__(self) -> str:
        key_state = "[REDACTED]" if self.api_key is not None else "None"
        return (
            f"ResolvedProviderCredential(provider={self.provider!r}, source={self.source!r}, "
            f"status={self.status!r}, available={self.available!r}, "
            f"credential_revision={self.credential_revision!r}, key_version={self.key_version!r}, "
            f"reason={self.reason!r}, api_key={key_state})"
        )


def provider_record_id(provider: str, credential_revision: int) -> str:
    """Build canonical record_id bound into AAD and row verification."""
    if provider not in ALLOWED_PROVIDERS:
        raise ValueError("unsupported provider")
    if type(credential_revision) is not int or credential_revision < 1:
        raise ValueError("credential_revision must be a positive integer")
    return f"provider_credential:{provider}:rev-{credential_revision}"


def validate_key_version(key_version: str) -> str:
    """Validate a non-secret key-version identifier."""
    if type(key_version) is not str or not _KEY_VERSION_RE.fullmatch(key_version):
        raise ValueError("key_version must be a bounded identifier")
    return key_version


def validate_provider_api_key(api_key: str) -> str:
    """Validate transient newly submitted or decrypted provider API key text."""
    if type(api_key) is not str:
        raise ValueError("api_key must be a string")
    if "\x00" in api_key or "\r" in api_key or "\n" in api_key:
        raise ValueError("api_key contains forbidden control characters")
    cleaned = api_key.strip()
    if not cleaned or len(cleaned) > 1024 or any(ch.isspace() for ch in cleaned):
        raise ValueError("api_key must be a non-empty single-token secret")
    return cleaned


def decode_aes256_key(raw: object, *, env_name: str) -> bytes:
    """Strictly decode a 256-bit (32-byte) key from 64-hex or validated base64/urlsafe-base64."""
    if type(raw) is not str:
        raise ProviderKeyError(f"{env_name} must be a string", reason="invalid_protection_key")
    cleaned = raw.strip()
    if not cleaned:
        raise ProviderKeyError(f"{env_name} is missing", reason="missing_protection_key")
    if _HEX_64_RE.fullmatch(cleaned):
        return bytes.fromhex(cleaned)
    if len(cleaned) % 4 == 1 or any(ch.isspace() for ch in cleaned):
        raise ProviderKeyError(
            f"{env_name} must encode exactly 256 bits (32 bytes) as hex or base64",
            reason="invalid_protection_key",
        )
    padded = cleaned + ("=" * ((-len(cleaned)) % 4))
    candidates = []
    if _URLSAFE_B64_RE.fullmatch(padded):
        candidates.append(b"-_")
    if _STD_B64_RE.fullmatch(padded):
        candidates.append(None)
    for altchars in candidates:
        try:
            if altchars is None:
                candidate = base64.b64decode(padded.encode("ascii"), validate=True)
            else:
                candidate = base64.b64decode(padded.encode("ascii"), altchars=altchars, validate=True)
        except (binascii.Error, UnicodeEncodeError, ValueError):
            continue
        if len(candidate) == 32:
            return candidate
    raise ProviderKeyError(
        f"{env_name} must encode exactly 256 bits (32 bytes) as hex or base64",
        reason="invalid_protection_key",
    )


def _assert_distinct_from_mfa_key(
    candidate_key: bytes,
    raw_candidate: Optional[str],
    environ: Mapping[str, str],
    *,
    env_name: str,
) -> None:
    raw_mfa = environ.get(MFA_KEY_ENV_VAR, "")
    if type(raw_mfa) is str and raw_mfa.strip():
        if raw_candidate is not None and constant_time_equals(raw_candidate.strip(), raw_mfa.strip()):
            raise ProviderKeyError(
                f"{env_name} must be strictly distinct from {MFA_KEY_ENV_VAR}",
                reason="key_separation_violation",
            )
        try:
            mfa_key = decode_aes256_key(raw_mfa, env_name=MFA_KEY_ENV_VAR)
        except ProviderKeyError:
            mfa_key = None
        if mfa_key is not None and constant_time_equals(candidate_key, mfa_key):
            raise ProviderKeyError(
                f"{env_name} must be strictly distinct from {MFA_KEY_ENV_VAR}",
                reason="key_separation_violation",
            )


def load_provider_encryption_key(environ: Optional[Mapping[str, str]] = None) -> bytes:
    """Load TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY and enforce strict separation from MFA key."""
    env = os.environ if environ is None else environ
    raw_provider = env.get(PROVIDER_KEY_ENV_VAR, "")
    provider_key = decode_aes256_key(raw_provider, env_name=PROVIDER_KEY_ENV_VAR)
    _assert_distinct_from_mfa_key(provider_key, raw_provider, env, env_name=PROVIDER_KEY_ENV_VAR)
    return provider_key


def load_next_provider_encryption_key(
    environ: Optional[Mapping[str, str]] = None,
    *,
    current_key: Optional[bytes] = None,
) -> bytes:
    """Load staged rotation key TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT and enforce separation."""
    env = os.environ if environ is None else environ
    raw_next = env.get(PROVIDER_KEY_NEXT_ENV_VAR, "")
    next_key = decode_aes256_key(raw_next, env_name=PROVIDER_KEY_NEXT_ENV_VAR)
    _assert_distinct_from_mfa_key(next_key, raw_next, env, env_name=PROVIDER_KEY_NEXT_ENV_VAR)
    active_key = load_provider_encryption_key(env) if current_key is None else current_key
    raw_current = env.get(PROVIDER_KEY_ENV_VAR, "")
    if type(raw_current) is str and raw_current.strip() and constant_time_equals(raw_next.strip(), raw_current.strip()):
        raise ProviderKeyError(
            f"{PROVIDER_KEY_NEXT_ENV_VAR} must be distinct from {PROVIDER_KEY_ENV_VAR}",
            reason="rotation_key_unchanged",
        )
    if constant_time_equals(next_key, active_key):
        raise ProviderKeyError(
            f"{PROVIDER_KEY_NEXT_ENV_VAR} must be distinct from {PROVIDER_KEY_ENV_VAR}",
            reason="rotation_key_unchanged",
        )
    return next_key


def coerce_and_validate_key(
    key_input: bytes | str,
    *,
    env_name: str,
    environ: Optional[Mapping[str, str]] = None,
) -> bytes:
    """Validate an explicit 32-byte bytes or encoded str key against MFA separation."""
    env = os.environ if environ is None else environ
    if isinstance(key_input, bytes):
        if len(key_input) != 32:
            raise ProviderKeyError(f"{env_name} must be exactly 32 bytes", reason="invalid_protection_key")
        _assert_distinct_from_mfa_key(key_input, None, env, env_name=env_name)
        return key_input
    decoded = decode_aes256_key(key_input, env_name=env_name)
    _assert_distinct_from_mfa_key(decoded, key_input, env, env_name=env_name)
    return decoded


def build_provider_key_aad(
    *,
    provider: str,
    record_id: str,
    version: int,
    key_version: str,
) -> bytes:
    """Build canonical JSON AAD binding {provider, record_id, version, key_version}."""
    if type(provider) is not str or provider not in ALLOWED_PROVIDERS:
        raise ValueError("invalid provider for AAD")
    if type(record_id) is not str or not record_id.strip():
        raise ValueError("record_id is required for AAD")
    if type(version) is not int or version < 1:
        raise ValueError("version must be a positive integer")
    validate_key_version(key_version)
    return json.dumps(
        {
            "key_version": key_version,
            "provider": provider,
            "record_id": record_id,
            "version": version,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _decode_strict_b64_field(value: object, *, field_name: str) -> bytes:
    if type(value) is not str or not value or not _B64_ASCII_RE.fullmatch(value):
        raise ProviderKeyCryptoError(f"provider key envelope {field_name} encoding is invalid")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise ProviderKeyCryptoError(f"provider key envelope {field_name} encoding is corrupt") from exc


def encrypt_provider_key(
    api_key: str,
    *,
    key: bytes,
    provider: str,
    record_id: str,
    key_version: str,
    version: int = ENVELOPE_VERSION,
) -> dict:
    """Encrypt a provider API key with AES-256-GCM, a fresh 96-bit nonce, and canonical AAD."""
    if not isinstance(key, bytes) or len(key) != 32:
        raise ProviderKeyError("AES-256-GCM requires a 32-byte key", reason="invalid_protection_key")
    if type(version) is not int or version != ENVELOPE_VERSION:
        raise ValueError("unsupported envelope version")
    cleaned = validate_provider_api_key(api_key)
    nonce = os.urandom(12)
    aad = build_provider_key_aad(
        provider=provider,
        record_id=record_id,
        version=version,
        key_version=key_version,
    )
    ciphertext = AESGCM(key).encrypt(nonce, cleaned.encode("utf-8"), aad)
    return {
        "v": version,
        "alg": "AES-256-GCM",
        "provider": provider,
        "record_id": record_id,
        "key_version": key_version,
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
    }


def decrypt_provider_key(
    envelope: object,
    *,
    key: bytes,
    provider: str,
    record_id: str,
    key_version: str,
    version: int = ENVELOPE_VERSION,
) -> str:
    """Authenticate and decrypt an AES-256-GCM provider key envelope; fail closed on any tamper."""
    if not isinstance(key, bytes) or len(key) != 32:
        raise ProviderKeyError("AES-256-GCM requires a 32-byte key", reason="invalid_protection_key")
    if type(provider) is not str or provider not in ALLOWED_PROVIDERS:
        raise ProviderKeyCryptoError("invalid provider")
    if type(record_id) is not str or not record_id:
        raise ProviderKeyCryptoError("invalid record_id")
    if type(key_version) is not str or not _KEY_VERSION_RE.fullmatch(key_version):
        raise ProviderKeyCryptoError("invalid key_version")
    if type(version) is not int or version != ENVELOPE_VERSION:
        raise ProviderKeyCryptoError("invalid expected envelope version")
    if (
        not isinstance(envelope, dict)
        or set(envelope) != _ENVELOPE_KEYS
        or type(envelope.get("v")) is not int
        or envelope.get("v") != version
        or type(envelope.get("alg")) is not str
        or envelope.get("alg") != "AES-256-GCM"
        or type(envelope.get("provider")) is not str
        or envelope.get("provider") != provider
        or type(envelope.get("record_id")) is not str
        or envelope.get("record_id") != record_id
        or type(envelope.get("key_version")) is not str
        or envelope.get("key_version") != key_version
    ):
        raise ProviderKeyCryptoError("provider key envelope metadata mismatch or corrupt")

    nonce = _decode_strict_b64_field(envelope.get("nonce_b64"), field_name="nonce_b64")
    ciphertext = _decode_strict_b64_field(envelope.get("ciphertext_b64"), field_name="ciphertext_b64")
    if len(nonce) != 12 or len(ciphertext) < 17:
        raise ProviderKeyCryptoError("provider key envelope length is invalid")

    aad = build_provider_key_aad(
        provider=provider,
        record_id=record_id,
        version=version,
        key_version=key_version,
    )
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad).decode("utf-8")
    except (InvalidTag, UnicodeDecodeError) as exc:
        raise ProviderKeyCryptoError("provider key envelope authentication failed") from exc
    try:
        return validate_provider_api_key(plaintext)
    except ValueError as exc:
        raise ProviderKeyCryptoError("decrypted provider key is invalid") from exc


def parse_provider_envelope_json(raw: object) -> dict:
    """Parse stored envelope JSON into a validated envelope shape without decrypting."""
    if type(raw) is not str or not raw.strip():
        raise ProviderKeyCryptoError("provider key envelope JSON is empty")
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ProviderKeyCryptoError("provider key envelope JSON is invalid") from exc
    if not isinstance(obj, dict) or set(obj) != _ENVELOPE_KEYS:
        raise ProviderKeyCryptoError("provider key envelope JSON shape is invalid")
    return obj


def _candidate_decryption_keys(key_version: str, environ: Mapping[str, str]) -> list[bytes]:
    primary_key = load_provider_encryption_key(environ)
    env_ver = environ.get(PROVIDER_KEY_VERSION_ENV_VAR, "")
    env_ver_clean = env_ver.strip() if type(env_ver) is str else ""
    raw_next = environ.get(PROVIDER_KEY_NEXT_ENV_VAR, "")
    has_next = type(raw_next) is str and bool(raw_next.strip())
    next_ver = environ.get(PROVIDER_KEY_VERSION_NEXT_ENV_VAR, "")
    next_ver_clean = next_ver.strip() if type(next_ver) is str else ""

    if env_ver_clean:
        if key_version == env_ver_clean:
            return [primary_key]
        if has_next and (not next_ver_clean or key_version == next_ver_clean):
            return [load_next_provider_encryption_key(environ, current_key=primary_key)]
        raise ProviderKeyCryptoError(
            "stored provider key_version does not match configured protection key version",
            reason="key_version_mismatch",
        )

    candidates = [primary_key]
    if has_next:
        next_key = load_next_provider_encryption_key(environ, current_key=primary_key)
        if not next_ver_clean or key_version == next_ver_clean:
            candidates.append(next_key)
    return candidates


def decrypt_stored_provider_credential(
    row: Mapping[str, object],
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Decrypt and authenticate one stored managed provider_credentials row."""
    env = os.environ if environ is None else environ
    provider = row.get("provider")
    revision = row.get("credential_revision")
    key_version = row.get("key_version")
    envelope_raw = row.get("envelope_json")
    if (
        type(provider) is not str
        or provider not in ALLOWED_PROVIDERS
        or type(revision) is not int
        or revision < 1
        or type(key_version) is not str
        or not _KEY_VERSION_RE.fullmatch(key_version)
    ):
        raise ProviderKeyCryptoError("stored provider credential metadata is invalid")
    envelope = parse_provider_envelope_json(envelope_raw)
    record_id = provider_record_id(provider, revision)
    keys = _candidate_decryption_keys(key_version, env)
    last_exc: Optional[ProviderKeyCryptoError] = None
    for candidate in keys:
        try:
            return decrypt_provider_key(
                envelope,
                key=candidate,
                provider=provider,
                record_id=record_id,
                key_version=key_version,
            )
        except ProviderKeyCryptoError as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def next_key_version_label(
    existing_versions: list[str],
    *,
    requested: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Choose the next non-secret key_version label distinct from existing managed versions."""
    env = os.environ if environ is None else environ
    existing_set = set(existing_versions)
    if requested is not None:
        label = validate_key_version(requested)
        if label in existing_set:
            raise ValueError("new key_version must differ from existing key_version")
        return label
    env_next = env.get(PROVIDER_KEY_VERSION_NEXT_ENV_VAR, "")
    if type(env_next) is str and env_next.strip():
        label = validate_key_version(env_next.strip())
        if label in existing_set:
            raise ValueError("new key_version must differ from existing key_version")
        return label
    highest = 0
    for item in existing_versions:
        match = re.fullmatch(r"kv-([0-9]+)", item)
        if match:
            highest = max(highest, int(match.group(1)))
    candidate_num = highest + 1
    while f"kv-{candidate_num}" in existing_set:
        candidate_num += 1
    return f"kv-{candidate_num}"


def stage_key_rotation(
    managed_rows: list[Mapping[str, object]],
    *,
    old_key: bytes,
    new_key: bytes,
    new_key_version: str,
) -> list[dict]:
    """Decrypt all managed envelopes with old_key, re-encrypt with fresh nonces under new_key, and verify."""
    if not isinstance(old_key, bytes) or len(old_key) != 32:
        raise ProviderKeyError("old protection key must be 32 bytes", reason="invalid_protection_key")
    if not isinstance(new_key, bytes) or len(new_key) != 32:
        raise ProviderKeyError("new protection key must be 32 bytes", reason="invalid_protection_key")
    if constant_time_equals(old_key, new_key):
        raise ProviderKeyError("new protection key must be distinct from old key", reason="rotation_key_unchanged")
    validate_key_version(new_key_version)

    staged = []
    for row in sorted(managed_rows, key=lambda r: str(r.get("provider", ""))):
        provider = row.get("provider")
        old_rev = row.get("credential_revision")
        old_kv = row.get("key_version")
        if (
            type(provider) is not str
            or provider not in ALLOWED_PROVIDERS
            or type(old_rev) is not int
            or old_rev < 1
            or type(old_kv) is not str
            or not _KEY_VERSION_RE.fullmatch(old_kv)
        ):
            raise ProviderKeyCryptoError("managed provider row metadata invalid for rotation")
        if old_kv == new_key_version:
            raise ValueError("new key_version must differ from existing row key_version")

        old_envelope = parse_provider_envelope_json(row.get("envelope_json"))
        old_record_id = provider_record_id(provider, old_rev)
        plaintext = decrypt_provider_key(
            old_envelope,
            key=old_key,
            provider=provider,
            record_id=old_record_id,
            key_version=old_kv,
        )

        new_rev = old_rev + 1
        new_record_id = provider_record_id(provider, new_rev)
        new_envelope = encrypt_provider_key(
            plaintext,
            key=new_key,
            provider=provider,
            record_id=new_record_id,
            key_version=new_key_version,
        )
        if new_envelope["nonce_b64"] == old_envelope.get("nonce_b64"):
            raise ProviderKeyCryptoError("key rotation produced a repeated nonce")
        verified_plaintext = decrypt_provider_key(
            new_envelope,
            key=new_key,
            provider=provider,
            record_id=new_record_id,
            key_version=new_key_version,
        )
        if not constant_time_equals(verified_plaintext, plaintext):
            raise ProviderKeyCryptoError("rotated envelope decrypt verification mismatch")

        staged.append({
            "provider": provider,
            "expected_revision": old_rev,
            "new_revision": new_rev,
            "key_version": new_key_version,
            "envelope_json": json.dumps(new_envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
        })
    return staged


def resolve_effective_provider_credential(
    storage_root: str | os.PathLike,
    provider: str,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> ResolvedProviderCredential:
    """Resolve the server-only effective credential for one provider without silent env fallback."""
    if type(provider) is not str or provider not in ALLOWED_PROVIDERS:
        raise ValueError("unsupported provider")
    env = os.environ if environ is None else environ
    root = Path(storage_root)
    store_root = root / "state"
    row = None
    if store_root.exists():
        try:
            with StateStore.open(store_root) as store:
                rows = store.read_provider_credentials()
            row = rows.get(provider)
        except StoreIntegrityError:
            return ResolvedProviderCredential(
                provider=provider,
                source="unreadable",
                status="unreadable",
                available=False,
                credential_revision=f"{provider}:unreadable:store",
                key_version=None,
                reason="store_unreadable",
                api_key=None,
            )

    env_var = PROVIDER_ENV_VARS[provider]
    if row is None:
        raw_env = env.get(env_var, "")
        cleaned_env = raw_env.strip() if type(raw_env) is str else ""
        if cleaned_env:
            return ResolvedProviderCredential(
                provider=provider,
                source="environment",
                status="present_unverified",
                available=True,
                credential_revision=f"{provider}:environment:implicit",
                key_version=None,
                reason=None,
                api_key=cleaned_env,
            )
        return ResolvedProviderCredential(
            provider=provider,
            source="unconfigured",
            status="missing",
            available=False,
            credential_revision=f"{provider}:unconfigured:implicit",
            key_version=None,
            reason="not_configured",
            api_key=None,
        )

    source = row["source"]
    rev = row["credential_revision"]
    if source == "disabled":
        return ResolvedProviderCredential(
            provider=provider,
            source="disabled",
            status="disabled",
            available=False,
            credential_revision=f"{provider}:disabled:rev-{rev}",
            key_version=None,
            reason="provider_disabled",
            api_key=None,
        )
    if source == "environment":
        raw_env = env.get(env_var, "")
        cleaned_env = raw_env.strip() if type(raw_env) is str else ""
        if cleaned_env:
            return ResolvedProviderCredential(
                provider=provider,
                source="environment",
                status="present_unverified",
                available=True,
                credential_revision=f"{provider}:environment:rev-{rev}",
                key_version=None,
                reason=None,
                api_key=cleaned_env,
            )
        return ResolvedProviderCredential(
            provider=provider,
            source="environment",
            status="missing",
            available=False,
            credential_revision=f"{provider}:environment:rev-{rev}",
            key_version=None,
            reason="environment_key_missing",
            api_key=None,
        )
    if source == "managed":
        try:
            plaintext = decrypt_stored_provider_credential(row, environ=env)
        except (ProviderKeyError, ProviderKeyCryptoError) as exc:
            return ResolvedProviderCredential(
                provider=provider,
                source="unreadable",
                status="unreadable",
                available=False,
                credential_revision=f"{provider}:unreadable:rev-{rev}",
                key_version=row.get("key_version"),
                reason=exc.reason,
                api_key=None,
            )
        return ResolvedProviderCredential(
            provider=provider,
            source="managed",
            status="configured",
            available=True,
            credential_revision=f"{provider}:managed:rev-{rev}",
            key_version=row["key_version"],
            reason=None,
            api_key=plaintext,
        )

    return ResolvedProviderCredential(
        provider=provider,
        source="unreadable",
        status="unreadable",
        available=False,
        credential_revision=f"{provider}:unreadable:rev-{rev}",
        key_version=row.get("key_version"),
        reason="unknown_provider_source",
        api_key=None,
    )
