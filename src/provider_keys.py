"""TP38 AES-256-GCM managed provider-key envelope crypto, key separation, rotation, and server-only resolution."""

import base64
import binascii
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Mapping, Optional
from urllib.parse import urlsplit

from src.auth.crypto import (
    MFA_KEY_FILE_ENV_VAR,
    _HEX_64_RE,
    _STD_B64_RE,
    _URLSAFE_B64_RE,
    constant_time_equals,
    read_secret_file_strict,
)
from src.state_store import StateStore, StoreIntegrityError


def _get_aesgcm():
    """Lazily import cryptography AESGCM primitives so stdlib preflight/healthcheck run on bare Python."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM, InvalidTag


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

KEYGATE_ENABLED_ENV_VAR = "TECHPULSE_LLM_KEYGATE_ENABLED"
KEYGATE_MANAGED_ALIAS_ENV_VAR = "TECHPULSE_KEYGATE_MANAGED"
KEYGATE_PROVIDER_URL_ENV_VARS = {
    "gemini": "TECHPULSE_LLM_KEYGATE_GEMINI_URL",
    "openrouter": "TECHPULSE_LLM_KEYGATE_OPENROUTER_URL",
}
KEYGATE_PROVIDER_URL_ALIAS_ENV_VARS = {
    "gemini": "TECHPULSE_GEMINI_KEYGATE_URL",
    "openrouter": "TECHPULSE_OPENROUTER_KEYGATE_URL",
}
KEYGATE_GEMINI_BASE_URL_ENV_VAR = "TECHPULSE_GEMINI_KEYGATE_BASE_URL"
KEYGATE_CALLER_TOKEN_FILE_ENV_VAR = "TECHPULSE_LLM_KEYGATE_CALLER_TOKEN_FILE"
KEYGATE_CALLER_TOKEN_FILE_ALIAS_ENV_VAR = "TECHPULSE_KEYGATE_CALLER_TOKEN_FILE"
KEYGATE_ENV_NAMES = (
    KEYGATE_ENABLED_ENV_VAR,
    KEYGATE_PROVIDER_URL_ENV_VARS["gemini"],
    KEYGATE_PROVIDER_URL_ENV_VARS["openrouter"],
    KEYGATE_CALLER_TOKEN_FILE_ENV_VAR,
)
KEYGATE_ALIAS_ENV_NAMES = (
    KEYGATE_MANAGED_ALIAS_ENV_VAR,
    KEYGATE_PROVIDER_URL_ALIAS_ENV_VARS["gemini"],
    KEYGATE_PROVIDER_URL_ALIAS_ENV_VARS["openrouter"],
    KEYGATE_GEMINI_BASE_URL_ENV_VAR,
    KEYGATE_CALLER_TOKEN_FILE_ALIAS_ENV_VAR,
)
_GEMINI_MODEL_ROUTE_SLUGS = {
    "gemini-3.6-flash": "gemini-3.6-flash",
    "gemini-2.5-flash": "gemini-2.5-flash",
    "gemini-2.5-pro": "gemini-2.5-pro",
}
KEYGATE_MAX_CALLER_TOKEN_BYTES = 4096
KEYGATE_MIN_CALLER_TOKEN_LEN = 32
_KEYGATE_ALLOWED_HOSTS = frozenset({"127.0.0.1"})
_KEYGATE_PORT_RE = re.compile(r"[1-9][0-9]{3,4}\Z")
_KEYGATE_PATH_RE = re.compile(r"/v1/[A-Za-z0-9][A-Za-z0-9._:/-]*\Z")
_KEYGATE_TRUE_VALUES = frozenset({"1", "true"})
_KEYGATE_FALSE_VALUES = frozenset({"", "0", "false"})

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
    endpoint_override: Optional[str] = None
    caller_token: Optional[str] = None

    def __repr__(self) -> str:
        key_state = "[REDACTED]" if self.api_key is not None else "None"
        caller_state = "[REDACTED]" if self.caller_token is not None else "None"
        return (
            f"ResolvedProviderCredential(provider={self.provider!r}, source={self.source!r}, "
            f"status={self.status!r}, available={self.available!r}, "
            f"credential_revision={self.credential_revision!r}, key_version={self.key_version!r}, "
            f"reason={self.reason!r}, api_key={key_state}, "
            f"endpoint_override={self.endpoint_override!r}, caller_token={caller_state})"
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


def parse_keygate_enabled(environ: Mapping[str, str]) -> bool:
    """Strictly parse TECHPULSE_LLM_KEYGATE_ENABLED (or TECHPULSE_KEYGATE_MANAGED) without silent fallback."""
    if KEYGATE_ENABLED_ENV_VAR in environ and environ.get(KEYGATE_ENABLED_ENV_VAR, "") != "":
        raw = environ.get(KEYGATE_ENABLED_ENV_VAR, "")
    elif KEYGATE_MANAGED_ALIAS_ENV_VAR in environ and environ.get(KEYGATE_MANAGED_ALIAS_ENV_VAR, "") != "":
        raw = environ.get(KEYGATE_MANAGED_ALIAS_ENV_VAR, "")
    else:
        raw = environ.get(KEYGATE_ENABLED_ENV_VAR, "")
        if raw == "" and KEYGATE_MANAGED_ALIAS_ENV_VAR in environ:
            raw = environ.get(KEYGATE_MANAGED_ALIAS_ENV_VAR, "")
    if type(raw) is not str:
        raise ValueError("invalid_keygate_flag")
    normalized = raw.strip().lower()
    if normalized in _KEYGATE_FALSE_VALUES:
        return False
    if normalized in _KEYGATE_TRUE_VALUES:
        return True
    raise ValueError("invalid_keygate_flag")


def _has_explicit_keygate_disable(environ: Mapping[str, str]) -> bool:
    for var_name in (KEYGATE_ENABLED_ENV_VAR, KEYGATE_MANAGED_ALIAS_ENV_VAR):
        raw = environ.get(var_name)
        if type(raw) is str and raw.strip().lower() in ("0", "false"):
            return True
    return False


def get_configured_keygate_url(provider: str, environ: Mapping[str, str]) -> Optional[str]:
    """Return raw configured keygate URL for provider across canonical + shorthand env vars."""
    if provider not in ALLOWED_PROVIDERS:
        raise ValueError("unsupported_provider")
    primary = environ.get(KEYGATE_PROVIDER_URL_ENV_VARS[provider])
    if primary is not None and primary != "":
        return primary
    alias = environ.get(KEYGATE_PROVIDER_URL_ALIAS_ENV_VARS[provider])
    if alias is not None and alias != "":
        return alias
    if provider == "gemini":
        base = environ.get(KEYGATE_GEMINI_BASE_URL_ENV_VAR)
        if type(base) is str and base.strip():
            cleaned = base.strip().rstrip("/")
            if cleaned.endswith("/v1/techpulse"):
                return f"{cleaned}/gemini-stream?alt=sse"
            if cleaned.endswith("/v1"):
                return f"{cleaned}/techpulse/gemini-stream?alt=sse"
            return f"{cleaned}/v1/techpulse/gemini-stream?alt=sse"
    return primary if primary is not None else alias


def get_configured_keygate_token_path(environ: Mapping[str, str]) -> Optional[str]:
    """Return raw configured caller token path across canonical + shorthand env vars."""
    primary = environ.get(KEYGATE_CALLER_TOKEN_FILE_ENV_VAR)
    if primary is not None and primary != "":
        return primary
    alias = environ.get(KEYGATE_CALLER_TOKEN_FILE_ALIAS_ENV_VAR)
    if alias is not None and alias != "":
        return alias
    return primary if primary is not None else alias


def is_keygate_mode_enabled(
    environ: Optional[Mapping[str, str]] = None,
    *,
    provider: Optional[str] = None,
) -> bool:
    """Return True when llm-keygate mode is active globally or via shorthand URL env vars."""
    env = os.environ if environ is None else environ
    try:
        if parse_keygate_enabled(env):
            if provider is None:
                return True
            raw_url = get_configured_keygate_url(provider, env)
            return bool(type(raw_url) is str and raw_url.strip()) or not bool(
                str(env.get(PROVIDER_ENV_VARS[provider], "") or "").strip()
            )
    except ValueError:
        return True
    if _has_explicit_keygate_disable(env):
        return False
    providers = (provider,) if provider in ALLOWED_PROVIDERS else ("gemini", "openrouter")
    for prov in providers:
        raw_url = get_configured_keygate_url(prov, env)
        if type(raw_url) is str and raw_url != "":
            return True
    return False


def is_provider_keygate_managed(
    provider: Optional[str] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True when keygate manages credentials (globally or for the specified provider)."""
    env = os.environ if environ is None else environ
    try:
        flag_on = parse_keygate_enabled(env)
    except ValueError:
        return True
    if _has_explicit_keygate_disable(env):
        return False
    if provider is not None:
        if provider not in ALLOWED_PROVIDERS:
            raise ValueError("unsupported_provider")
        raw_url = get_configured_keygate_url(provider, env)
        if type(raw_url) is str and raw_url.strip():
            return True
        return flag_on and any(
            bool(type(get_configured_keygate_url(p, env)) is str and str(get_configured_keygate_url(p, env)).strip())
            for p in ALLOWED_PROVIDERS
        )
    if flag_on:
        return True
    return any(
        bool(type(get_configured_keygate_url(p, env)) is str and str(get_configured_keygate_url(p, env)).strip())
        for p in ALLOWED_PROVIDERS
    )


