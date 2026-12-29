"""Cryptographic primitives for TP24 sole-admin auth, TOTP MFA, and AES-256-GCM seed protection."""

import base64
import binascii
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import struct
import time
from typing import Mapping, Optional, Tuple
from urllib.parse import quote

from src.auth.contracts import RECOVERY_CODE_COUNT, TOTP_DIGITS, TOTP_STEP_SECONDS, TOTP_WINDOW_STEPS


_ARGON2_CACHE = None


def _get_argon2_state():
    """Lazily initialize Argon2id hasher and dummy timing-equalizer hash on first password operation."""
    global _ARGON2_CACHE
    if _ARGON2_CACHE is None:
        import argon2
        from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

        hasher = argon2.PasswordHasher(
            time_cost=3,
            memory_cost=65536,
            parallelism=1,
            hash_len=32,
            salt_len=16,
            type=argon2.Type.ID,
        )
        dummy_hash = hasher.hash("dummy-timing-equalizer-not-a-credential")
        _ARGON2_CACHE = (hasher, dummy_hash, (VerifyMismatchError, InvalidHashError, VerificationError))
    return _ARGON2_CACHE


def _get_aesgcm():
    """Lazily import cryptography AESGCM primitives so stdlib CLI commands stay dependency-free."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM, InvalidTag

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
    hasher, _, _ = _get_argon2_state()
    return hasher.hash(password)


def verify_password(stored_hash: Optional[str], candidate: Optional[str]) -> bool:
    """Verify candidate password against stored Argon2id hash; equalizes missing hash timing."""
    if not isinstance(candidate, str) or not candidate or len(candidate) > 1024:
        return False
    hasher, dummy_hash, argon2_errors = _get_argon2_state()
    target = stored_hash if isinstance(stored_hash, str) and stored_hash.startswith("$argon2id$") else dummy_hash
    try:
        verified = hasher.verify(target, candidate)
    except argon2_errors:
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


MFA_KEY_FILE_ENV_VAR = "TECHPULSE_MFA_ENCRYPTION_KEY_FILE"
BOOTSTRAP_TOKEN_FILE_ENV_VAR = "TECHPULSE_BOOTSTRAP_TOKEN_FILE"
AUTO_MFA_KEY_FILENAME = "mfa_encryption.key"
MAX_SECRET_FILE_BYTES = 4096


def _secret_file_has_unsafe_symlink_parent(full_path: str) -> bool:
    """Return True if any ancestor directory of full_path is a symlink (allowing macOS root aliases)."""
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


def read_secret_file_strict(
    raw_path: object,
    *,
    env_name: str,
    max_bytes: int = MAX_SECRET_FILE_BYTES,
) -> str:
    """Safely read a regular non-symlink secret file with mode & 0o027 == 0 and symlink-free ancestors."""
    if type(raw_path) is not str or not raw_path or raw_path != raw_path.strip():
        raise ValueError(f"{env_name}: invalid_secret_file_path")
    if (
        not raw_path.startswith("/")
        or raw_path.startswith("//")
        or any(ch in "\x00\r\n" for ch in raw_path)
        or ".." in raw_path.split("/")
    ):
        raise ValueError(f"{env_name}: invalid_secret_file_path")
    if _secret_file_has_unsafe_symlink_parent(raw_path):
        raise ValueError(f"{env_name}: secret_file_unreadable")
    try:
        st = os.lstat(raw_path)
    except OSError as exc:
        raise ValueError(f"{env_name}: secret_file_unreadable") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{env_name}: secret_file_unreadable")
    if st.st_mode & 0o027:
        raise ValueError(f"{env_name}: secret_file_insecure_perms")
    if st.st_size <= 0 or st.st_size > max_bytes:
        raise ValueError(f"{env_name}: secret_file_invalid_size")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(raw_path, flags)
        fst = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino) or not stat.S_ISREG(fst.st_mode):
            raise ValueError(f"{env_name}: secret_file_unreadable")
        if fst.st_mode & 0o027:
            raise ValueError(f"{env_name}: secret_file_insecure_perms")
        if fst.st_size <= 0 or fst.st_size > max_bytes:
            raise ValueError(f"{env_name}: secret_file_invalid_size")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw_bytes = handle.read(max_bytes + 1)
    except OSError as exc:
        raise ValueError(f"{env_name}: secret_file_unreadable") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw_bytes) == 0 or len(raw_bytes) > max_bytes:
        raise ValueError(f"{env_name}: secret_file_invalid_size")
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{env_name}: secret_file_invalid_encoding") from exc
    if decoded.endswith("\r\n"):
        decoded = decoded[:-2]
    elif decoded.endswith("\n"):
        decoded = decoded[:-1]
    if not decoded or any(ord(ch) < 33 or ord(ch) == 127 or ch.isspace() for ch in decoded):
        raise ValueError(f"{env_name}: secret_file_invalid_content")
    return decoded


def resolve_bootstrap_token_from_env(
    environ: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve bootstrap token from TECHPULSE_BOOTSTRAP_TOKEN_FILE or TECHPULSE_BOOTSTRAP_TOKEN.

    Returns (token_or_none, error_reason_or_none). Never falls back if *_FILE is invalid.
    """
    env = os.environ if environ is None else environ
    raw_file = env.get(BOOTSTRAP_TOKEN_FILE_ENV_VAR)
    if raw_file is not None and (type(raw_file) is not str or raw_file.strip() != ""):
        try:
            tok = read_secret_file_strict(raw_file, env_name=BOOTSTRAP_TOKEN_FILE_ENV_VAR)
            return tok, None
        except ValueError:
            return None, "bootstrap_token_file_invalid"
    raw_tok = env.get("TECHPULSE_BOOTSTRAP_TOKEN", "")
    if type(raw_tok) is not str:
        return None, "bootstrap_token_invalid"
    cleaned = raw_tok.strip()
    return (cleaned if cleaned else None), None


