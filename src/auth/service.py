"""TP24 sole-admin bootstrap, session, transport/proxy/CSRF, and optional MFA service."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
from typing import Any, Dict, Mapping, Optional, Tuple
from urllib.parse import quote, urlparse

from src.auth.contracts import (
    ABSOLUTE_TIMEOUT_SECONDS,
    AUTH_SCHEMA_VERSION,
    IDLE_TIMEOUT_SECONDS,
    MAX_FAILED_ATTEMPTS,
    MAX_MFA_ATTEMPTS,
    RATE_WINDOW_SECONDS,
    RECOVERY_CODE_COUNT,
    AdminAccountState,
    AccessStatusSnapshot,
    AuthOutcome,
    BootstrapState,
    MfaState,
    SessionRecord,
    TransportPolicy,
)
from src.auth.crypto import (
    MFA_KEY_FILE_ENV_VAR,
    MfaCryptoError,
    MfaKeyError,
    build_otpauth_uri,
    constant_time_equals,
    decrypt_mfa_seed,
    encrypt_mfa_seed,
    generate_opaque_token,
    generate_recovery_codes,
    generate_totp_secret,
    hash_password,
    is_homelab_auto_auth_enabled,
    load_mfa_encryption_key,
    recovery_code_verifier,
    resolve_bootstrap_token_from_env,
    sha256_hex,
    token_verifier,
    verify_password,
    verify_totp_code,
)
from src.operations import OperationEvent
from src.state_store import StateStore, StoreIntegrityError


_AUTH_APPLICATION_ID = 0x54504155
_USERNAME_RE = re.compile(r"[A-Za-z0-9_.-]{3,64}\Z")
_HEX_64_RE = re.compile(r"[0-9a-f]{64}\Z")

_EXPECTED_TABLES = {
    "bootstrap_marker": (
        "id", "state", "marker_nonce", "created_at_utc", "closed_at_utc", "consumed_token_sha256"
    ),
    "admin_account": (
        "id", "username", "password_hash", "account_revision", "created_at_utc", "updated_at_utc"
    ),
    "mfa_state": (
        "id", "enabled", "pending_seed_envelope_json", "active_seed_envelope_json",
        "last_accepted_step", "updated_at_utc"
    ),
    "recovery_codes": ("code_id", "code_sha256", "used_at_utc"),
    "sessions": (
        "session_id", "token_sha256", "csrf_salt", "username", "auth_revision",
        "mfa_verified", "issued_at_epoch", "last_seen_epoch", "expires_at_epoch",
        "idle_expires_at_epoch", "revoked", "revoked_at_epoch"
    ),
    "auth_rate_limits": ("bucket_key", "failed_at_epoch"),
    "auth_audit_events": (
        "event_id", "operation_id", "kind", "phase", "component",
        "observed_at", "fields_json", "context_json"
    ),
}

_AUTH_SCHEMA_SQL = """
CREATE TABLE bootstrap_marker (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state TEXT NOT NULL CHECK (state IN ('fresh_open', 'closed')),
    marker_nonce TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    closed_at_utc TEXT,
    consumed_token_sha256 TEXT
);

CREATE TABLE admin_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    account_revision INTEGER NOT NULL CHECK (account_revision >= 1),
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE mfa_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    pending_seed_envelope_json TEXT,
    active_seed_envelope_json TEXT,
    last_accepted_step INTEGER,
    updated_at_utc TEXT
);

CREATE TABLE recovery_codes (
    code_id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_sha256 TEXT NOT NULL UNIQUE,
    used_at_utc TEXT
);

CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    token_sha256 TEXT NOT NULL UNIQUE,
    csrf_salt TEXT NOT NULL,
    username TEXT NOT NULL,
    auth_revision INTEGER NOT NULL,
    mfa_verified INTEGER NOT NULL CHECK (mfa_verified IN (0, 1)),
    issued_at_epoch REAL NOT NULL,
    last_seen_epoch REAL NOT NULL,
    expires_at_epoch REAL NOT NULL,
    idle_expires_at_epoch REAL NOT NULL,
    revoked INTEGER NOT NULL CHECK (revoked IN (0, 1)),
    revoked_at_epoch REAL
);

CREATE INDEX idx_sessions_token ON sessions(token_sha256);

CREATE TABLE auth_rate_limits (
    bucket_key TEXT NOT NULL,
    failed_at_epoch REAL NOT NULL
);

CREATE INDEX idx_rate_bucket ON auth_rate_limits(bucket_key, failed_at_epoch);