def validate_keygate_url(raw_url: object, *, provider: str) -> str:
    """Strictly validate a loopback-only llm-keygate route URL (fail-closed SSRF guard)."""
    if type(provider) is not str or provider not in ALLOWED_PROVIDERS:
        raise ValueError("unsupported_provider")
    if type(raw_url) is not str or not raw_url:
        raise ValueError("invalid_keygate_url")
    if raw_url != raw_url.strip() or "\\" in raw_url:
        raise ValueError("invalid_keygate_url")
    if any(ord(ch) < 32 or ord(ch) >= 127 or ch.isspace() for ch in raw_url):
        raise ValueError("invalid_keygate_url")
    if not raw_url.startswith("http://") or "#" in raw_url:
        raise ValueError("invalid_keygate_url")

    try:
        parsed = urlsplit(raw_url)
    except ValueError as exc:
        raise ValueError("invalid_keygate_url") from exc
    if (
        parsed.scheme != "http"
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.fragment != ""
    ):
        raise ValueError("invalid_keygate_url")

    if parsed.netloc.count(":") != 1:
        raise ValueError("invalid_keygate_url")
    host, port_str = parsed.netloc.split(":", 1)
    if host not in _KEYGATE_ALLOWED_HOSTS or not _KEYGATE_PORT_RE.fullmatch(port_str):
        raise ValueError("invalid_keygate_url")
    port = int(port_str)
    if not (1024 <= port <= 65535):
        raise ValueError("invalid_keygate_url")

    path = parsed.path
    if (
        ".." in path
        or "." in path.split("/")
        or "//" in path
        or "%" in path
        or not _KEYGATE_PATH_RE.fullmatch(path)
    ):
        raise ValueError("invalid_keygate_url")

    query = parsed.query
    if provider == "gemini":
        if query not in ("alt=sse", ""):
            raise ValueError("invalid_keygate_url")
    elif query != "":
        raise ValueError("invalid_keygate_url")

    canonical = f"http://{host}:{port}{path}" + (f"?{query}" if query else "")
    if raw_url != canonical:
        raise ValueError("invalid_keygate_url")
    return canonical