def is_homelab_auto_auth_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Return True when homelab opt-in mode allows auto MFA key persistence and first-user claim."""
    env = os.environ if environ is None else environ
    raw_profile = env.get("TECHPULSE_DEPLOYMENT_PROFILE", "")
    if type(raw_profile) is not str:
        return False
    profile = raw_profile.strip().lower() or "homelab"
    if profile != "homelab":
        return False
    raw_fetch = env.get("TECHPULSE_HOMELAB_GENERAL_FETCH", "")
    return type(raw_fetch) is str and raw_fetch.strip().lower() in ("1", "true", "yes", "on")


def ensure_or_load_auto_mfa_key(
    storage_root: str | os.PathLike,
    *,
    create_if_missing: bool = True,
) -> str:
    """Load or atomically mint a 32-byte (64-hex) MFA key at <STORAGE_DIR>/state/mfa_encryption.key (0600)."""
    root = Path(storage_root)
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise MfaKeyError("storage root is unsafe for auto MFA key")
    state_dir = root / "state"
    if state_dir.is_symlink() or (state_dir.exists() and not state_dir.is_dir()):
        raise MfaKeyError("state directory is unsafe for auto MFA key")
    key_path = state_dir / AUTO_MFA_KEY_FILENAME
    if key_path.is_symlink():
        raise MfaKeyError("auto MFA key path must not be a symlink")
    if key_path.exists():
        try:
            return read_secret_file_strict(str(key_path), env_name=AUTO_MFA_KEY_FILENAME)
        except ValueError as exc:
            raise MfaKeyError(f"auto MFA key unreadable: {exc}") from exc
    if not create_if_missing:
        raise MfaKeyError("TECHPULSE_MFA_ENCRYPTION_KEY is missing")

    root.mkdir(parents=True, exist_ok=True)
    if not state_dir.exists():
        os.mkdir(state_dir, 0o700)
    try:
        st_dir = os.lstat(state_dir)
    except OSError as exc:
        raise MfaKeyError("failed to inspect state directory") from exc
    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
        raise MfaKeyError("state directory is unsafe")
    os.chmod(state_dir, 0o700)

    generated_hex = secrets.token_hex(32)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(str(key_path), flags, 0o600)
        os.fchmod(fd, 0o600)
        payload = (generated_hex + "\n").encode("ascii")
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
        os.fsync(fd)
    except FileExistsError:
        pass
    except OSError as exc:
        raise MfaKeyError("failed to persist auto MFA key") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    try:
        return read_secret_file_strict(str(key_path), env_name=AUTO_MFA_KEY_FILENAME)
    except ValueError as exc:
        raise MfaKeyError(f"auto MFA key verification failed: {exc}") from exc


def load_mfa_encryption_key(
    environ=None,
    *,
    storage_root: str | os.PathLike | None = None,
    allow_auto_create: bool = False,
) -> bytes:
    """Load MFA encryption key from *_FILE, env var, or homelab state/mfa_encryption.key, enforcing separation."""
    env = os.environ if environ is None else environ
    raw_file = env.get(MFA_KEY_FILE_ENV_VAR)
    raw_mfa = ""
    source_label = "TECHPULSE_MFA_ENCRYPTION_KEY"
    if raw_file is not None and (type(raw_file) is not str or raw_file.strip() != ""):
        source_label = MFA_KEY_FILE_ENV_VAR
        try:
            raw_mfa = read_secret_file_strict(raw_file, env_name=MFA_KEY_FILE_ENV_VAR)
        except ValueError as exc:
            raise MfaKeyError(f"{MFA_KEY_FILE_ENV_VAR} is unreadable or insecure") from exc
    else:
        env_val = env.get("TECHPULSE_MFA_ENCRYPTION_KEY", "")
        if type(env_val) is not str:
            raise MfaKeyError("TECHPULSE_MFA_ENCRYPTION_KEY must be a string")
        raw_mfa = env_val
        if not raw_mfa.strip() and storage_root is not None and is_homelab_auto_auth_enabled(env):
            raw_mfa = ensure_or_load_auto_mfa_key(
                storage_root,
                create_if_missing=allow_auto_create,
            )
            source_label = AUTO_MFA_KEY_FILENAME

    mfa_key = _decode_aes256_key(raw_mfa, env_name=source_label)
    raw_provider = env.get("TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY", "")
    if type(raw_provider) is str and raw_provider.strip():
        if constant_time_equals(raw_mfa.strip(), raw_provider.strip()):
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
    aesgcm_cls, _ = _get_aesgcm()
    nonce = os.urandom(12)
    aad = _build_mfa_aad(account_id=account_id, purpose=purpose, version=version)
    ciphertext = aesgcm_cls(key).encrypt(nonce, seed_b32.encode("utf-8"), aad)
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
    aesgcm_cls, invalid_tag_cls = _get_aesgcm()
    aad = _build_mfa_aad(account_id=account_id, purpose=purpose, version=version)
    try:
        plaintext = aesgcm_cls(key).decrypt(nonce, ciphertext, aad).decode("utf-8")
    except (invalid_tag_cls, UnicodeDecodeError) as exc:
        raise MfaCryptoError("MFA seed authentication failed") from exc
    try:
        _decode_base32_secret(plaintext)
    except ValueError as exc:
        raise MfaCryptoError("decrypted MFA seed is invalid") from exc
    return plaintext