CREATE TABLE auth_audit_events (
    event_id TEXT PRIMARY KEY,
    operation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    phase TEXT NOT NULL,
    component TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    fields_json TEXT NOT NULL,
    context_json TEXT NOT NULL
);
"""

_PRIVATE_HTTP_WARNING = (
    "LIMITED-TRUST PRIVATE HTTP MODE: credentials, MFA codes, sessions, and submitted "
    "provider keys are transmitted without transport encryption and may be observed or "
    "altered on this network."
)


class AuthIntegrityError(RuntimeError):
    """Auth database or marker state is missing, corrupt, or inconsistent."""


class AuthValidationError(ValueError):
    """Submitted username, password, or factor input is malformed."""


class AuthConflictError(RuntimeError):
    """Bootstrap or account transition conflicts with existing state."""


class TransportPolicyError(PermissionError):
    """Transport, proxy, origin, or CSRF boundary check failed."""

    def __init__(self, code: str, message: Optional[str] = None):
        self.code = code
        super().__init__(message or code)


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()


def _format_origin(scheme: str, hostname: str, port: Optional[int]) -> str:
    host_l = hostname.lower()
    if ":" in host_l and not host_l.startswith("["):
        host_fmt = f"[{host_l}]"
    else:
        host_fmt = host_l
    if port is None or (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        return f"{scheme}://{host_fmt}"
    return f"{scheme}://{host_fmt}:{port}"


def _format_host_header(hostname: str, port: Optional[int], scheme: str) -> str:
    host_l = hostname.lower()
    host_fmt = f"[{host_l}]" if ":" in host_l and not host_l.startswith("[") else host_l
    if port is None or (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        return host_fmt
    return f"{host_fmt}:{port}"


def is_private_or_loopback_host(hostname: str) -> bool:
    """Return True only for localhost/.localhost or private/loopback/link-local IP literals."""
    if not isinstance(hostname, str) or not hostname.strip():
        return False
    cleaned = hostname.strip().rstrip(".").lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned == "localhost" or cleaned.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if ip.is_unspecified or ip.is_multicast:
        return False
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def _parse_trusted_proxies(raw: str) -> Tuple[ipaddress._BaseNetwork, ...]:
    if not isinstance(raw, str) or not raw.strip():
        return ()
    networks = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError as exc:
            raise TransportPolicyError("invalid_trusted_proxies", "Invalid TRUSTED_PROXIES entry") from exc
    return tuple(networks)


def resolve_transport_policy(environ: Optional[Mapping[str, str]] = None) -> TransportPolicy:
    """Resolve explicit HTTPS public or opted-in private/loopback HTTP policy from configuration."""
    env = os.environ if environ is None else environ
    raw_host_url = env.get("HOST_URL", "").strip()
    opt_in = env.get("TECHPULSE_PRIVATE_HTTP_OPT_IN", "").strip().lower() in ("1", "true", "yes")
    raw_proxies = env.get("TRUSTED_PROXIES", "").strip()

    try:
        proxy_nets = _parse_trusted_proxies(raw_proxies)
        proxy_strs = tuple(str(net) for net in proxy_nets)
    except TransportPolicyError:
        return TransportPolicy(
            mode="blocked",
            allowed=False,
            configured_base_url=raw_host_url or None,
            configured_origin=None,
            effective_scheme="https",
            effective_host=None,
            cookie_secure=True,
            cookie_httponly=True,
            cookie_samesite="lax",
            private_http_opt_in=opt_in,
            trusted_proxies=(),
            transport_warning=None,
            block_reason="invalid_trusted_proxies",
        )

    if not raw_host_url:
        return TransportPolicy(
            mode="blocked",
            allowed=False,
            configured_base_url=None,
            configured_origin=None,
            effective_scheme="https",
            effective_host=None,
            cookie_secure=True,
            cookie_httponly=True,
            cookie_samesite="lax",
            private_http_opt_in=opt_in,
            trusted_proxies=proxy_strs,
            transport_warning=None,
            block_reason="host_url_unconfigured",
        )

    try:
        parsed = urlparse(raw_host_url)
        scheme = (parsed.scheme or "").lower()
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        scheme = ""
        hostname = None
        port = None

    if (
        scheme not in ("http", "https")
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.params
        or parsed.query
        or parsed.fragment
        or (port is not None and not (1 <= port <= 65535))
    ):
        return TransportPolicy(
            mode="blocked",
            allowed=False,
            configured_base_url=None,
            configured_origin=None,
            effective_scheme="https",
            effective_host=None,
            cookie_secure=True,
            cookie_httponly=True,
            cookie_samesite="lax",
            private_http_opt_in=opt_in,
            trusted_proxies=proxy_strs,
            transport_warning=None,
            block_reason="host_url_invalid",
        )

    origin = _format_origin(scheme, hostname, port)
    eff_host = _format_host_header(hostname, port, scheme)

    if scheme == "https":
        return TransportPolicy(
            mode="https_public",
            allowed=True,
            configured_base_url=origin,
            configured_origin=origin,
            effective_scheme="https",
            effective_host=eff_host,
            cookie_secure=True,
            cookie_httponly=True,
            cookie_samesite="lax",
            private_http_opt_in=opt_in,
            trusted_proxies=proxy_strs,
            transport_warning=None,
            block_reason=None,
        )

    if not is_private_or_loopback_host(hostname):
        return TransportPolicy(
            mode="blocked",
            allowed=False,
            configured_base_url=origin,
            configured_origin=origin,
            effective_scheme="https",
            effective_host=eff_host,
            cookie_secure=True,
            cookie_httponly=True,
            cookie_samesite="lax",
            private_http_opt_in=opt_in,
            trusted_proxies=proxy_strs,
            transport_warning=None,
            block_reason="https_required_for_public_host",
        )

    if not opt_in:
        return TransportPolicy(
            mode="blocked",
            allowed=False,
            configured_base_url=origin,
            configured_origin=origin,
            effective_scheme="https",
            effective_host=eff_host,
            cookie_secure=True,
            cookie_httponly=True,
            cookie_samesite="lax",
            private_http_opt_in=False,
            trusted_proxies=proxy_strs,
            transport_warning=None,
            block_reason="private_http_opt_in_required",
        )

    return TransportPolicy(
        mode="private_http_limited_trust",
        allowed=True,
        configured_base_url=origin,
        configured_origin=origin,
        effective_scheme="http",
        effective_host=eff_host,
        cookie_secure=False,
        cookie_httponly=True,
        cookie_samesite="lax",
        private_http_opt_in=True,
        trusted_proxies=proxy_strs,
        transport_warning=_PRIVATE_HTTP_WARNING,
        block_reason=None,
    )


def _ip_in_networks(ip_str: Optional[str], networks: Tuple[ipaddress._BaseNetwork, ...]) -> bool:
    if not ip_str or not networks:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _normalize_forwarded_host(raw_host: str, scheme: str) -> Optional[str]:
    cleaned = raw_host.strip().lower()
    if not cleaned or "," in cleaned or any(ch.isspace() for ch in cleaned):
        return None
    try:
        parsed = urlparse(f"{scheme}://{cleaned}")
        if not parsed.hostname or parsed.path or parsed.username or parsed.password:
            return None
        return _format_host_header(parsed.hostname, parsed.port, scheme)
    except ValueError:
        return None


def _extract_single_header(headers: Mapping[str, str], name: str) -> Optional[str]:
    target = name.lower()
    if hasattr(headers, "getlist"):
        values = headers.getlist(name)
        if len(values) > 1:
            raise TransportPolicyError("duplicate_header", f"Duplicate {name} header rejected")
        return values[0] if values else None
    matches = [v for k, v in headers.items() if k.lower() == target]
    if len(matches) > 1:
        raise TransportPolicyError("duplicate_header", f"Duplicate {name} header rejected")
    return matches[0] if matches else None


def _parse_rfc7239_forwarded(raw: str) -> list[dict[str, str]]:
    """Parse RFC 7239 Forwarded elements supporting quoted parameters across comma-separated hops."""
    if not isinstance(raw, str) or not raw.strip():
        raise TransportPolicyError("invalid_forwarded_header", "Empty Forwarded header")
    elements = []
    current = []
    in_quotes = False
    escape = False
    for ch in raw:
        if escape:
            current.append(ch)
            escape = False
        elif ch == "\\" and in_quotes:
            current.append(ch)
            escape = True
        elif ch == '"':
            current.append(ch)
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            elements.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if in_quotes or escape:
        raise TransportPolicyError("invalid_forwarded_header", "Unterminated quoted string in Forwarded header")
    elements.append("".join(current).strip())
    if any(not elem for elem in elements):
        raise TransportPolicyError("invalid_forwarded_header", "Empty element in Forwarded header")

    parsed_elements = []
    for elem in elements:
        params = []
        cur_p = []
        in_q = False
        esc = False
        for ch in elem:
            if esc:
                cur_p.append(ch)
                esc = False
            elif ch == "\\" and in_q:
                cur_p.append(ch)
                esc = True
            elif ch == '"':
                cur_p.append(ch)
                in_q = not in_q
            elif ch == ";" and not in_q:
                params.append("".join(cur_p).strip())
                cur_p = []
            else:
                cur_p.append(ch)
        params.append("".join(cur_p).strip())
        kv: dict[str, str] = {}
        for param in params:
            if not param or "=" not in param:
                raise TransportPolicyError("invalid_forwarded_header", "Malformed parameter in Forwarded header")
            k, v = param.split("=", 1)
            k_norm = k.strip().lower()
            v_raw = v.strip()
            if not k_norm or not v_raw:
                raise TransportPolicyError("invalid_forwarded_header", "Empty key or value in Forwarded header")
            if len(v_raw) >= 2 and v_raw.startswith('"') and v_raw.endswith('"'):
                v_clean = re.sub(r'\\(.)', r'\1', v_raw[1:-1])
            elif '"' in v_raw:
                raise TransportPolicyError("invalid_forwarded_header", "Malformed quotes in Forwarded header")
            else:
                v_clean = v_raw
            if k_norm in kv:
                raise TransportPolicyError("invalid_forwarded_header", "Duplicate key in Forwarded element")
            kv[k_norm] = v_clean
        parsed_elements.append(kv)
    return parsed_elements


def _parse_forwarded_for_ip(raw_for: str) -> str:
    candidate = raw_for.strip()
    if candidate.startswith("["):
        end_bracket = candidate.find("]")
        if end_bracket == -1:
            raise TransportPolicyError("invalid_forwarded_for", "Malformed IPv6 in Forwarded for")
        ip_part = candidate[1:end_bracket]
        rest = candidate[end_bracket + 1:]
        if rest and not re.fullmatch(r":[0-9]{1,5}", rest):
            raise TransportPolicyError("invalid_forwarded_for", "Malformed port in Forwarded for")
    elif candidate.count(":") == 1 and "." in candidate:
        ip_part = candidate.split(":", 1)[0]
    else:
        ip_part = candidate
    try:
        return str(ipaddress.ip_address(ip_part))
    except ValueError as exc:
        raise TransportPolicyError("invalid_forwarded_for", "Invalid IP address in Forwarded for") from exc


def validate_proxy_and_client_ip(
    policy: TransportPolicy,
    *,
    peer_ip: Optional[str],
    headers: Mapping[str, str],
) -> str:
    """Reject spoofed/duplicate forwarding headers from untrusted peers; extract client IP from allowlisted proxies."""
    fwd_proto = _extract_single_header(headers, "x-forwarded-proto")
    fwd_host = _extract_single_header(headers, "x-forwarded-host")
    fwd_for = _extract_single_header(headers, "x-forwarded-for")
    fwd_std = _extract_single_header(headers, "forwarded")
    has_fwd = any(val is not None for val in (fwd_proto, fwd_host, fwd_for, fwd_std))

    proxy_nets = tuple(ipaddress.ip_network(net, strict=False) for net in policy.trusted_proxies)
    peer_is_trusted = _ip_in_networks(peer_ip, proxy_nets)

    if has_fwd and not peer_is_trusted:
        raise TransportPolicyError("untrusted_proxy_headers", "Forwarding headers from untrusted peer rejected")

    if not peer_is_trusted:
        return (peer_ip or "unknown").strip() or "unknown"

    if fwd_proto is not None:
        proto_val = fwd_proto.strip().lower()
        if proto_val not in ("http", "https") or proto_val != policy.effective_scheme:
            raise TransportPolicyError("forwarded_proto_mismatch", "Forwarded protocol does not match configured mode")

    if fwd_host is not None:
        if not policy.effective_host:
            raise TransportPolicyError("forwarded_host_mismatch", "Configured host unavailable")
        norm_host = _normalize_forwarded_host(fwd_host, policy.effective_scheme)
        if norm_host is None or not constant_time_equals(norm_host, policy.effective_host):
            raise TransportPolicyError("forwarded_host_mismatch", "Forwarded host does not match configured HOST_URL")

    std_for_ips: list[str] = []
    if fwd_std is not None:
        elements = _parse_rfc7239_forwarded(fwd_std)
        for elem in elements:
            if "proto" in elem and elem["proto"].strip().lower() != policy.effective_scheme:
                raise TransportPolicyError("forwarded_proto_mismatch", "Forwarded protocol mismatch")
            if "host" in elem:
                norm_host = _normalize_forwarded_host(elem["host"], policy.effective_scheme)
                if not policy.effective_host or norm_host is None or not constant_time_equals(norm_host, policy.effective_host):
                    raise TransportPolicyError("forwarded_host_mismatch", "Forwarded host mismatch")
            if "for" in elem:
                std_for_ips.append(_parse_forwarded_for_ip(elem["for"]))

    if fwd_for is not None:
        parts = [p.strip() for p in fwd_for.split(",") if p.strip()]
        if not parts:
            raise TransportPolicyError("invalid_forwarded_for", "Empty X-Forwarded-For")
        parsed_ips = []
        for part in parts:
            try:
                parsed_ips.append(str(ipaddress.ip_address(part)))
            except ValueError as exc:
                raise TransportPolicyError("invalid_forwarded_for", "Invalid X-Forwarded-For address") from exc
        for candidate in reversed(parsed_ips):
            if not _ip_in_networks(candidate, proxy_nets):
                return candidate
        return parsed_ips[0]

    if std_for_ips:
        for candidate in reversed(std_for_ips):
            if not _ip_in_networks(candidate, proxy_nets):
                return candidate
        return std_for_ips[0]

    return (peer_ip or "unknown").strip() or "unknown"


def validate_origin(policy: TransportPolicy, headers: Mapping[str, str]) -> None:
    """Require a single Origin header matching the configured app origin on mutating /auth/* requests."""
    if not policy.allowed or not policy.configured_origin:
        raise TransportPolicyError(policy.block_reason or "transport_blocked")
    raw_origin = _extract_single_header(headers, "origin")
    if raw_origin is None or not raw_origin.strip() or raw_origin.strip().lower() == "null":
        raise TransportPolicyError("origin_required", "Origin header is required")
    try:
        parsed = urlparse(raw_origin.strip())
        scheme = (parsed.scheme or "").lower()
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise TransportPolicyError("origin_mismatch", "Invalid Origin header") from exc
    if (
        scheme not in ("http", "https")
        or not hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise TransportPolicyError("origin_mismatch", "Invalid Origin header")
    norm_origin = _format_origin(scheme, hostname, port)
    if not constant_time_equals(norm_origin, policy.configured_origin):
        raise TransportPolicyError("origin_mismatch", "Origin does not match configured HOST_URL")


def is_security_acceptance_active(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get("TECHPULSE_AUTH_SECURITY_ACCEPTED", "").strip().lower() in ("1", "true")


def is_homelab_first_user_claim_mode(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Return True when homelab opt-in mode has no bootstrap token configured (tokenless first-user claim)."""
    env = os.environ if environ is None else environ
    if not is_homelab_auto_auth_enabled(env):
        return False
    tok, err = resolve_bootstrap_token_from_env(env)
    return tok is None and err is None


def _compute_csrf_token(csrf_salt_hex: str, session_token: str) -> str:
    return hmac.new(
        bytes.fromhex(csrf_salt_hex),
        session_token.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


class AdminAuthService:
    """Sole-admin account, bootstrap marker, session, rate limit, and optional MFA store."""

    def __init__(self, storage_root: str | os.PathLike):
        self.root = Path(storage_root)
        self.store_root = self.root / "state"
        self.db_path = self.store_root / "auth.sqlite3"

    @staticmethod
    def _before_bootstrap_commit() -> None:
        """No-op test seam immediately before bootstrap commit."""

    def _assert_safe_paths(self, *, require_db: bool) -> None:
        if self.root.is_symlink() or (self.root.exists() and not self.root.is_dir()):
            raise AuthIntegrityError("storage root is unsafe")
        if self.store_root.is_symlink() or (self.store_root.exists() and not self.store_root.is_dir()):
            raise AuthIntegrityError("state directory is unsafe")
        if self.db_path.is_symlink():
            raise AuthIntegrityError("auth database must not be a symlink")
        if require_db:
            if not self.db_path.exists() or not self.db_path.is_file():
                raise AuthIntegrityError("auth database is missing")
            info = self.db_path.stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise AuthIntegrityError("auth database is not a regular file")

    @staticmethod
    def _connect(path: Path) -> sqlite3.Connection:
        db = sqlite3.connect(f"file:{quote(str(path), safe='/')}?mode=rw", uri=True, timeout=5)
        db.execute("PRAGMA foreign_keys = ON")
        mode = db.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
        if str(mode).lower() != "delete":
            db.close()
            raise AuthIntegrityError("rollback journal unavailable")
        db.execute("PRAGMA synchronous = FULL")
        return db

    def _verify_db(self, db: sqlite3.Connection) -> None:
        try:
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise AuthIntegrityError("auth database failed integrity check")
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if app_id != _AUTH_APPLICATION_ID or version != AUTH_SCHEMA_VERSION:
                raise AuthIntegrityError("auth database version or application id mismatch")
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if not set(_EXPECTED_TABLES) <= tables:
                raise AuthIntegrityError("auth database schema incomplete")
            for table, expected_cols in _EXPECTED_TABLES.items():
                cols = tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})"))
                if cols != expected_cols:
                    raise AuthIntegrityError(f"auth database columns invalid for {table}")

            marker_rows = db.execute(
                "SELECT id, state, marker_nonce, closed_at_utc, consumed_token_sha256 FROM bootstrap_marker"
            ).fetchall()
            if len(marker_rows) != 1 or marker_rows[0][0] != 1:
                raise AuthIntegrityError("bootstrap marker is missing or invalid")
            _, marker_state, marker_nonce, closed_at, consumed_sha = marker_rows[0]
            if not isinstance(marker_nonce, str) or len(marker_nonce) < 16:
                raise AuthIntegrityError("bootstrap marker nonce invalid")

            acct_rows = db.execute(
                "SELECT id, username, password_hash, account_revision FROM admin_account"
            ).fetchall()
            mfa_rows = db.execute(
                "SELECT id, enabled, pending_seed_envelope_json, active_seed_envelope_json FROM mfa_state"
            ).fetchall()

            if marker_state == "fresh_open":
                if acct_rows or mfa_rows or closed_at is not None or consumed_sha is not None:
                    raise AuthIntegrityError("fresh bootstrap marker contradicts existing account state")
            elif marker_state == "closed":
                if len(acct_rows) != 1 or len(mfa_rows) != 1:
                    raise AuthIntegrityError("closed installation lacks valid admin account state")
                if not isinstance(consumed_sha, str) or not _HEX_64_RE.fullmatch(consumed_sha):
                    raise AuthIntegrityError("closed bootstrap marker lacks consumed token digest")
                if not isinstance(acct_rows[0][2], str) or not acct_rows[0][2].startswith("$argon2id$"):
                    raise AuthIntegrityError("admin password hash format invalid")
                _, mfa_enabled, pending_json, active_json = mfa_rows[0]
                if mfa_enabled == 1:
                    if not isinstance(active_json, str) or not active_json:
                        raise AuthIntegrityError("enabled MFA lacks encrypted seed")
                    _parse_envelope_json(active_json)
                if pending_json is not None:
                    _parse_envelope_json(pending_json)
            else:
                raise AuthIntegrityError("unknown bootstrap marker state")

            for row in db.execute(
                "SELECT event_id, operation_id, kind, phase, component, observed_at, fields_json, context_json "
                "FROM auth_audit_events ORDER BY rowid DESC LIMIT 50"
            ):
                fields = json.loads(row[6])
                context = json.loads(row[7])
                event = OperationEvent(
                    schema_version=2,
                    event_id=row[0],
                    operation_id=row[1],
                    kind=row[2],
                    duty="required",
                    phase=row[3],
                    component=row[4],
                    observed_at=row[5],
                    fields=fields,
                    context=context,
                )
                event.validate()
        except (sqlite3.Error, json.JSONDecodeError, TypeError, ValueError) as exc:
            if isinstance(exc, AuthIntegrityError):
                raise
            raise AuthIntegrityError("auth database verification failed") from exc

    @contextmanager
    def _open_db(self):
        self._assert_safe_paths(require_db=True)
        try:
            db = self._connect(self.db_path)
        except sqlite3.Error as exc:
            raise AuthIntegrityError("auth database unreadable") from exc
        try:
            self._verify_db(db)
            yield db
        finally:
            db.close()

    @staticmethod
    def _insert_audit_event(db: sqlite3.Connection, event: OperationEvent) -> None:
        if event.kind != "auth" or event.duty != "required":
            raise ValueError("auth audit event required")
        event.validate()
        db.execute(
            "INSERT INTO auth_audit_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event.event_id,
                event.operation_id,
                event.kind,
                event.phase,
                event.component,
                event.observed_at,
                json.dumps(event.fields, sort_keys=True, separators=(",", ":"), allow_nan=False),
                json.dumps(event.context, sort_keys=True, separators=(",", ":"), allow_nan=False),
            ),
        )

    def initialize_fresh_marker(
        self,
        *,
        now_epoch: Optional[float] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> BootstrapState:
        """Explicitly provision a durable fresh-install marker on a clean auth store."""
        self._assert_safe_paths(require_db=False)
        if self.db_path.exists():
            raise AuthIntegrityError("auth state already exists")
        self.root.mkdir(parents=True, exist_ok=True)
        if not self.store_root.exists():
            try:
                StateStore.create(self.store_root).close()
            except StoreIntegrityError as exc:
                raise AuthIntegrityError("failed to initialize shared state directory") from exc
        fd = os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
        now = time.time() if now_epoch is None else float(now_epoch)
        now_utc = _utc_iso(now)
        try:
            db = self._connect(self.db_path)
        except sqlite3.Error as exc:
            raise AuthIntegrityError("failed to open initialized auth database") from exc
        try:
            db.executescript(_AUTH_SCHEMA_SQL)
            db.execute(f"PRAGMA application_id = {_AUTH_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version = {AUTH_SCHEMA_VERSION}")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO bootstrap_marker VALUES (1, 'fresh_open', ?, ?, NULL, NULL)",
                (secrets.token_hex(16), now_utc),
            )
            event = OperationEvent.build(
                "auth",
                "auth-fresh-marker-1",
                "result",
                {"control_key": "fresh_marker", "control_revision": 1, "outcome": "committed"},
                component="auth",
            )
            self._insert_audit_event(db, event)
            db.commit()
            self._verify_db(db)
        except Exception as exc:
            db.rollback()
            raise AuthIntegrityError("failed to initialize fresh auth marker") from exc
        finally:
            db.close()
        return self.bootstrap_state(environ=environ)

    def ensure_homelab_bootstrap_ready(
        self,
        *,
        now_epoch: Optional[float] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> BootstrapState:
        """Idempotently auto-initialize fresh_open marker and 0600 mfa_encryption.key in homelab opt-in mode."""
        env = os.environ if environ is None else environ
        if not is_homelab_auto_auth_enabled(env):
            return self.bootstrap_state(environ=env)
        self._assert_safe_paths(require_db=False)
        if not self.db_path.exists() and not self.db_path.is_symlink():
            self.initialize_fresh_marker(now_epoch=now_epoch, environ=env)
        has_explicit_mfa = bool(
            str(env.get("TECHPULSE_MFA_ENCRYPTION_KEY", "") or "").strip()
            or str(env.get(MFA_KEY_FILE_ENV_VAR, "") or "").strip()
        )
        if not has_explicit_mfa:
            mfa_already_enabled = False
            if self.db_path.exists() and not self.db_path.is_symlink():
                try:
                    with self._open_db() as db:
                        row = db.execute("SELECT enabled FROM mfa_state WHERE id = 1").fetchone()
                        mfa_already_enabled = bool(row and row[0])
                except AuthIntegrityError:
                    mfa_already_enabled = True
            if not mfa_already_enabled:
                load_mfa_encryption_key(env, storage_root=self.root, allow_auto_create=True)
        return self.bootstrap_state(environ=env)

    def bootstrap_state(self, *, environ: Optional[Mapping[str, str]] = None) -> BootstrapState:
        env = os.environ if environ is None else environ
        resolved_token, token_err = resolve_bootstrap_token_from_env(env)
        token_ok = bool(resolved_token) and token_err is None
        tokenless_ok = is_homelab_first_user_claim_mode(env)
        token_required = not tokenless_ok
        if not self.db_path.exists() and not self.db_path.is_symlink():
            return BootstrapState(
                marker_present=False,
                marker_state="missing",
                account_present=False,
                setup_open=False,
                bootstrap_token_configured=token_ok,
                bootstrap_token_required=token_required,
            )
        try:
            with self._open_db() as db:
                state = db.execute("SELECT state FROM bootstrap_marker WHERE id = 1").fetchone()[0]
                acct = db.execute("SELECT 1 FROM admin_account WHERE id = 1").fetchone() is not None
                setup_open = state == "fresh_open" and not acct and (token_ok or tokenless_ok)
                return BootstrapState(
                    marker_present=True,
                    marker_state=state,
                    account_present=acct,
                    setup_open=setup_open,
                    bootstrap_token_configured=token_ok,
                    bootstrap_token_required=token_required,
                )
        except AuthIntegrityError:
            return BootstrapState(
                marker_present=True,
                marker_state="corrupt",
                account_present=False,
                setup_open=False,
                bootstrap_token_configured=token_ok,
                bootstrap_token_required=token_required,
            )

    def _issue_session_locked(
        self,
        db: sqlite3.Connection,
        *,
        username: str,
        auth_revision: int,
        mfa_verified: bool,
        now_epoch: float,
        revoke_all_prior: bool = False,
        prior_token: Optional[str] = None,
    ) -> Tuple[str, str]:
        if revoke_all_prior:
            db.execute(
                "UPDATE sessions SET revoked = 1, revoked_at_epoch = ? WHERE revoked = 0",
                (now_epoch,),
            )
        elif prior_token:
            db.execute(
                "UPDATE sessions SET revoked = 1, revoked_at_epoch = ? WHERE token_sha256 = ? AND revoked = 0",
                (now_epoch, token_verifier(prior_token)),
            )
        session_id = generate_opaque_token(16)
        session_token = generate_opaque_token(32)
        csrf_salt = os.urandom(32).hex()
        csrf_token = _compute_csrf_token(csrf_salt, session_token)
        db.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)",
            (
                session_id,
                token_verifier(session_token),
                csrf_salt,
                username,
                auth_revision,
                1 if mfa_verified else 0,
                now_epoch,
                now_epoch,
                now_epoch + ABSOLUTE_TIMEOUT_SECONDS,
                now_epoch + IDLE_TIMEOUT_SECONDS,
            ),
        )
        return session_token, csrf_token

    def complete_bootstrap(
        self,
        username: str,
        password: str,
        bootstrap_token: Optional[str] = "",
        *,
        client_ip: str = "unknown",
        now_epoch: Optional[float] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> AuthOutcome:
        """Atomically verify durable marker + one-use token (or homelab first-user claim), create sole admin, and close setup."""
        env = os.environ if environ is None else environ
        now = time.time() if now_epoch is None else float(now_epoch)
        now_utc = _utc_iso(now)
        norm_ip = (client_ip or "unknown").strip()[:64] or "unknown"
        boot_buckets = ("bootstrap:global", f"bootstrap:source:{norm_ip}")

        if not isinstance(username, str) or not _USERNAME_RE.fullmatch(username.strip()):
            raise AuthValidationError("username must be 3-64 characters [A-Za-z0-9_.-]")
        norm_username = username.strip()
        if (
            not isinstance(password, str)
            or len(password) < 8
            or len(password) > 1024
            or not password.strip()
        ):
            raise AuthValidationError("password must be 8-1024 non-whitespace characters")

        expected_token, token_err = resolve_bootstrap_token_from_env(env)
        if token_err is not None:
            return AuthOutcome(ok=False, status="blocked", reason=token_err)
        tokenless_ok = is_homelab_first_user_claim_mode(env)
        if not expected_token and not tokenless_ok:
            return AuthOutcome(ok=False, status="blocked", reason="bootstrap_token_unconfigured")

        with self._open_db() as db:
            marker_state = db.execute("SELECT state FROM bootstrap_marker WHERE id = 1").fetchone()[0]
            has_account = db.execute("SELECT 1 FROM admin_account WHERE id = 1").fetchone() is not None
            if marker_state != "fresh_open" or has_account:
                return AuthOutcome(ok=False, status="blocked", reason="bootstrap_closed")

            if self._is_rate_limited(db, boot_buckets, MAX_FAILED_ATTEMPTS, now):
                return AuthOutcome(ok=False, status="rate_limited", reason="rate_limited")

            if expected_token:
                if not isinstance(bootstrap_token, str) or not constant_time_equals(bootstrap_token.strip(), expected_token):
                    db.execute("BEGIN IMMEDIATE")
                    self._record_rate_failure(db, boot_buckets, now)
                    self._insert_audit_event(
                        db,
                        OperationEvent.build(
                            "auth",
                            f"auth-bootstrap-{generate_opaque_token(16)}",
                            "result",
                            {
                                "control_key": "admin_bootstrap",
                                "outcome": "rejected",
                                "reason": "token_invalid",
                            },
                            component="auth",
                        ),
                    )
                    db.commit()
                    return AuthOutcome(ok=False, status="rejected", reason="invalid_bootstrap_token")
                token_digest = sha256_hex(expected_token)
            else:
                # Homelab first-user tokenless claim: allow empty/omitted bootstrap_token ONLY while unclaimed.
                submitted_tok = "" if bootstrap_token is None else (bootstrap_token.strip() if isinstance(bootstrap_token, str) else None)
                if submitted_tok is None or submitted_tok != "":
                    return AuthOutcome(ok=False, status="rejected", reason="invalid_bootstrap_token")
                token_digest = sha256_hex(f"homelab-first-user:{norm_username}:{now_utc}")

            pw_hash = hash_password(password)

            db.execute("BEGIN IMMEDIATE")
            try:
                cur_state = db.execute("SELECT state FROM bootstrap_marker WHERE id = 1").fetchone()[0]
                if cur_state != "fresh_open" or db.execute("SELECT 1 FROM admin_account WHERE id = 1").fetchone():
                    raise AuthConflictError("bootstrap already completed")
                db.execute(
                    "INSERT INTO admin_account VALUES (1, ?, ?, 1, ?, ?)",
                    (norm_username, pw_hash, now_utc, now_utc),
                )
                db.execute(
                    "INSERT INTO mfa_state VALUES (1, 0, NULL, NULL, NULL, ?)",
                    (now_utc,),
                )
                cur = db.execute(
                    "UPDATE bootstrap_marker SET state = 'closed', closed_at_utc = ?, consumed_token_sha256 = ? "
                    "WHERE id = 1 AND state = 'fresh_open'",
                    (now_utc, token_digest),
                )
                if cur.rowcount != 1:
                    raise AuthConflictError("bootstrap marker could not be closed atomically")
                self._clear_rate_buckets(db, boot_buckets)
                session_token, csrf_token = self._issue_session_locked(
                    db,
                    username=norm_username,
                    auth_revision=1,
                    mfa_verified=True,
                    now_epoch=now,
                )
                self._insert_audit_event(
                    db,
                    OperationEvent.build(
                        "auth",
                        f"auth-bootstrap-{generate_opaque_token(16)}",
                        "result",
                        {
                            "control_key": "admin_bootstrap",
                            "control_revision": 1,
                            "outcome": "committed",
                        },
                        component="auth",
                    ),
                )
                self._before_bootstrap_commit()
                db.commit()
            except Exception:
                db.rollback()
                raise

            return AuthOutcome(
                ok=True,
                status="setup_complete",
                username=norm_username,
                mfa_enabled=False,
                session_token=session_token,
                csrf_token=csrf_token,
            )

    @staticmethod
    def _is_rate_limited(db: sqlite3.Connection, buckets: Tuple[str, ...], limit: int, now_epoch: float) -> bool:
        cutoff = now_epoch - RATE_WINDOW_SECONDS
        for bucket in buckets:
            count = db.execute(
                "SELECT COUNT(*) FROM auth_rate_limits WHERE bucket_key = ? AND failed_at_epoch > ?",
                (bucket, cutoff),
            ).fetchone()[0]
            if count >= limit:
                return True
        return False

    @staticmethod
    def _record_rate_failure(db: sqlite3.Connection, buckets: Tuple[str, ...], now_epoch: float) -> None:
        cutoff = now_epoch - RATE_WINDOW_SECONDS
        db.execute("DELETE FROM auth_rate_limits WHERE failed_at_epoch <= ?", (cutoff,))
        for bucket in buckets:
            db.execute("INSERT INTO auth_rate_limits VALUES (?, ?)", (bucket, now_epoch))

    @staticmethod
    def _clear_rate_buckets(db: sqlite3.Connection, buckets: Tuple[str, ...]) -> None:
        for bucket in buckets:
            db.execute("DELETE FROM auth_rate_limits WHERE bucket_key = ?", (bucket,))

    def login(
        self,
        username: str,
        password: str,
        *,
        totp_code: Optional[str] = None,
        recovery_code: Optional[str] = None,
        client_ip: str = "unknown",
        current_session_token: Optional[str] = None,
        now_epoch: Optional[float] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> AuthOutcome:
        """Authenticate sole admin with bounded rate limiting, session rotation, and optional MFA."""
        env = os.environ if environ is None else environ
        now = time.time() if now_epoch is None else float(now_epoch)
        now_utc = _utc_iso(now)
        norm_ip = (client_ip or "unknown").strip()[:64] or "unknown"
        pwd_buckets = ("pwd:account", f"pwd:source:{norm_ip}")
        mfa_buckets = ("mfa:account", f"mfa:source:{norm_ip}")

        with self._open_db() as db:
            acct = db.execute(
                "SELECT username, password_hash, account_revision FROM admin_account WHERE id = 1"
            ).fetchone()
            marker = db.execute("SELECT state FROM bootstrap_marker WHERE id = 1").fetchone()[0]
            if acct is None or marker != "closed":
                return AuthOutcome(ok=False, status="blocked", reason="account_not_initialized")

            stored_user, stored_hash, auth_revision = acct
            mfa_row = db.execute(
                "SELECT enabled, active_seed_envelope_json, last_accepted_step FROM mfa_state WHERE id = 1"
            ).fetchone()
            mfa_enabled = bool(mfa_row[0])

            if self._is_rate_limited(db, pwd_buckets, MAX_FAILED_ATTEMPTS, now):
                return AuthOutcome(ok=False, status="rate_limited", reason="rate_limited", mfa_enabled=mfa_enabled)

            user_ok = isinstance(username, str) and constant_time_equals(username.strip(), stored_user)
            pass_ok = verify_password(stored_hash if user_ok else None, password)
            if not (user_ok and pass_ok):
                db.execute("BEGIN IMMEDIATE")
                self._record_rate_failure(db, pwd_buckets, now)
                self._insert_audit_event(
                    db,
                    OperationEvent.build(
                        "auth",
                        f"auth-login-{generate_opaque_token(16)}",
                        "result",
                        {
                            "control_key": "admin_login",
                            "outcome": "rejected",
                            "reason": "auth_failed",
                        },
                        component="auth",
                    ),
                )
                db.commit()
                return AuthOutcome(ok=False, status="rejected", reason="invalid_credentials", mfa_enabled=mfa_enabled)

            if mfa_enabled:
                try:
                    mfa_key = load_mfa_encryption_key(env, storage_root=self.root, allow_auto_create=False)
                    envelope = json.loads(mfa_row[1])
                    seed_b32 = decrypt_mfa_seed(
                        envelope, key=mfa_key, account_id=stored_user, purpose="totp_seed", version=1
                    )
                except (MfaKeyError, MfaCryptoError, TypeError, json.JSONDecodeError):
                    db.execute("BEGIN IMMEDIATE")
                    self._insert_audit_event(
                        db,
                        OperationEvent.build(
                            "auth",
                            f"auth-mfa-{generate_opaque_token(16)}",
                            "result",
                            {
                                "control_key": "mfa_verification",
                                "outcome": "unavailable",
                                "reason": "missing_key",
                            },
                            component="auth",
                        ),
                    )
                    db.commit()
                    return AuthOutcome(ok=False, status="blocked", reason="mfa_unavailable", mfa_enabled=True)

                has_totp = isinstance(totp_code, str) and bool(totp_code.strip())
                has_recovery = isinstance(recovery_code, str) and bool(recovery_code.strip())
                if not has_totp and not has_recovery:
                    db.execute("BEGIN IMMEDIATE")
                    self._insert_audit_event(
                        db,
                        OperationEvent.build(
                            "auth",
                            f"auth-login-{generate_opaque_token(16)}",
                            "result",
                            {"control_key": "admin_login", "outcome": "mfa_required"},
                            component="auth",
                        ),
                    )
                    db.commit()
                    return AuthOutcome(
                        ok=False, status="mfa_required", reason="mfa_required", mfa_enabled=True
                    )

                if self._is_rate_limited(db, mfa_buckets, MAX_MFA_ATTEMPTS, now):
                    return AuthOutcome(ok=False, status="rate_limited", reason="mfa_rate_limited", mfa_enabled=True)

                if has_totp:
                    matched_step = verify_totp_code(
                        seed_b32,
                        totp_code,
                        now=now,
                        min_valid_step=mfa_row[2],
                    )
                    if matched_step is None:
                        db.execute("BEGIN IMMEDIATE")
                        self._record_rate_failure(db, mfa_buckets, now)
                        self._insert_audit_event(
                            db,
                            OperationEvent.build(
                                "auth",
                                f"auth-mfa-{generate_opaque_token(16)}",
                                "result",
                                {
                                    "control_key": "mfa_verification",
                                    "outcome": "rejected",
                                    "reason": "mfa_invalid",
                                },
                                component="auth",
                            ),
                        )
                        db.commit()
                        return AuthOutcome(ok=False, status="rejected", reason="invalid_mfa_code", mfa_enabled=True)

                    db.execute("BEGIN IMMEDIATE")
                    try:
                        cur = db.execute(
                            "UPDATE mfa_state SET last_accepted_step = ?, updated_at_utc = ? "
                            "WHERE id = 1 AND enabled = 1 AND (last_accepted_step IS NULL OR last_accepted_step < ?)",
                            (matched_step, now_utc, matched_step),
                        )
                        if cur.rowcount != 1:
                            db.rollback()
                            return AuthOutcome(
                                ok=False, status="rejected", reason="replayed_mfa_code", mfa_enabled=True
                            )
                        self._clear_rate_buckets(db, pwd_buckets + mfa_buckets)
                        session_token, csrf_token = self._issue_session_locked(
                            db,
                            username=stored_user,
                            auth_revision=auth_revision,
                            mfa_verified=True,
                            now_epoch=now,
                            prior_token=current_session_token,
                        )
                        self._insert_audit_event(
                            db,
                            OperationEvent.build(
                                "auth",
                                f"auth-login-{generate_opaque_token(16)}",
                                "result",
                                {
                                    "control_key": "admin_login",
                                    "control_revision": auth_revision,
                                    "outcome": "authenticated",
                                },
                                component="auth",
                            ),
                        )
                        db.commit()
                    except Exception:
                        db.rollback()
                        raise
                    return AuthOutcome(
                        ok=True,
                        status="authenticated",
                        username=stored_user,
                        mfa_enabled=True,
                        session_token=session_token,
                        csrf_token=csrf_token,
                    )

                # Single-use recovery code path (password already verified above).
                try:
                    code_digest = recovery_code_verifier(recovery_code)
                except ValueError:
                    code_digest = ""
                db.execute("BEGIN IMMEDIATE")
                try:
                    cur = (
                        db.execute(
                            "UPDATE recovery_codes SET used_at_utc = ? WHERE code_sha256 = ? AND used_at_utc IS NULL",
                            (now_utc, code_digest),
                        )
                        if code_digest
                        else None
                    )
                    if cur is None or cur.rowcount != 1:
                        self._record_rate_failure(db, mfa_buckets, now)
                        self._insert_audit_event(
                            db,
                            OperationEvent.build(
                                "auth",
                                f"auth-mfa-{generate_opaque_token(16)}",
                                "result",
                                {
                                    "control_key": "mfa_recovery",
                                    "outcome": "rejected",
                                    "reason": "mfa_invalid",
                                },
                                component="auth",
                            ),
                        )
                        db.commit()
                        return AuthOutcome(
                            ok=False, status="rejected", reason="invalid_recovery_code", mfa_enabled=True
                        )
                    self._clear_rate_buckets(db, pwd_buckets + mfa_buckets)
                    session_token, csrf_token = self._issue_session_locked(
                        db,
                        username=stored_user,
                        auth_revision=auth_revision,
                        mfa_verified=True,
                        now_epoch=now,
                        prior_token=current_session_token,
                    )
                    self._insert_audit_event(
                        db,
                        OperationEvent.build(
                            "auth",
                            f"auth-recovery-{generate_opaque_token(16)}",
                            "result",
                            {
                                "control_key": "mfa_recovery",
                                "control_revision": auth_revision,
                                "outcome": "authenticated",
                            },
                            component="auth",
                        ),
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
                return AuthOutcome(
                    ok=True,
                    status="authenticated",
                    username=stored_user,
                    mfa_enabled=True,
                    session_token=session_token,
                    csrf_token=csrf_token,
                )

            # Password-only login when MFA is disabled.
            db.execute("BEGIN IMMEDIATE")
            try:
                self._clear_rate_buckets(db, pwd_buckets)
                session_token, csrf_token = self._issue_session_locked(
                    db,
                    username=stored_user,
                    auth_revision=auth_revision,
                    mfa_verified=False,
                    now_epoch=now,
                    prior_token=current_session_token,
                )
                self._insert_audit_event(
                    db,
                    OperationEvent.build(
                        "auth",
                        f"auth-login-{generate_opaque_token(16)}",
                        "result",
                        {
                            "control_key": "admin_login",
                            "control_revision": auth_revision,
                            "outcome": "authenticated",
                        },
                        component="auth",
                    ),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            return AuthOutcome(
                ok=True,
                status="authenticated",
                username=stored_user,
                mfa_enabled=False,
                session_token=session_token,
                csrf_token=csrf_token,
            )

    def validate_session(
        self,
        session_token: Optional[str],
        *,
        now_epoch: Optional[float] = None,
    ) -> Optional[Tuple[SessionRecord, str]]:
        """Validate opaque server-side session under absolute UTC idle & 12h bounds."""
        if not isinstance(session_token, str) or not session_token:
            return None
        if not self.db_path.exists():
            return None
        now = time.time() if now_epoch is None else float(now_epoch)
        digest = token_verifier(session_token)
        try:
            with self._open_db() as db:
                row = db.execute(
                    "SELECT s.session_id, s.csrf_salt, s.username, s.auth_revision, s.mfa_verified, "
                    "s.issued_at_epoch, s.last_seen_epoch, s.expires_at_epoch, s.idle_expires_at_epoch, "
                    "s.revoked, a.account_revision "
                    "FROM sessions s LEFT JOIN admin_account a ON a.id = 1 "
                    "WHERE s.token_sha256 = ?",
                    (digest,),
                ).fetchone()
                if row is None:
                    return None
                (
                    session_id,
                    csrf_salt,
                    username,
                    auth_revision,
                    mfa_verified,
                    issued_at,
                    _last_seen,
                    expires_at,
                    idle_expires_at,
                    revoked,
                    current_acct_rev,
                ) = row
                if revoked or current_acct_rev is None or auth_revision != current_acct_rev:
                    return None
                if now >= expires_at or now >= idle_expires_at:
                    db.execute("BEGIN IMMEDIATE")
                    cur = db.execute(
                        "UPDATE sessions SET revoked = 1, revoked_at_epoch = ? "
                        "WHERE session_id = ? AND revoked = 0",
                        (now, session_id),
                    )
                    if cur.rowcount == 1:
                        self._insert_audit_event(
                            db,
                            OperationEvent.build(
                                "auth",
                                f"auth-session-{generate_opaque_token(16)}",
                                "result",
                                {
                                    "control_key": "admin_session",
                                    "outcome": "expired",
                                    "reason": "expired",
                                },
                                component="auth",
                            ),
                        )
                    db.commit()
                    return None

                new_idle = min(expires_at, now + IDLE_TIMEOUT_SECONDS)
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE sessions SET last_seen_epoch = ?, idle_expires_at_epoch = ? WHERE session_id = ?",
                    (now, new_idle, session_id),
                )
                db.commit()
                record = SessionRecord(
                    session_id=session_id,
                    username=username,
                    auth_revision=auth_revision,
                    mfa_verified=bool(mfa_verified),
                    issued_at_utc=_utc_iso(issued_at),
                    last_seen_at_utc=_utc_iso(now),
                    expires_at_utc=_utc_iso(expires_at),
                    idle_expires_at_utc=_utc_iso(new_idle),
                    revoked=False,
                )
                return record, _compute_csrf_token(csrf_salt, session_token)
        except AuthIntegrityError:
            return None

    def verify_csrf(
        self,
        session_token: Optional[str],
        csrf_token: Optional[str],
        *,
        now_epoch: Optional[float] = None,
    ) -> Optional[SessionRecord]:
        validated = self.validate_session(session_token, now_epoch=now_epoch)
        if validated is None:
            return None
        record, expected_csrf = validated
        if not isinstance(csrf_token, str) or not csrf_token:
            return None
        if not constant_time_equals(csrf_token.strip(), expected_csrf):
            return None
        return record

    def logout(
        self,
        session_token: Optional[str],
        *,
        now_epoch: Optional[float] = None,
    ) -> AuthOutcome:
        if not isinstance(session_token, str) or not session_token:
            return AuthOutcome(ok=False, status="rejected", reason="session_invalid")
        now = time.time() if now_epoch is None else float(now_epoch)
        digest = token_verifier(session_token)
        with self._open_db() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "UPDATE sessions SET revoked = 1, revoked_at_epoch = ? WHERE token_sha256 = ? AND revoked = 0",
                (now, digest),
            )
            if cur.rowcount != 1:
                db.rollback()
                return AuthOutcome(ok=False, status="rejected", reason="session_invalid")
            self._insert_audit_event(
                db,
                OperationEvent.build(
                    "auth",
                    f"auth-logout-{generate_opaque_token(16)}",
                    "result",
                    {"control_key": "admin_logout", "outcome": "revoked"},
                    component="auth",
                ),
            )
            db.commit()
        return AuthOutcome(ok=True, status="logged_out")

    def _verify_fresh_factor_locked(
        self,
        db: sqlite3.Connection,
        *,
        username: str,
        stored_hash: str,
        mfa_key: bytes,
        active_envelope_json: str,
        last_step: Optional[int],
        password: Optional[str],
        totp_code: Optional[str],
        recovery_code: Optional[str],
        now_epoch: float,
        now_utc: str,
        pwd_buckets: Tuple[str, ...],
        mfa_buckets: Tuple[str, ...],
    ) -> Tuple[bool, Optional[str], Optional[int]]:
        if self._is_rate_limited(db, pwd_buckets, MAX_FAILED_ATTEMPTS, now_epoch):
            return False, "rate_limited", None
        if not verify_password(stored_hash, password):
            return False, "invalid_credentials", None
        has_totp = isinstance(totp_code, str) and bool(totp_code.strip())
        has_recovery = isinstance(recovery_code, str) and bool(recovery_code.strip())
        if not has_totp and not has_recovery:
            return False, "fresh_mfa_proof_required", None
        if self._is_rate_limited(db, mfa_buckets, MAX_MFA_ATTEMPTS, now_epoch):
            return False, "mfa_rate_limited", None
        if has_totp:
            try:
                seed_b32 = decrypt_mfa_seed(
                    json.loads(active_envelope_json),
                    key=mfa_key,
                    account_id=username,
                    purpose="totp_seed",
                    version=1,
                )
            except (MfaCryptoError, TypeError, json.JSONDecodeError):
                return False, "mfa_unavailable", None
            matched_step = verify_totp_code(seed_b32, totp_code, now=now_epoch, min_valid_step=last_step)
            if matched_step is None:
                return False, "invalid_mfa_code", None
            return True, None, matched_step
        try:
            code_digest = recovery_code_verifier(recovery_code)
        except ValueError:
            return False, "invalid_recovery_code", None
        cur = db.execute(
            "UPDATE recovery_codes SET used_at_utc = ? WHERE code_sha256 = ? AND used_at_utc IS NULL",
            (now_utc, code_digest),
        )
        if cur.rowcount != 1:
            return False, "invalid_recovery_code", None
        return True, None, None

    def start_mfa_enrollment(
        self,
        session_token: str,
        *,
        password: Optional[str] = None,
        current_totp_code: Optional[str] = None,
        current_recovery_code: Optional[str] = None,
        client_ip: str = "unknown",
        now_epoch: Optional[float] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> AuthOutcome:
        """Create a pending AES-256-GCM encrypted TOTP seed for purpose-bound QR/manual display."""
        env = os.environ if environ is None else environ
        now = time.time() if now_epoch is None else float(now_epoch)
        now_utc = _utc_iso(now)
        norm_ip = (client_ip or "unknown").strip()[:64] or "unknown"
        pwd_buckets = ("pwd:account", f"pwd:source:{norm_ip}")
        mfa_buckets = ("mfa:account", f"mfa:source:{norm_ip}")

        validated = self.validate_session(session_token, now_epoch=now)
        if validated is None:
            return AuthOutcome(ok=False, status="rejected", reason="session_invalid")
        session_rec, _ = validated

        already_enabled = False
        try:
            with self._open_db() as db_probe:
                probe_row = db_probe.execute("SELECT enabled FROM mfa_state WHERE id = 1").fetchone()
                already_enabled = bool(probe_row and probe_row[0])
        except AuthIntegrityError:
            already_enabled = True

        try:
            mfa_key = load_mfa_encryption_key(
                env,
                storage_root=self.root,
                allow_auto_create=not already_enabled,
            )
        except MfaKeyError:
            return AuthOutcome(ok=False, status="blocked", reason="mfa_encryption_key_unavailable")

        with self._open_db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                acct = db.execute(
                    "SELECT username, password_hash FROM admin_account WHERE id = 1"
                ).fetchone()
                mfa_row = db.execute(
                    "SELECT enabled, active_seed_envelope_json, last_accepted_step FROM mfa_state WHERE id = 1"
                ).fetchone()
                if acct is None or mfa_row is None:
                    db.rollback()
                    return AuthOutcome(ok=False, status="blocked", reason="account_not_initialized")
                username, pw_hash = acct
                if session_rec.username != username:
                    db.rollback()
                    return AuthOutcome(ok=False, status="rejected", reason="session_invalid")
                currently_enabled = bool(mfa_row[0])

                if currently_enabled:
                    ok, reason, matched_step = self._verify_fresh_factor_locked(
                        db,
                        username=username,
                        stored_hash=pw_hash,
                        mfa_key=mfa_key,
                        active_envelope_json=mfa_row[1],
                        last_step=mfa_row[2],
                        password=password,
                        totp_code=current_totp_code,
                        recovery_code=current_recovery_code,
                        now_epoch=now,
                        now_utc=now_utc,
                        pwd_buckets=pwd_buckets,
                        mfa_buckets=mfa_buckets,
                    )
                    if not ok:
                        if reason in ("rate_limited", "mfa_rate_limited"):
                            db.rollback()
                            return AuthOutcome(ok=False, status="rate_limited", reason=reason, mfa_enabled=True)
                        if reason == "invalid_credentials":
                            self._record_rate_failure(db, pwd_buckets, now)
                        elif reason in ("invalid_mfa_code", "invalid_recovery_code"):
                            self._record_rate_failure(db, mfa_buckets, now)
                        self._insert_audit_event(
                            db,
                            OperationEvent.build(
                                "auth",
                                f"auth-enroll-{generate_opaque_token(16)}",
                                "result",
                                {
                                    "control_key": "mfa_enrollment",
                                    "outcome": "unavailable" if reason == "mfa_unavailable" else "rejected",
                                    "reason": "integrity_failed" if reason == "mfa_unavailable" else "auth_failed",
                                },
                                component="auth",
                            ),
                        )
                        db.commit()
                        status = "blocked" if reason == "mfa_unavailable" else "rejected"
                        return AuthOutcome(ok=False, status=status, reason=reason, mfa_enabled=True)
                    if matched_step is not None:
                        step_cur = db.execute(
                            "UPDATE mfa_state SET last_accepted_step = ? "
                            "WHERE id = 1 AND enabled = 1 AND (last_accepted_step IS NULL OR last_accepted_step < ?)",
                            (matched_step, matched_step),
                        )
                        if step_cur.rowcount != 1:
                            db.rollback()
                            return AuthOutcome(
                                ok=False, status="rejected", reason="replayed_mfa_code", mfa_enabled=True
                            )
                    self._clear_rate_buckets(db, pwd_buckets + mfa_buckets)

                secret_b32 = generate_totp_secret()
                pending_env = encrypt_mfa_seed(
                    secret_b32, key=mfa_key, account_id=username, purpose="totp_pending_seed", version=1
                )
                uri = build_otpauth_uri(secret_b32, username)

                cur = db.execute(
                    "UPDATE mfa_state SET pending_seed_envelope_json = ?, updated_at_utc = ? "
                    "WHERE id = 1 AND enabled = ?",
                    (json.dumps(pending_env, sort_keys=True, separators=(",", ":")), now_utc, 1 if currently_enabled else 0),
                )
                if cur.rowcount != 1:
                    raise AuthConflictError("MFA state changed concurrently during enrollment start")
                self._insert_audit_event(
                    db,
                    OperationEvent.build(
                        "auth",
                        f"auth-enroll-{generate_opaque_token(16)}",
                        "result",
                        {"control_key": "mfa_enrollment", "outcome": "pending"},
                        component="auth",
                    ),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            return AuthOutcome(
                ok=True,
                status="pending_enrollment",
                username=username,
                mfa_enabled=currently_enabled,
                enrollment_secret=secret_b32,
                enrollment_uri=uri,
            )

    def verify_mfa_enrollment(
        self,
        session_token: str,
        totp_code: str,
        *,
        client_ip: str = "unknown",
        now_epoch: Optional[float] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> AuthOutcome:
        """Activate TOTP MFA only after verifying proof against the pending encrypted seed."""
        env = os.environ if environ is None else environ
        now = time.time() if now_epoch is None else float(now_epoch)
        now_utc = _utc_iso(now)
        norm_ip = (client_ip or "unknown").strip()[:64] or "unknown"
        mfa_buckets = ("mfa:account", f"mfa:source:{norm_ip}")

        validated = self.validate_session(session_token, now_epoch=now)
        if validated is None:
            return AuthOutcome(ok=False, status="rejected", reason="session_invalid")
        session_rec, _ = validated

        try:
            mfa_key = load_mfa_encryption_key(env, storage_root=self.root, allow_auto_create=False)
        except MfaKeyError:
            return AuthOutcome(ok=False, status="blocked", reason="mfa_encryption_key_unavailable")

        with self._open_db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                acct = db.execute("SELECT username, account_revision FROM admin_account WHERE id = 1").fetchone()
                mfa_row = db.execute(
                    "SELECT enabled, pending_seed_envelope_json FROM mfa_state WHERE id = 1"
                ).fetchone()
                if acct is None or mfa_row is None:
                    db.rollback()
                    return AuthOutcome(ok=False, status="blocked", reason="account_not_initialized")
                username, auth_revision = acct
                if session_rec.username != username:
                    db.rollback()
                    return AuthOutcome(ok=False, status="rejected", reason="session_invalid")
                currently_enabled = bool(mfa_row[0])
                if not mfa_row[1]:
                    db.rollback()
                    return AuthOutcome(ok=False, status="rejected", reason="no_pending_enrollment", mfa_enabled=currently_enabled)

                if self._is_rate_limited(db, mfa_buckets, MAX_MFA_ATTEMPTS, now):
                    db.rollback()
                    return AuthOutcome(ok=False, status="rate_limited", reason="mfa_rate_limited", mfa_enabled=currently_enabled)

                try:
                    seed_b32 = decrypt_mfa_seed(
                        json.loads(mfa_row[1]),
                        key=mfa_key,
                        account_id=username,
                        purpose="totp_pending_seed",
                        version=1,
                    )
                except (MfaCryptoError, TypeError, json.JSONDecodeError):
                    db.rollback()
                    return AuthOutcome(ok=False, status="blocked", reason="pending_seed_corrupt", mfa_enabled=currently_enabled)

                matched_step = verify_totp_code(seed_b32, totp_code, now=now, min_valid_step=None)
                if matched_step is None:
                    self._record_rate_failure(db, mfa_buckets, now)
                    self._insert_audit_event(
                        db,
                        OperationEvent.build(
                            "auth",
                            f"auth-enroll-{generate_opaque_token(16)}",
                            "result",
                            {
                                "control_key": "mfa_enrollment",
                                "outcome": "rejected",
                                "reason": "mfa_invalid",
                            },
                            component="auth",
                        ),
                    )
                    db.commit()
                    return AuthOutcome(ok=False, status="rejected", reason="invalid_mfa_code", mfa_enabled=currently_enabled)

                active_env = encrypt_mfa_seed(
                    seed_b32, key=mfa_key, account_id=username, purpose="totp_seed", version=1
                )
                recovery_codes = generate_recovery_codes(RECOVERY_CODE_COUNT)
                new_rev = auth_revision + 1

                acct_cur = db.execute(
                    "UPDATE admin_account SET account_revision = ?, updated_at_utc = ? "
                    "WHERE id = 1 AND account_revision = ?",
                    (new_rev, now_utc, auth_revision),
                )
                mfa_cur = db.execute(
                    "UPDATE mfa_state SET enabled = 1, pending_seed_envelope_json = NULL, "
                    "active_seed_envelope_json = ?, last_accepted_step = ?, updated_at_utc = ? "
                    "WHERE id = 1 AND pending_seed_envelope_json IS NOT NULL",
                    (json.dumps(active_env, sort_keys=True, separators=(",", ":")), matched_step, now_utc),
                )
                if acct_cur.rowcount != 1 or mfa_cur.rowcount != 1:
                    raise AuthConflictError("MFA activation state changed concurrently")
                db.execute("DELETE FROM recovery_codes")
                for code in recovery_codes:
                    db.execute(
                        "INSERT INTO recovery_codes(code_sha256, used_at_utc) VALUES (?, NULL)",
                        (recovery_code_verifier(code),),
                    )
                self._clear_rate_buckets(db, mfa_buckets)
                new_session, new_csrf = self._issue_session_locked(
                    db,
                    username=username,
                    auth_revision=new_rev,
                    mfa_verified=True,
                    now_epoch=now,
                    revoke_all_prior=True,
                )
                self._insert_audit_event(
                    db,
                    OperationEvent.build(
                        "auth",
                        f"auth-enroll-{generate_opaque_token(16)}",
                        "result",
                        {
                            "control_key": "mfa_enrollment",
                            "control_revision": new_rev,
                            "outcome": "enabled",
                        },
                        component="auth",
                    ),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            return AuthOutcome(
                ok=True,
                status="mfa_enrolled",
                username=username,
                mfa_enabled=True,
                session_token=new_session,
                csrf_token=new_csrf,
                recovery_codes=recovery_codes,
            )

    def disable_mfa(
        self,
        session_token: str,
        *,
        password: str,
        totp_code: Optional[str] = None,
        recovery_code: Optional[str] = None,
        client_ip: str = "unknown",
        now_epoch: Optional[float] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> AuthOutcome:
        """Disable MFA only after fresh password + current factor/recovery proof; rotates session."""
        env = os.environ if environ is None else environ
        now = time.time() if now_epoch is None else float(now_epoch)
        now_utc = _utc_iso(now)
        norm_ip = (client_ip or "unknown").strip()[:64] or "unknown"
        pwd_buckets = ("pwd:account", f"pwd:source:{norm_ip}")
        mfa_buckets = ("mfa:account", f"mfa:source:{norm_ip}")

        validated = self.validate_session(session_token, now_epoch=now)
        if validated is None:
            return AuthOutcome(ok=False, status="rejected", reason="session_invalid")
        session_rec, _ = validated

        try:
            mfa_key = load_mfa_encryption_key(env, storage_root=self.root, allow_auto_create=False)
        except MfaKeyError:
            return AuthOutcome(ok=False, status="blocked", reason="mfa_encryption_key_unavailable", mfa_enabled=True)

        with self._open_db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                acct = db.execute(
                    "SELECT username, password_hash, account_revision FROM admin_account WHERE id = 1"
                ).fetchone()
                mfa_row = db.execute(
                    "SELECT enabled, active_seed_envelope_json, last_accepted_step FROM mfa_state WHERE id = 1"
                ).fetchone()
                if acct is None or mfa_row is None:
                    db.rollback()
                    return AuthOutcome(ok=False, status="blocked", reason="account_not_initialized")
                username, pw_hash, auth_revision = acct
                if session_rec.username != username:
                    db.rollback()
                    return AuthOutcome(ok=False, status="rejected", reason="session_invalid")
                if not mfa_row[0]:
                    db.rollback()
                    return AuthOutcome(ok=False, status="rejected", reason="mfa_not_enabled", mfa_enabled=False)

                ok, reason, _matched_step = self._verify_fresh_factor_locked(
                    db,
                    username=username,
                    stored_hash=pw_hash,
                    mfa_key=mfa_key,
                    active_envelope_json=mfa_row[1],
                    last_step=mfa_row[2],
                    password=password,
                    totp_code=totp_code,
                    recovery_code=recovery_code,
                    now_epoch=now,
                    now_utc=now_utc,
                    pwd_buckets=pwd_buckets,
                    mfa_buckets=mfa_buckets,
                )
                if not ok:
                    if reason in ("rate_limited", "mfa_rate_limited"):
                        db.rollback()
                        return AuthOutcome(ok=False, status="rate_limited", reason=reason, mfa_enabled=True)
                    if reason == "invalid_credentials":
                        self._record_rate_failure(db, pwd_buckets, now)
                    elif reason in ("invalid_mfa_code", "invalid_recovery_code"):
                        self._record_rate_failure(db, mfa_buckets, now)
                    self._insert_audit_event(
                        db,
                        OperationEvent.build(
                            "auth",
                            f"auth-disable-{generate_opaque_token(16)}",
                            "result",
                            {
                                "control_key": "mfa_disable",
                                "outcome": "unavailable" if reason == "mfa_unavailable" else "rejected",
                                "reason": "integrity_failed" if reason == "mfa_unavailable" else "auth_failed",
                            },
                            component="auth",
                        ),
                    )
                    db.commit()
                    status = "blocked" if reason == "mfa_unavailable" else "rejected"
                    return AuthOutcome(ok=False, status=status, reason=reason, mfa_enabled=True)

                new_rev = auth_revision + 1
                acct_cur = db.execute(
                    "UPDATE admin_account SET account_revision = ?, updated_at_utc = ? "
                    "WHERE id = 1 AND account_revision = ?",
                    (new_rev, now_utc, auth_revision),
                )
                mfa_cur = db.execute(
                    "UPDATE mfa_state SET enabled = 0, pending_seed_envelope_json = NULL, "
                    "active_seed_envelope_json = NULL, last_accepted_step = NULL, updated_at_utc = ? "
                    "WHERE id = 1 AND enabled = 1",
                    (now_utc,),
                )
                if acct_cur.rowcount != 1 or mfa_cur.rowcount != 1:
                    raise AuthConflictError("MFA disable state changed concurrently")
                db.execute("DELETE FROM recovery_codes")
                self._clear_rate_buckets(db, pwd_buckets + mfa_buckets)
                new_session, new_csrf = self._issue_session_locked(
                    db,
                    username=username,
                    auth_revision=new_rev,
                    mfa_verified=False,
                    now_epoch=now,
                    revoke_all_prior=True,
                )
                self._insert_audit_event(
                    db,
                    OperationEvent.build(
                        "auth",
                        f"auth-disable-{generate_opaque_token(16)}",
                        "result",
                        {
                            "control_key": "mfa_disable",
                            "control_revision": new_rev,
                            "outcome": "disabled",
                        },
                        component="auth",
                    ),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            return AuthOutcome(
                ok=True,
                status="mfa_disabled",
                username=username,
                mfa_enabled=False,
                session_token=new_session,
                csrf_token=new_csrf,
            )

    def get_status(
        self,
        session_token: Optional[str] = None,
        *,
        now_epoch: Optional[float] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> Tuple[AccessStatusSnapshot, Optional[str]]:
        env = os.environ if environ is None else environ
        now = time.time() if now_epoch is None else float(now_epoch)
        transport = resolve_transport_policy(env)
        sec_ok = is_security_acceptance_active(env)
        bstate = self.bootstrap_state(environ=env)

        fail_reason: Optional[str] = None
        if not sec_ok:
            fail_reason = "security_acceptance_pending"
        elif not transport.allowed:
            fail_reason = transport.block_reason
        elif bstate.marker_state == "missing":
            fail_reason = "auth_state_missing"
        elif bstate.marker_state == "corrupt":
            fail_reason = "auth_state_corrupt"

        acct_username: Optional[str] = None
        mfa_enabled = False
        mfa_pending = False
        recovery_remaining = 0
        if bstate.account_present:
            try:
                with self._open_db() as db:
                    acct_row = db.execute("SELECT username FROM admin_account WHERE id = 1").fetchone()
                    mfa_row = db.execute(
                        "SELECT enabled, pending_seed_envelope_json FROM mfa_state WHERE id = 1"
                    ).fetchone()
                    recovery_remaining = db.execute(
                        "SELECT COUNT(*) FROM recovery_codes WHERE used_at_utc IS NULL"
                    ).fetchone()[0]
                    if acct_row:
                        acct_username = acct_row[0]
                    if mfa_row:
                        mfa_enabled = bool(mfa_row[0])
                        mfa_pending = mfa_row[1] is not None
            except AuthIntegrityError:
                fail_reason = fail_reason or "auth_state_corrupt"

        validated = self.validate_session(session_token, now_epoch=now) if fail_reason is None else None
        if validated is not None:
            rec, csrf = validated
            return (
                AccessStatusSnapshot(
                    schema_version=AUTH_SCHEMA_VERSION,
                    security_acceptance_active=sec_ok,
                    setup_open=bstate.setup_open,
                    bootstrap_state=bstate,
                    account_configured=bstate.account_present,
                    username=rec.username,
                    mfa_enabled=mfa_enabled,
                    mfa_pending=mfa_pending,
                    recovery_codes_remaining=recovery_remaining,
                    authenticated=True,
                    session_expires_at_utc=rec.expires_at_utc,
                    session_idle_expires_at_utc=rec.idle_expires_at_utc,
                    transport=transport,
                    fail_closed_reason=fail_reason,
                ),
                csrf,
            )

        return (
            AccessStatusSnapshot(
                schema_version=AUTH_SCHEMA_VERSION,
                security_acceptance_active=sec_ok,
                setup_open=bstate.setup_open and sec_ok and transport.allowed,
                bootstrap_state=bstate,
                account_configured=bstate.account_present,
                username=acct_username,
                mfa_enabled=mfa_enabled,
                mfa_pending=mfa_pending,
                recovery_codes_remaining=recovery_remaining,
                authenticated=False,
                session_expires_at_utc=None,
                session_idle_expires_at_utc=None,
                transport=transport,
                fail_closed_reason=fail_reason,
            ),
            None,
        )

    def account_state(self) -> Optional[AdminAccountState]:
        if not self.db_path.exists():
            return None
        with self._open_db() as db:
            acct = db.execute(
                "SELECT username, created_at_utc, account_revision FROM admin_account WHERE id = 1"
            ).fetchone()
            if acct is None:
                return None
            mfa = db.execute(
                "SELECT enabled, pending_seed_envelope_json FROM mfa_state WHERE id = 1"
            ).fetchone()
            rem = db.execute("SELECT COUNT(*) FROM recovery_codes WHERE used_at_utc IS NULL").fetchone()[0]
            return AdminAccountState(
                username=acct[0],
                created_at_utc=acct[1],
                account_revision=acct[2],
                mfa_enabled=bool(mfa[0]),
                mfa_pending=mfa[1] is not None,
                recovery_codes_remaining=rem,
            )

    def mfa_state(self, *, environ: Optional[Mapping[str, str]] = None) -> Optional[MfaState]:
        env = os.environ if environ is None else environ
        if not self.db_path.exists():
            return None
        with self._open_db() as db:
            mfa = db.execute(
                "SELECT enabled, pending_seed_envelope_json, last_accepted_step, updated_at_utc "
                "FROM mfa_state WHERE id = 1"
            ).fetchone()
            if mfa is None:
                return None
            rem = db.execute("SELECT COUNT(*) FROM recovery_codes WHERE used_at_utc IS NULL").fetchone()[0]
        try:
            load_mfa_encryption_key(
                env,
                storage_root=self.root,
                allow_auto_create=not bool(mfa[0]),
            )
            key_ok = True
        except MfaKeyError:
            key_ok = False
        return MfaState(
            enabled=bool(mfa[0]),
            pending_enrollment=mfa[1] is not None,
            last_accepted_step=mfa[2],
            recovery_codes_remaining=rem,
            encryption_key_configured=key_ok,
            updated_at_utc=mfa[3],
        )

    def audit_events(self) -> list[Dict[str, Any]]:
        with self._open_db() as db:
            rows = db.execute(
                "SELECT event_id, operation_id, kind, phase, component, observed_at, fields_json, context_json "
                "FROM auth_audit_events ORDER BY rowid"
            ).fetchall()
            return [
                {
                    "event_id": r[0],
                    "operation_id": r[1],
                    "kind": r[2],
                    "phase": r[3],
                    "component": r[4],
                    "observed_at": r[5],
                    "fields": json.loads(r[6]),
                    "context": json.loads(r[7]),
                }
                for r in rows
            ]


def _parse_envelope_json(raw: str) -> dict:
    obj = json.loads(raw)
    if not isinstance(obj, dict) or set(obj) != {"v", "alg", "purpose", "account", "nonce_b64", "ciphertext_b64"}:
        raise ValueError("invalid MFA seed envelope")
    return obj