def resolve_keygate_generate_url(
    provider: str,
    *,
    model: Optional[str] = None,
    endpoint_override: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Derive and validate the non-SSE POST generation URL on llm-keygate for provider/model."""
    if provider not in ALLOWED_PROVIDERS:
        raise ValueError("unsupported_provider")
    env = os.environ if environ is None else environ
    seed_url = endpoint_override if endpoint_override else get_configured_keygate_url(provider, env)
    if not isinstance(seed_url, str) or not seed_url.strip():
        raise ValueError("keygate_url_missing")
    validated = validate_keygate_url(seed_url, provider=provider)
    parsed = urlsplit(validated)
    origin = f"http://{parsed.netloc}"
    path = parsed.path

    if provider == "gemini":
        slug = _GEMINI_MODEL_ROUTE_SLUGS.get(str(model or "").strip(), "gemini-3.6-flash")
        if path.startswith("/v1/techpulse/"):
            candidate = f"{origin}/v1/techpulse/{slug}"
        elif parsed.query == "alt=sse":
            if path.endswith("-stream"):
                candidate = f"{origin}{path[:-len('-stream')]}"
            elif ":streamGenerateContent" in path:
                candidate = f"{origin}{path.replace(':streamGenerateContent', ':generateContent')}"
            else:
                candidate = f"{origin}/v1/techpulse/{slug}"
        else:
            candidate = f"{origin}{path}"
        return validate_keygate_url(candidate, provider="gemini")

    # OpenRouter non-SSE route derivation
    if path == "/v1/techpulse/openrouter":
        candidate = f"{origin}/v1/techpulse/openrouter-generate"
    elif path.startswith("/v1/techpulse/"):
        candidate = f"{origin}/v1/techpulse/openrouter-generate"
    else:
        candidate = f"{origin}{path}"
    return validate_keygate_url(candidate, provider="openrouter")


def resolve_keygate_interactions_url(
    *,
    endpoint_override: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Derive and validate the Gemini Interactions API TTS route URL on llm-keygate."""
    env = os.environ if environ is None else environ
    seed_url = endpoint_override if endpoint_override else get_configured_keygate_url("gemini", env)
    if not isinstance(seed_url, str) or not seed_url.strip():
        raise ValueError("keygate_url_missing")
    validated = validate_keygate_url(seed_url, provider="gemini")
    parsed = urlsplit(validated)
    candidate = f"http://{parsed.netloc}/v1/techpulse/gemini-interactions"
    return validate_keygate_url(candidate, provider="gemini")


def validate_keygate_caller_token(token: object) -> str:
    """Validate an llm-keygate per-caller Bearer token (printable ASCII, >= 32 chars)."""
    if type(token) is not str:
        raise ValueError("invalid_keygate_caller_token")
    if len(token) < KEYGATE_MIN_CALLER_TOKEN_LEN or len(token) > KEYGATE_MAX_CALLER_TOKEN_BYTES:
        raise ValueError("invalid_keygate_caller_token")
    if any(ord(ch) < 33 or ord(ch) >= 127 for ch in token):
        raise ValueError("invalid_keygate_caller_token")
    return token


def _has_unsafe_symlink_parent(full_path: str) -> bool:
    """Return True if any ancestor directory is a symlink (allowing strict macOS OS aliases)."""
    immediate_parent = os.path.dirname(full_path)
    if not immediate_parent:
        return True
    try:
        imm_st = os.lstat(immediate_parent)
    except OSError:
        return True
    if stat.S_ISLNK(imm_st.st_mode) or not stat.S_ISDIR(imm_st.st_mode):
        return True

    cur = immediate_parent
    seen = set()
    while cur and cur not in seen:
        seen.add(cur)
        try:
            st = os.lstat(cur)
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode):
            if os.uname().sysname == "Darwin" and cur in ("/etc", "/var", "/tmp"):
                try:
                    expected = f"private/{cur.lstrip('/')}"
                    pst = os.lstat(f"/private{cur}")
                    if os.readlink(cur) == expected and stat.S_ISDIR(pst.st_mode) and pst.st_uid == 0:
                        parent = os.path.dirname(cur)
                        if parent == cur:
                            break
                        cur = parent
                        continue
                except OSError:
                    return True
            return True
        if not stat.S_ISDIR(st.st_mode):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return False


