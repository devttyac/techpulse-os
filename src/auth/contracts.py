"""Immutable contracts and C12/F08 policy constants for TP24 sole-admin auth."""

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


AUTH_SCHEMA_VERSION = 1
IDLE_TIMEOUT_SECONDS = 1800
ABSOLUTE_TIMEOUT_SECONDS = 43200
MAX_FAILED_ATTEMPTS = 5
MAX_MFA_ATTEMPTS = 5
RATE_WINDOW_SECONDS = 900
TOTP_DIGITS = 6
TOTP_STEP_SECONDS = 30
TOTP_WINDOW_STEPS = 1
RECOVERY_CODE_COUNT = 6

SESSION_COOKIE_NAME = "techpulse_admin_session"


@dataclass(frozen=True)
class TransportPolicy:
    """Resolved transport, cookie, origin, and proxy policy for /auth/* routes."""

    mode: str
    allowed: bool
    configured_base_url: Optional[str]
    configured_origin: Optional[str]
    effective_scheme: str
    effective_host: Optional[str]
    cookie_secure: bool
    cookie_httponly: bool
    cookie_samesite: str
    private_http_opt_in: bool
    trusted_proxies: Tuple[str, ...]
    transport_warning: Optional[str]
    block_reason: Optional[str] = None

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "allowed": self.allowed,
            "configured_origin": self.configured_origin,
            "effective_scheme": self.effective_scheme,
            "cookie_secure": self.cookie_secure,
            "cookie_httponly": self.cookie_httponly,
            "cookie_samesite": self.cookie_samesite,
            "private_http_opt_in": self.private_http_opt_in,
            "transport_warning": self.transport_warning,
            "block_reason": self.block_reason,
        }


@dataclass(frozen=True)
class BootstrapState:
    """Durable fresh-install marker and one-use bootstrap readiness."""

    marker_present: bool
    marker_state: str
    account_present: bool
    setup_open: bool
    bootstrap_token_configured: bool
    recovery_policy: str = "verified_owner_backup_only"
    bootstrap_token_required: bool = True

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "marker_present": self.marker_present,
            "marker_state": self.marker_state,
            "account_present": self.account_present,
            "setup_open": self.setup_open,
            "bootstrap_token_configured": self.bootstrap_token_configured,
            "bootstrap_token_required": self.bootstrap_token_required,
            "recovery_policy": self.recovery_policy,
        }


@dataclass(frozen=True)
class AdminAccountState:
    """Sanitized sole-admin account metadata (never includes password hash)."""

    username: str
    created_at_utc: str
    account_revision: int
    mfa_enabled: bool
    mfa_pending: bool
    recovery_codes_remaining: int


@dataclass(frozen=True)
class MfaState:
    """Sanitized TOTP & recovery-code state (never includes seeds or codes)."""

    enabled: bool
    pending_enrollment: bool
    last_accepted_step: Optional[int]
    recovery_codes_remaining: int
    encryption_key_configured: bool
    updated_at_utc: Optional[str] = None


@dataclass(frozen=True)
class SessionRecord:
    """Server-side active session metadata (never holds raw session token)."""

    session_id: str
    username: str
    auth_revision: int
    mfa_verified: bool
    issued_at_utc: str
    last_seen_at_utc: str
    expires_at_utc: str
    idle_expires_at_utc: str
    revoked: bool = False


@dataclass(frozen=True)
class AuthOutcome:
    """Outcome of a bootstrap, login, logout, or MFA action."""

    ok: bool
    status: str
    reason: Optional[str] = None
    username: Optional[str] = None
    mfa_enabled: bool = False
    transport_warning: Optional[str] = None
    session_token: Optional[str] = field(default=None, repr=False)
    csrf_token: Optional[str] = field(default=None, repr=False)
    recovery_codes: Tuple[str, ...] = field(default=(), repr=False)
    enrollment_uri: Optional[str] = field(default=None, repr=False)
    enrollment_secret: Optional[str] = field(default=None, repr=False)


@dataclass(frozen=True)
class AccessStatusSnapshot:
    """Public/authenticated access status snapshot for /auth/status."""

    schema_version: int
    security_acceptance_active: bool
    setup_open: bool
    bootstrap_state: BootstrapState
    account_configured: bool
    username: Optional[str]
    mfa_enabled: bool
    mfa_pending: bool
    recovery_codes_remaining: int
    authenticated: bool
    session_expires_at_utc: Optional[str]
    session_idle_expires_at_utc: Optional[str]
    transport: TransportPolicy
    fail_closed_reason: Optional[str] = None
    programmatic_api_auth_preserved: bool = True

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "security_acceptance_active": self.security_acceptance_active,
            "setup_open": self.setup_open,
            "bootstrap_token_required": self.bootstrap_state.bootstrap_token_required,
            "bootstrap_state": self.bootstrap_state.to_public_dict(),
            "account_configured": self.account_configured,
            "username": self.username if self.authenticated else None,
            "mfa_enabled": self.mfa_enabled,
            "mfa_pending": self.mfa_pending,
            "recovery_codes_remaining": self.recovery_codes_remaining if self.authenticated else 0,
            "authenticated": self.authenticated,
            "session_expires_at_utc": self.session_expires_at_utc if self.authenticated else None,
            "session_idle_expires_at_utc": self.session_idle_expires_at_utc if self.authenticated else None,
            "transport": self.transport.to_public_dict(),
            "fail_closed_reason": self.fail_closed_reason,
            "programmatic_api_auth_preserved": self.programmatic_api_auth_preserved,
        }