def read_keygate_caller_token(raw_path: object) -> str:
    """Safely read a regular non-symlink caller token file bounded to 4096 bytes."""
    if type(raw_path) is not str or not raw_path or raw_path != raw_path.strip():
        raise ValueError("invalid_keygate_caller_token_path")
    if (
        not raw_path.startswith("/")
        or raw_path.startswith("//")
        or any(ch in "\x00\r\n" for ch in raw_path)
        or ".." in raw_path.split("/")
    ):
        raise ValueError("invalid_keygate_caller_token_path")
    if _has_unsafe_symlink_parent(raw_path):
        raise ValueError("keygate_caller_token_unreadable")

    try:
        st = os.lstat(raw_path)
    except OSError as exc:
        raise ValueError("keygate_caller_token_unreadable") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError("keygate_caller_token_unreadable")
    if st.st_mode & 0o027:
        raise ValueError("keygate_caller_token_insecure_perms")
    if st.st_size > KEYGATE_MAX_CALLER_TOKEN_BYTES:
        raise ValueError("keygate_caller_token_too_large")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(raw_path, flags)
        fst = os.fstat(fd)
        if st.st_dev != fst.st_dev or st.st_ino != fst.st_ino:
            raise ValueError("keygate_caller_token_unreadable")
        if fst.st_mode & 0o027:
            raise ValueError("keygate_caller_token_insecure_perms")
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError("keygate_caller_token_unreadable")
        if fst.st_size > KEYGATE_MAX_CALLER_TOKEN_BYTES:
            raise ValueError("keygate_caller_token_too_large")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw_bytes = handle.read(KEYGATE_MAX_CALLER_TOKEN_BYTES + 1)
    except OSError as exc:
        raise ValueError("keygate_caller_token_unreadable") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if len(raw_bytes) > KEYGATE_MAX_CALLER_TOKEN_BYTES:
        raise ValueError("keygate_caller_token_too_large")
    try:
        decoded = raw_bytes.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid_keygate_caller_token") from exc
    if decoded.endswith("\r\n"):
        decoded = decoded[:-2]
    elif decoded.endswith("\n"):
        decoded = decoded[:-1]
    return validate_keygate_caller_token(decoded)


def _resolve_keygate_credential(
    provider: str,
    env: Mapping[str, str],
    *,
    rev_tag: str,
) -> Optional[ResolvedProviderCredential]:
    """Resolve optional llm-keygate credential for a provider, or None if not active."""
    try:
        enabled = parse_keygate_enabled(env)
    except ValueError as exc:
        return ResolvedProviderCredential(
            provider=provider,
            source="keygate",
            status="unreadable",
            available=False,
            credential_revision=f"{provider}:keygate:unreadable:{rev_tag}",
            key_version=None,
            reason=str(exc),
            api_key=None,
        )

    raw_url = get_configured_keygate_url(provider, env)
    implicit_url_active = (
        not enabled
        and not _has_explicit_keygate_disable(env)
        and raw_url is not None
        and raw_url != ""
    )
    if not enabled and not implicit_url_active:
        return None

    if raw_url is None or raw_url == "":
        raw_env_key = env.get(PROVIDER_ENV_VARS[provider], "")
        if type(raw_env_key) is str and raw_env_key.strip():
            return ResolvedProviderCredential(
                provider=provider,
                source="keygate",
                status="unreadable",
                available=False,
                credential_revision=f"{provider}:keygate:unreadable:{rev_tag}",
                key_version=None,
                reason="keygate_url_missing",
                api_key=None,
            )
        return None

    try:
        validated_url = validate_keygate_url(raw_url, provider=provider)
    except ValueError as exc:
        return ResolvedProviderCredential(
            provider=provider,
            source="keygate",
            status="unreadable",
            available=False,
            credential_revision=f"{provider}:keygate:unreadable:{rev_tag}",
            key_version=None,
            reason=str(exc),
            api_key=None,
        )

    raw_token_path = get_configured_keygate_token_path(env)
    if not isinstance(raw_token_path, str) or not raw_token_path.strip():
        return ResolvedProviderCredential(
            provider=provider,
            source="keygate",
            status="unreadable",
            available=False,
            credential_revision=f"{provider}:keygate:unreadable:{rev_tag}",
            key_version=None,
            reason="keygate_caller_token_required",
            api_key=None,
        )
    try:
        caller_token = read_keygate_caller_token(raw_token_path)
    except ValueError as exc:
        return ResolvedProviderCredential(
            provider=provider,
            source="keygate",
            status="unreadable",
            available=False,
            credential_revision=f"{provider}:keygate:unreadable:{rev_tag}",
            key_version=None,
            reason=str(exc),
            api_key=None,
        )

    raw_env_key = env.get(PROVIDER_ENV_VARS[provider], "")
    if type(raw_env_key) is str and raw_env_key.strip():
        return ResolvedProviderCredential(
            provider=provider,
            source="keygate",
            status="unreadable",
            available=False,
            credential_revision=f"{provider}:keygate:unreadable:{rev_tag}",
            key_version=None,
            reason="raw_key_forbidden_in_keygate_mode",
            api_key=None,
        )

    if caller_token is None or not caller_token.strip():
        return ResolvedProviderCredential(
            provider=provider,
            source="keygate",
            status="blocked",
            available=False,
            credential_revision=f"{provider}:keygate:missing-token:{rev_tag}",
            key_version=None,
            reason="keygate_caller_token_required",
            api_key=None,
        )
    token_marker = hashlib.sha256(caller_token.encode("ascii")).hexdigest()
    binding_digest = hashlib.sha256(f"{validated_url}|{token_marker}".encode("utf-8")).hexdigest()[:12]
    return ResolvedProviderCredential(
        provider=provider,
        source="keygate",
        status="configured",
        available=True,
        credential_revision=f"{provider}:keygate:{rev_tag}:{binding_digest}",
        key_version=None,
        reason=None,
        api_key=None,
        endpoint_override=validated_url,
        caller_token=caller_token,
    )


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
    raw_mfa_candidates: list[tuple[str, str]] = []
    raw_mfa_env = environ.get(MFA_KEY_ENV_VAR, "")
    if type(raw_mfa_env) is str and raw_mfa_env.strip():
        raw_mfa_candidates.append((MFA_KEY_ENV_VAR, raw_mfa_env.strip()))
    raw_mfa_file = environ.get(MFA_KEY_FILE_ENV_VAR, "")
    if type(raw_mfa_file) is str and raw_mfa_file.strip():
        try:
            raw_mfa_candidates.append(
                (MFA_KEY_FILE_ENV_VAR, read_secret_file_strict(raw_mfa_file, env_name=MFA_KEY_FILE_ENV_VAR))
            )
        except ValueError:
            pass
    for mfa_label, raw_mfa in raw_mfa_candidates:
        if raw_candidate is not None and constant_time_equals(raw_candidate.strip(), raw_mfa):
            raise ProviderKeyError(
                f"{env_name} must be strictly distinct from {mfa_label}",
                reason="key_separation_violation",
            )
        try:
            mfa_key = decode_aes256_key(raw_mfa, env_name=mfa_label)
        except ProviderKeyError:
            mfa_key = None
        if mfa_key is not None and constant_time_equals(candidate_key, mfa_key):
            raise ProviderKeyError(
                f"{env_name} must be strictly distinct from {mfa_label}",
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
    aesgcm_cls, _ = _get_aesgcm()
    nonce = os.urandom(12)
    aad = build_provider_key_aad(
        provider=provider,
        record_id=record_id,
        version=version,
        key_version=key_version,
    )
    ciphertext = aesgcm_cls(key).encrypt(nonce, cleaned.encode("utf-8"), aad)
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

    aesgcm_cls, invalid_tag_cls = _get_aesgcm()
    aad = build_provider_key_aad(
        provider=provider,
        record_id=record_id,
        version=version,
        key_version=key_version,
    )
    try:
        plaintext = aesgcm_cls(key).decrypt(nonce, ciphertext, aad).decode("utf-8")
    except (invalid_tag_cls, UnicodeDecodeError) as exc:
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
        keygate_cred = _resolve_keygate_credential(provider, env, rev_tag="implicit")
        if keygate_cred is not None:
            return keygate_cred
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
        keygate_cred = _resolve_keygate_credential(provider, env, rev_tag=f"rev-{rev}")
        if keygate_cred is not None:
            return keygate_cred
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
