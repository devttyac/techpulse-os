"""Versioned nonsecret Settings snapshots and disabled model admission.

TP05 binds the saved schedule to retained timezone rules. Chat adapter, key
custody and cleanup consumers have separate owners.
"""

import argparse
import http.client
import ipaddress
import json
import hashlib
import os
import posixpath
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Tuple
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.auth.contracts import TransportPolicy
from src.auth.crypto import (
    BOOTSTRAP_TOKEN_FILE_ENV_VAR,
    MFA_KEY_FILE_ENV_VAR,
    MfaKeyError,
    constant_time_equals,
    load_mfa_encryption_key,
    read_secret_file_strict,
    resolve_bootstrap_token_from_env,
)
from src.auth.service import resolve_transport_policy
from src.operations import OperationEvent
from src.provider_keys import (
    ALLOWED_PROVIDERS,
    KEYGATE_ALIAS_ENV_NAMES,
    KEYGATE_CALLER_TOKEN_FILE_ENV_VAR,
    KEYGATE_ENV_NAMES,
    KEYGATE_PROVIDER_URL_ENV_VARS,
    PROVIDER_ENV_VARS,
    PROVIDER_KEY_NEXT_ENV_VAR,
    PROVIDER_KEY_VERSION_ENV_VAR,
    PROVIDER_KEY_VERSION_NEXT_ENV_VAR,
    ProviderKeyCryptoError,
    ProviderKeyError,
    _resolve_keygate_credential,
    coerce_and_validate_key,
    decrypt_provider_key,
    decrypt_stored_provider_credential,
    encrypt_provider_key,
    get_configured_keygate_token_path,
    get_configured_keygate_url,
    is_provider_keygate_managed,
    load_next_provider_encryption_key,
    load_provider_encryption_key,
    next_key_version_label,
    parse_keygate_enabled,
    parse_provider_envelope_json,
    provider_record_id,
    read_keygate_caller_token,
    resolve_effective_provider_credential,
    stage_key_rotation,
    validate_key_version,
    validate_keygate_url,
    validate_provider_api_key,
)
from src.state_store import StateStore, StoreIntegrityError


def _get_cron_trigger():
    """Lazily import APScheduler CronTrigger so stdlib preflight/healthcheck run without third-party wheels."""
    from apscheduler.triggers.cron import CronTrigger

    return CronTrigger


CONTROL_KEY = "settings_snapshot"
MAX_EPISODES_RETAINED_LIMIT = 3650
REQUIRED_FIELDS = frozenset({"max_episodes_retained", "cron_schedule", "timezone_id",
                             "chat_provider", "chat_model"})
DEFAULT_STUDIO_VOICE_MALE = "Puck"
DEFAULT_STUDIO_VOICE_FEMALE = "Kore"
STUDIO_VOICE_DEFAULTS = {
    "studio_voice_male": DEFAULT_STUDIO_VOICE_MALE,
    "studio_voice_female": DEFAULT_STUDIO_VOICE_FEMALE,
}
FIELDS = REQUIRED_FIELDS | frozenset(STUDIO_VOICE_DEFAULTS)

_RAW_STUDIO_VOICES = (
    ("Zephyr", "Bright, clear, upbeat"),
    ("Puck", "Upbeat, lively, conversational"),
    ("Charon", "Informative, steady, authoritative"),
    ("Kore", "Firm, articulate, clear"),
    ("Fenrir", "Excitable, energetic, dynamic"),
    ("Leda", "Youthful, bright, engaging"),
    ("Orus", "Firm, resonant, grounded"),
    ("Aoede", "Breezy, warm, natural"),
    ("Callirrhoe", "Easy-going, relaxed, approachable"),
    ("Autonoe", "Bright, crisp, expressive"),
    ("Enceladus", "Breathy, soft, intimate"),
    ("Iapetus", "Clear, measured, composed"),
    ("Umbriel", "Easy-going, calm, smooth"),
    ("Algieba", "Smooth, polished, broadcast"),
    ("Despina", "Smooth, warm, flowing"),
    ("Erinome", "Clear, poised, precise"),
    ("Algenib", "Gravelly, textured, distinct"),
    ("Rasalgethi", "Informative, analytical, thoughtful"),
    ("Laomedeia", "Upbeat, curious, lively"),
    ("Achernar", "Soft, gentle, calm"),
    ("Alnilam", "Firm, confident, direct"),
    ("Schedar", "Even, balanced, neutral"),
    ("Gacrux", "Mature, warm, seasoned"),
    ("Pulcherrima", "Forward, crisp, projecting"),
    ("Achird", "Friendly, warm, inviting"),
    ("Zubenelgenubi", "Casual, natural, relaxed"),
    ("Vindemiatrix", "Gentle, thoughtful, calm"),
    ("Sadachbia", "Lively, animated, expressive"),
    ("Sadaltager", "Knowledgeable, composed, explanatory"),
    ("Sulafat", "Warm, welcoming, rich"),
)
STUDIO_PREBUILT_VOICES = tuple(
    {
        "id": vid,
        "name": vid,
        "style": desc,
        "tone": desc,
        "description": desc,
        "label": f"{vid} — {desc}",
    }
    for vid, desc in _RAW_STUDIO_VOICES
)
STUDIO_VOICE_IDS = frozenset(item["id"] for item in STUDIO_PREBUILT_VOICES)
HOMELAB_CHAT_MODELS = {
    "gemini": ("gemini-3.6-flash", "gemini-2.5-flash", "gemini-2.5-pro"),
    "openrouter": ("anthropic/claude-sonnet-4", "openai/gpt-4.1-mini", "google/gemini-2.5-flash"),
}


def _homelab_opt_in_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Lazy wrapper avoiding circular import with src.acquisition.homelab_fetch."""
    from src.acquisition.homelab_fetch import is_homelab_general_fetch_enabled

    return is_homelab_general_fetch_enabled(environ)
MODEL_BINDINGS = frozenset({"api_endpoint", "model_version", "price_revision",
                            "capability_revision", "adapter_revision", "budget_revision",
                            "grounding_revision", "citation_revision", "pi_revision",
                            "real_article_revision"})
CURRENT_MODEL_BINDINGS = {
    "api_endpoint": "v1beta/models/gemini-3.6-flash",
    "model_version": "3.6-flash-07-2026",
    "price_revision": None,
    "capability_revision": None,
    "adapter_revision": None,
    "budget_revision": "direct-gemini-usd-0.05-20000-2048-one-call",
    "grounding_revision": None,
    "citation_revision": None,
    "pi_revision": None,
    "real_article_revision": None,
}
RUNTIME_BINDINGS_FILE_ENV_VAR = "TECHPULSE_RUNTIME_MODEL_BINDINGS_FILE"
RUNTIME_BINDINGS_JSON_ENV_VAR = "TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON"
MAX_RUNTIME_BINDINGS_BYTES = 16 * 1024


def _bindings_no_dup_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate_json_key")
        obj[key] = value
    return obj


def _bindings_reject_constant(token: str):
    raise ValueError(f"invalid_json_constant:{token}")


def _has_unsafe_binding_chars(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F or ch in ("\u0085", "\u2028", "\u2029"):
            return True
        if unicodedata.category(ch) in ("Cf", "Co", "Cs"):
            return True
    return False


def _load_runtime_bindings_override(environ: Optional[Mapping[str, str]]) -> tuple[dict, bool]:
    """Optionally overlay validated runtime model bindings from owner-checked file or env JSON.

    The dir_fd/O_NOFOLLOW owner-checked file loader (TECHPULSE_RUNTIME_MODEL_BINDINGS_FILE)
    always takes precedence over TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON, which is restricted
    to trusted operator fallback contexts only.
    """
    env = os.environ if environ is None else environ
    merged = dict(CURRENT_MODEL_BINDINGS)
    raw_json = env.get(RUNTIME_BINDINGS_JSON_ENV_VAR, "")
    raw_file = env.get(RUNTIME_BINDINGS_FILE_ENV_VAR, "")
    payload_text = None
    if raw_json is not None and type(raw_json) is not str:
        return merged, False
    if raw_file is not None and type(raw_file) is not str:
        return merged, False
    if type(raw_file) is str and raw_file.strip():
        if "\x00" in raw_file or _has_unsafe_binding_chars(raw_file):
            return merged, False
        raw_file_str = raw_file.strip()
        if (
            not raw_file_str.startswith("/")
            or raw_file_str.startswith("//")
            or raw_file_str.endswith("/")
        ):
            return merged, False
        raw_segments = raw_file_str.split("/")
        if "." in raw_segments or ".." in raw_segments:
            return merged, False
        import stat as _stat
        candidate = Path(raw_file_str)
        if not candidate.is_absolute() or ".." in candidate.parts or not candidate.name:
            return merged, False
        allowed_uids = (0, os.geteuid())
        anchor_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        dir_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        leaf_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        dir_fd = -1
        fd = -1
        try:
            dir_fd = os.open(candidate.anchor, anchor_flags)
            root_st = os.fstat(dir_fd)
            if not _stat.S_ISDIR(root_st.st_mode) or root_st.st_uid not in allowed_uids:
                return merged, False
            for part in candidate.parts[1:-1]:
                if not part or part in (".", ".."):
                    return merged, False
                next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
                pst = os.fstat(dir_fd)
                if not _stat.S_ISDIR(pst.st_mode) or pst.st_uid not in allowed_uids:
                    return merged, False
                if (pst.st_mode & 0o022) != 0 and not (pst.st_mode & _stat.S_ISVTX):
                    return merged, False
            ls = os.stat(candidate.name, dir_fd=dir_fd, follow_symlinks=False)
            if _stat.S_ISLNK(ls.st_mode) or not _stat.S_ISREG(ls.st_mode):
                return merged, False
            if (ls.st_mode & 0o022) != 0 or ls.st_uid not in allowed_uids:
                return merged, False
            if ls.st_size <= 0 or ls.st_size > MAX_RUNTIME_BINDINGS_BYTES:
                return merged, False
            fd = os.open(candidate.name, leaf_flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = -1
            fs = os.fstat(fd)
            if (fs.st_dev, fs.st_ino) != (ls.st_dev, ls.st_ino) or not _stat.S_ISREG(fs.st_mode):
                return merged, False
            if (fs.st_mode & 0o022) != 0 or fs.st_uid not in allowed_uids:
                return merged, False
            if fs.st_size <= 0 or fs.st_size > MAX_RUNTIME_BINDINGS_BYTES:
                return merged, False
            chunks = []
            total = 0
            while total <= MAX_RUNTIME_BINDINGS_BYTES:
                chunk = os.read(fd, min(4096, MAX_RUNTIME_BINDINGS_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total == 0 or total > MAX_RUNTIME_BINDINGS_BYTES:
                return merged, False
            payload_text = b"".join(chunks).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return merged, False
        finally:
            if dir_fd >= 0:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    elif type(raw_json) is str and raw_json.strip():
        payload_text = raw_json.strip()
        if len(payload_text.encode("utf-8")) > MAX_RUNTIME_BINDINGS_BYTES:
            return merged, False
    if payload_text is None:
        return merged, False
    try:
        parsed = json.loads(
            payload_text,
            object_pairs_hook=_bindings_no_dup_pairs,
            parse_constant=_bindings_reject_constant,
        )
    except (ValueError, RecursionError):
        return merged, False
    if type(parsed) is not dict:
        return merged, False
    for key, value in parsed.items():
        if type(key) is not str or key not in MODEL_BINDINGS:
            return dict(CURRENT_MODEL_BINDINGS), False
        if value is not None:
            if type(value) is not str or len(value) > 256 or not value.strip():
                return dict(CURRENT_MODEL_BINDINGS), False
            if _has_unsafe_binding_chars(value):
                return dict(CURRENT_MODEL_BINDINGS), False
            merged[key] = value.strip()
        else:
            merged[key] = None
    return merged, True
MODEL_REGISTRY = ({
    "provider": "gemini",
    "model": "gemini-3.6-flash",
    "approval_status": "pending",
    "approval_ref": None,
    "review_evidence": None,
    "bindings": dict(CURRENT_MODEL_BINDINGS),
    "evaluation_reference": "F05 Gemini Model Validation 2026-10-21",
    "budget": {"max_usd": 0.05, "max_input_tokens": 20000,
               "max_output_and_thinking_tokens": 2048, "max_calls": 1},
},)


def _initial_registry():
    return {"schema_version": 1, "revision": 1,
            "change_ref": None,
            "current_bindings": dict(CURRENT_MODEL_BINDINGS),
            "entries": [json.loads(json.dumps(MODEL_REGISTRY[0]))]}


def _validate_registry(value):
    if (not isinstance(value, dict)
            or set(value) != {"schema_version", "revision", "change_ref",
                              "current_bindings", "entries"}
            or type(value["schema_version"]) is not int or value["schema_version"] != 1
            or type(value["revision"]) is not int or value["revision"] < 1
            or not isinstance(value["entries"], list) or len(value["entries"]) != 1
            or not isinstance(value["current_bindings"], dict)
            or set(value["current_bindings"]) != MODEL_BINDINGS):
        raise SettingsIntegrityError("retained model registry is invalid")
    entry = value["entries"][0]
    if (not isinstance(entry, dict) or set(entry) != set(MODEL_REGISTRY[0])
            or entry.get("provider") != "gemini"
            or entry.get("model") != "gemini-3.6-flash"
            or entry.get("approval_status") not in ("pending", "approved")
            or not isinstance(entry.get("bindings"), dict)
            or set(entry["bindings"]) != MODEL_BINDINGS
            or entry.get("budget") != MODEL_REGISTRY[0]["budget"]
            or (entry["approval_status"] == "pending" and
                (entry.get("approval_ref") is not None or entry.get("review_evidence") is not None))
            or (entry["approval_status"] == "approved" and
                (not entry.get("approval_ref") or not isinstance(entry.get("review_evidence"), dict)))):
        raise SettingsIntegrityError("retained model registry entry is invalid")
    return value


class SettingsIntegrityError(RuntimeError):
    """Retained Settings are missing, corrupt or require explicit migration."""


class SettingsValidationError(ValueError):
    def __init__(self, fields):
        self.fields = fields
        super().__init__("invalid Settings fields")


class SettingsConflict(ValueError):
    """The supplied revision is no longer current."""


def assess_model(entry, current_bindings, runtime_bindings=None):
    """Assess trusted registry evidence against only model-relevant inputs.

    The Settings API has no approval-writing route. TP44 must supply reviewed
    evidence and a separately controlled registry transition before enablement.
    """
    runtime_bindings = current_bindings if runtime_bindings is None else runtime_bindings
    if (entry.get("provider") != "gemini" or entry.get("model") != "gemini-3.6-flash"
            or not isinstance(current_bindings, dict)
            or set(current_bindings) != MODEL_BINDINGS
            or not isinstance(runtime_bindings, dict)
            or set(runtime_bindings) != MODEL_BINDINGS):
        return {"status": "disabled", "reason": "unsupported_registry_entry"}
    evidence = entry.get("bindings")
    if not isinstance(evidence, dict) or set(evidence) != MODEL_BINDINGS:
        return {"status": "disabled", "reason": "incomplete_evidence"}
    if entry.get("approval_status") != "approved" or not entry.get("approval_ref"):
        return {"status": "disabled", "reason": "approval_pending"}
    if not isinstance(entry.get("review_evidence"), dict):
        return {"status": "disabled", "reason": "incomplete_evidence"}
    if any(not isinstance(evidence[key], str) or not evidence[key]
           for key in MODEL_BINDINGS):
        return {"status": "disabled", "reason": "incomplete_evidence"}
    if any(current_bindings[key] != evidence[key] or runtime_bindings[key] != evidence[key]
           for key in MODEL_BINDINGS):
        return {"status": "stale", "reason": "relevant_binding_changed"}
    return {"status": "approved", "reason": "current_reviewed_evidence"}


_VOICE_FIELD_ALIASES = {
    "voice_male": "studio_voice_male",
    "voice_female": "studio_voice_female",
}


def validate_snapshot(value, *, allow_homelab_models: bool = False):
    """Return a canonical snapshot (backfilling 5-key studio_voice defaults) or identify invalid fields."""
    if not isinstance(value, dict):
        raise SettingsValidationError({"config": "object_required"})
    normalized_input = dict(value)
    for alias_key, canonical_key in _VOICE_FIELD_ALIASES.items():
        if alias_key in normalized_input:
            alias_val = normalized_input.pop(alias_key)
            if canonical_key not in normalized_input or alias_val != normalized_input.get(canonical_key):
                normalized_input[canonical_key] = alias_val
    errors = {}
    for name in REQUIRED_FIELDS - normalized_input.keys():
        errors[name] = "required"
    for name in normalized_input.keys() - FIELDS:
        errors[name] = "unknown_field"
    merged = {**STUDIO_VOICE_DEFAULTS, **normalized_input}
    for voice_field, default_voice in STUDIO_VOICE_DEFAULTS.items():
        if merged.get(voice_field) is None:
            merged[voice_field] = default_voice
        cand_voice = merged.get(voice_field)
        if type(cand_voice) is not str or cand_voice not in STUDIO_VOICE_IDS:
            errors[voice_field] = "approved_studio_voice_required"
    retained = merged.get("max_episodes_retained")
    if type(retained) is not int or retained < 1 or retained > MAX_EPISODES_RETAINED_LIMIT:
        errors["max_episodes_retained"] = "positive_integer_required"
    cron = merged.get("cron_schedule")
    zone_id = merged.get("timezone_id")
    zone = None
    if not isinstance(zone_id, str) or not zone_id or len(zone_id) > 128:
        errors["timezone_id"] = "iana_zone_required"
    else:
        try:
            zone = ZoneInfo(zone_id)
        except (ZoneInfoNotFoundError, ValueError):
            errors["timezone_id"] = "available_iana_zone_required"
    if not isinstance(cron, str) or len(cron) > 128 or len(cron.split()) != 5:
        errors["cron_schedule"] = "five_field_cron_required"
    elif zone is not None:
        try:
            minute, hour, day, month, day_of_week = cron.split()
            cron_trigger_cls = _get_cron_trigger()
            cron_trigger_cls(minute=minute, hour=hour, day=day, month=month,
                             day_of_week=day_of_week, timezone=zone)
        except ValueError:
            errors["cron_schedule"] = "valid_cron_required"
    if allow_homelab_models:
        provider = merged.get("chat_provider")
        model = merged.get("chat_model")
        if provider not in HOMELAB_CHAT_MODELS:
            errors["chat_provider"] = "approved_provider_required"
        elif model not in HOMELAB_CHAT_MODELS[provider]:
            errors["chat_model"] = "named_initial_model_required"
    else:
        if merged.get("chat_provider") != "gemini":
            errors["chat_provider"] = "approved_provider_required"
        if merged.get("chat_model") != "gemini-3.6-flash":
            errors["chat_model"] = "named_initial_model_required"
    if errors:
        raise SettingsValidationError(errors)
    return {key: merged[key] for key in sorted(FIELDS)}


def _decode(raw, *, allow_homelab_models: bool = False):
    try:
        value = json.loads(raw)
        if (not isinstance(value, dict) or set(value) != {"schema_version", "config", "registry"}
                or type(value["schema_version"]) is not int or value["schema_version"] != 2):
            raise ValueError("unsupported Settings snapshot")
        raw_cfg = value["config"]
        if isinstance(raw_cfg, dict):
            raw_cfg = {**STUDIO_VOICE_DEFAULTS, **raw_cfg}
        return (
            validate_snapshot(raw_cfg, allow_homelab_models=allow_homelab_models),
            _validate_registry(value["registry"]),
        )
    except (TypeError, ValueError, SettingsValidationError) as exc:
        raise SettingsIntegrityError("retained Settings snapshot is unreadable") from exc


def _validate_legacy_config(path, zone_id):
    """Check historical control bytes before an explicit conversion."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise SettingsIntegrityError("legacy configuration is unreadable")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        allowed = {"max_episodes_retained", "chapters_per_episode",
                   "gemini_model", "cron_schedule"}
        if not isinstance(data, dict) or not set(data) <= allowed:
            raise ValueError("legacy configuration shape")
        for name in ("max_episodes_retained", "chapters_per_episode"):
            if name in data and (type(data[name]) is not int or data[name] < 1):
                raise ValueError("legacy integer")
        if "max_episodes_retained" in data and data["max_episodes_retained"] > MAX_EPISODES_RETAINED_LIMIT:
            raise ValueError("legacy integer")
        if "gemini_model" in data and (not isinstance(data["gemini_model"], str)
                                       or not data["gemini_model"]):
            raise ValueError("legacy model")
        if "cron_schedule" in data:
            cron = data["cron_schedule"]
            if not isinstance(cron, str):
                raise ValueError("legacy cron")
            parts = cron.split()
            if len(parts) != 5:
                raise ValueError("legacy cron")
            cron_trigger_cls = _get_cron_trigger()
            cron_trigger_cls(minute=parts[0], hour=parts[1], day=parts[2],
                             month=parts[3], day_of_week=parts[4], timezone=ZoneInfo(zone_id))
    except (OSError, UnicodeError, ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise SettingsIntegrityError("legacy configuration is invalid") from exc


def _has_retained_data(root):
    """Treat any unknown nonempty sibling as retained, never as a fresh install."""
    if not root.exists():
        return False
    for path in root.iterdir():
        if path.name == "state":
            continue
        if path.is_symlink() or not path.is_dir() or any(path.iterdir()):
            return True
    return False


class SettingsService:
    _decode = staticmethod(_decode)

    @staticmethod
    def fresh_defaults():
        """Only the two owner-approved new-install defaults."""
        return {"max_episodes_retained": 14, "timezone_id": "Asia/Singapore"}

    def __init__(self, storage_root):
        self.root = Path(storage_root)
        # TP02/TP28 publication, lifecycle and required audit share this root.
        self.store_root = self.root / "state"

    def initialization_kind(self):
        """Classify an absent Settings row without guessing through corruption."""
        retained_files = _has_retained_data(self.root)
        if not self.store_root.exists():
            return "migrate" if retained_files else "fresh"
        try:
            with StateStore.open(self.store_root) as store:
                if store.read_control("settings_public", CONTROL_KEY) is not None:
                    return "blocked"
                return "migrate" if retained_files or store.has_retained_records() else "fresh"
        except StoreIntegrityError:
            return "blocked"

    def _open(self):
        if not self.store_root.exists():
            if _has_retained_data(self.root):
                raise SettingsIntegrityError("retained Settings require explicit migration")
            raise SettingsIntegrityError("Settings require explicit fresh initialization")
        try:
            return StateStore.open(self.store_root)
        except StoreIntegrityError as exc:
            raise SettingsIntegrityError("retained Settings store is unavailable") from exc

    def read(self, *, environ=None):
        try:
            with self._open() as store:
                row = store.read_settings_control_verified(CONTROL_KEY)
                provider_rows = store.read_provider_credentials()
        except StoreIntegrityError as exc:
            raise SettingsIntegrityError("retained Settings audit is unavailable") from exc
        if row is None:
            raise SettingsIntegrityError("Settings require explicit initialization or migration")
        revision, raw = row
        if type(revision) is not int or revision < 1:
            raise SettingsIntegrityError("retained Settings revision is invalid")
        homelab_enabled = _homelab_opt_in_enabled(environ)
        config, registry = _decode(raw, allow_homelab_models=homelab_enabled)
        return self._present(
            revision, config, registry, provider_rows=provider_rows, environ=environ
        )

    @staticmethod
    def _present_credentials(provider_rows=None, *, environ=None):
        env = os.environ if environ is None else environ
        rows = provider_rows or {}
        credentials = {}
        for provider in ("gemini", "openrouter"):
            variable = PROVIDER_ENV_VARS[provider]
            env_present = bool((env.get(variable, "") or "").strip())
            row = rows.get(provider)
            if row is None:
                keygate_cred = _resolve_keygate_credential(provider, env, rev_tag="implicit")
                if keygate_cred is not None:
                    entry = {
                        "source": keygate_cred.source,
                        "status": keygate_cred.status,
                        "keygate_managed": True,
                        "configured": bool(keygate_cred.available),
                        "keygate_url": keygate_cred.endpoint_override,
                        "credential_revision": keygate_cred.credential_revision,
                    }
                    if keygate_cred.reason is not None:
                        entry["reason"] = keygate_cred.reason
                    credentials[provider] = entry
                    continue
                credentials[provider] = {
                    "source": "environment" if env_present else "unconfigured",
                    "status": "present_unverified" if env_present else "missing",
                }
                continue
            source = row["source"]
            rev = row["credential_revision"]
            if source == "disabled":
                credentials[provider] = {
                    "source": "disabled",
                    "status": "disabled",
                    "credential_revision": f"{provider}:disabled:rev-{rev}",
                }
            elif source == "environment":
                keygate_cred = _resolve_keygate_credential(provider, env, rev_tag=f"rev-{rev}")
                if keygate_cred is not None:
                    entry = {
                        "source": keygate_cred.source,
                        "status": keygate_cred.status,
                        "keygate_managed": True,
                        "configured": bool(keygate_cred.available),
                        "keygate_url": keygate_cred.endpoint_override,
                        "credential_revision": keygate_cred.credential_revision,
                    }
                    if keygate_cred.reason is not None:
                        entry["reason"] = keygate_cred.reason
                    credentials[provider] = entry
                    continue
                credentials[provider] = {
                    "source": "environment",
                    "status": "present_unverified" if env_present else "missing",
                    "credential_revision": f"{provider}:environment:rev-{rev}",
                }
            elif source == "managed":
                try:
                    decrypt_stored_provider_credential(row, environ=env)
                except (ProviderKeyError, ProviderKeyCryptoError) as exc:
                    credentials[provider] = {
                        "source": "unreadable",
                        "status": "unreadable",
                        "credential_revision": f"{provider}:unreadable:rev-{rev}",
                        "key_version": row["key_version"],
                        "reason": exc.reason,
                    }
                else:
                    credentials[provider] = {
                        "source": "managed",
                        "status": "configured",
                        "credential_revision": f"{provider}:managed:rev-{rev}",
                        "key_version": row["key_version"],
                    }
            else:
                credentials[provider] = {
                    "source": "unreadable",
                    "status": "unreadable",
                    "credential_revision": f"{provider}:unreadable:rev-{rev}",
                    "reason": "unknown_provider_source",
                }
        return credentials

    @staticmethod
    def _present(revision, config, retained_registry, *, provider_rows=None, environ=None):
        credentials = SettingsService._present_credentials(provider_rows, environ=environ)
        runtime_bindings, has_runtime_override = _load_runtime_bindings_override(environ)
        registry = []
        for entry in retained_registry["entries"]:
            result = assess_model(entry, retained_registry["current_bindings"],
                                  runtime_bindings)
            registry.append({"provider": entry["provider"], "model": entry["model"],
                             "evaluation_reference": entry["evaluation_reference"],
                             "approval_status": entry["approval_status"],
                             "approval_ref": entry["approval_ref"],
                             "review_evidence": entry["review_evidence"],
                             "evidence_bindings": dict(entry["bindings"]),
                             "current_bindings": dict(retained_registry["current_bindings"]),
                             "runtime_bindings": dict(runtime_bindings),
                             "budget": dict(entry["budget"]), **result})
        selected = registry[0]
        selected_cred = credentials.get(config.get("chat_provider"))
        has_cred = isinstance(selected_cred, dict) and selected_cred.get("status") in (
            "configured",
            "present_unverified",
        )
        homelab_chat_enabled = _homelab_opt_in_enabled(environ)
        if homelab_chat_enabled:
            curated_registry = []
            for prov, models in HOMELAB_CHAT_MODELS.items():
                for model_id in models:
                    curated_registry.append({
                        "provider": prov,
                        "model": model_id,
                        "evaluation_reference": "homelab opt-in (unreviewed)",
                        "approval_status": "homelab_opt_in",
                        "approval_ref": None,
                        "review_evidence": None,
                        "status": "active",
                        "reason": "homelab_opt_in",
                        "budget": dict(selected["budget"]),
                    })
            return {
                "revision": revision,
                "config": config,
                "available_studio_voices": [dict(v) for v in STUDIO_PREBUILT_VOICES],
                "keygate_managed": is_provider_keygate_managed(environ=environ),
                "registry_revision": retained_registry["revision"],
                "registry_change_ref": retained_registry["change_ref"],
                "model_registry": curated_registry,
                "selected_model_status": "active",
                "approved_chat_available": has_cred,
                "homelab_chat_enabled": True,
                "homelab_chat_models": {p: list(m) for p, m in HOMELAB_CHAT_MODELS.items()},
                "legacy_chat_route_status": "homelab_opt_in",
                "provider_credentials": credentials,
                "application_status": {
                    "storage": "committed",
                    "chat": "ready" if has_cred else "blocked_pending_provider_key",
                    "schedule": "committed_pending_scheduler_observation",
                    "retention": "pending_next_tp26_cleanup",
                },
            }
        approved_chat = (has_runtime_override and selected["status"] == "approved" and has_cred)
        return {
            "revision": revision,
            "config": config,
            "available_studio_voices": [dict(v) for v in STUDIO_PREBUILT_VOICES],
            "keygate_managed": is_provider_keygate_managed(environ=environ),
            "registry_revision": retained_registry["revision"],
            "registry_change_ref": retained_registry["change_ref"],
            "model_registry": registry,
            "selected_model_status": selected["status"],
            "approved_chat_available": approved_chat,
            "legacy_chat_route_status": "unconverted_unapproved",
            "provider_credentials": credentials,
            "application_status": {
                "storage": "committed",
                "chat": "ready" if approved_chat else "blocked_pending_model_and_adapter_gate",
                "schedule": "committed_pending_scheduler_observation",
                "retention": "pending_next_tp26_cleanup",
            },
        }

    def save(self, snapshot, *, expected_revision, initialization=None, environ=None):
        homelab_enabled = _homelab_opt_in_enabled(environ)
        config = validate_snapshot(snapshot, allow_homelab_models=homelab_enabled)
        if type(expected_revision) is not int or expected_revision < 0:
            raise SettingsValidationError({"expected_revision": "nonnegative_integer_required"})
        if initialization not in (None, "fresh", "migrate"):
            raise SettingsValidationError({"initialization": "unknown_disposition"})
        if not self.store_root.exists():
            if expected_revision != 0 or initialization is None:
                raise SettingsIntegrityError("Settings require explicit initialization or migration")
            has_legacy = (self.root / "config.json").exists()
            has_retained = _has_retained_data(self.root)
            if initialization == "fresh" and (has_legacy or has_retained):
                raise SettingsIntegrityError("retained data requires explicit migration")
            if initialization == "migrate" and not (has_legacy or has_retained):
                raise SettingsIntegrityError("no retained Settings to migrate")
            if initialization == "migrate" and has_legacy:
                _validate_legacy_config(self.root / "config.json", config["timezone_id"])
            try:
                StateStore.create(self.store_root).close()
            except StoreIntegrityError as exc:
                raise SettingsIntegrityError("could not initialize Settings store") from exc
        with self._open() as store:
            try:
                old = store.read_settings_control_verified(CONTROL_KEY)
            except StoreIntegrityError as exc:
                raise SettingsIntegrityError("retained Settings audit is unavailable") from exc
            if old is None:
                if expected_revision != 0 or initialization is None:
                    raise SettingsIntegrityError("Settings require explicit initialization or migration")
                has_legacy = (self.root / "config.json").exists()
                has_retained = _has_retained_data(self.root) or store.has_retained_records()
                if initialization == "fresh" and (has_legacy or has_retained):
                    raise SettingsIntegrityError("retained data requires explicit migration")
                if initialization == "migrate" and not (has_legacy or has_retained):
                    raise SettingsIntegrityError("no retained Settings to migrate")
                if initialization == "migrate" and has_legacy:
                    _validate_legacy_config(self.root / "config.json", config["timezone_id"])
                registry = _initial_registry()
            else:
                _, registry = _decode(old[1], allow_homelab_models=homelab_enabled)
                if initialization is not None:
                    raise SettingsConflict("already initialized")
                if old[0] != expected_revision:
                    raise SettingsConflict("stale Settings revision")
            return self._commit(store, config, registry, expected_revision, environ=environ)

    def _commit(self, store, config, registry, expected_revision, *, environ=None):
        from src.run_coordinator import capture_zone_rules

        try:
            rules = capture_zone_rules(config["timezone_id"])
        except ValueError as exc:
            raise SettingsValidationError({"timezone_id": "rule_bytes_unavailable"}) from exc
        encoded = json.dumps({"schema_version": 2, "config": config,
                              "registry": registry},
                             sort_keys=True, separators=(",", ":")).encode()
        event = OperationEvent.build(
            "settings", f"settings-revision-{expected_revision + 1}", "result",
            {"control_key": CONTROL_KEY, "control_revision": expected_revision + 1,
             "evidence_digest": hashlib.sha256(encoded).hexdigest(),
             "outcome": "committed"}, component="settings")
        provider_rows = store.read_provider_credentials()
        result = self._present(
            expected_revision + 1, config, registry,
            provider_rows=provider_rows, environ=environ
        )
        try:
            store.write_control_audited("settings_public", CONTROL_KEY,
                                        expected_revision, encoded, event,
                                        schedule={"cron": config["cron_schedule"],
                                                  "timezone_id": rules.zone_id,
                                                  "rule_bytes": rules.data,
                                                  "rule_sha256": rules.sha256,
                                                  "rule_provider": rules.provider})
        except ValueError as exc:
            if "stale control revision" in str(exc):
                raise SettingsConflict("stale Settings revision") from exc
            raise
        return result

    def record_model_approval(self, review, *, expected_revision, environ=None):
        """Persist a revision-bound TP44 review result; no public API or call enablement.

        TP44 must verify the referenced real-article, provider, cost and PI
        evidence before invoking this internal transition.
        """
        required = {"decision", "approval_ref", "approval_event", "reviewed_settings_revision",
                    "bindings", "real_article_pass_ref", "price_pass_ref",
                    "capability_pass_ref", "adapter_pass_ref", "budget_pass_ref",
                    "grounding_pass_ref", "citation_pass_ref", "pi_pass_ref"}
        gate_names = {"real_article_pass_ref", "price_pass_ref", "capability_pass_ref",
                      "adapter_pass_ref", "budget_pass_ref", "grounding_pass_ref",
                      "citation_pass_ref", "pi_pass_ref"}

        def valid_digest(value):
            return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None

        def valid_safe_str(value, *, max_len=256):
            return (
                type(value) is str
                and len(value) <= max_len
                and bool(value.strip())
                and not _has_unsafe_binding_chars(value)
            )

        def valid_gate(value):
            return (type(value) is dict
                    and all(type(k) is str for k in value)
                    and set(value) == {"verdict", "artifact_sha256", "reference"}
                    and type(value["verdict"]) is str and value["verdict"] == "PASS"
                    and valid_digest(value["artifact_sha256"])
                    and valid_safe_str(value["reference"]))

        env = os.environ if environ is None else environ
        raw_json_env = env.get(RUNTIME_BINDINGS_JSON_ENV_VAR, "")
        raw_file_env = env.get(RUNTIME_BINDINGS_FILE_ENV_VAR, "")
        override_requested = (
            (raw_json_env is not None and (type(raw_json_env) is not str or bool(raw_json_env.strip())))
            or (raw_file_env is not None and (type(raw_file_env) is not str or bool(raw_file_env.strip())))
        )
        runtime_bindings, has_override = _load_runtime_bindings_override(env)
        if override_requested and not has_override:
            raise SettingsValidationError({"model_review": "invalid_runtime_bindings_override"})
        expected_bindings = runtime_bindings if has_override else CURRENT_MODEL_BINDINGS
        approval = review.get("approval_event") if type(review) is dict else None
        bindings = review.get("bindings") if type(review) is dict else None
        if (type(review) is not dict
                or not all(type(k) is str for k in review)
                or set(review) != required
                or type(review.get("decision")) is not str
                or review.get("decision") != "approved"
                or type(review.get("reviewed_settings_revision")) is not int
                or review["reviewed_settings_revision"] != expected_revision
                or not valid_safe_str(review.get("approval_ref"))
                or type(approval) is not dict
                or not all(type(k) is str for k in approval)
                or set(approval) != {"review_stage", "verdict", "reviewed_settings_revision",
                                     "approval_ref", "report_sha256"}
                or type(approval["review_stage"]) is not str or approval["review_stage"] != "TP44"
                or type(approval["verdict"]) is not str or approval["verdict"] != "PASS"
                or type(approval["reviewed_settings_revision"]) is not int
                or approval["reviewed_settings_revision"] != expected_revision
                or not valid_safe_str(approval["approval_ref"])
                or approval["approval_ref"].strip() != review["approval_ref"].strip()
                or not valid_digest(approval["report_sha256"])
                or any(not valid_gate(review.get(key)) for key in gate_names)
                or type(bindings) is not dict
                or not all(type(k) is str for k in bindings)
                or set(bindings) != MODEL_BINDINGS
                or any(not valid_safe_str(value) for value in bindings.values())):
            raise SettingsValidationError({"model_review": "complete_current_review_required"})
        canonical_approval_ref = review["approval_ref"].strip()
        canonical_bindings = {key: value.strip() for key, value in bindings.items()}
        if canonical_bindings != expected_bindings:
            raise SettingsValidationError({"model_review": "complete_current_review_required"})
        canonical_approval_event = {
            **approval,
            "approval_ref": canonical_approval_ref,
        }
        canonical_review_evidence = {
            "approval_ref": canonical_approval_ref,
            "approval_event": canonical_approval_event,
            "reviewed_settings_revision": review["reviewed_settings_revision"],
            **{
                key: {
                    "verdict": review[key]["verdict"],
                    "artifact_sha256": review[key]["artifact_sha256"],
                    "reference": review[key]["reference"].strip(),
                }
                for key in gate_names
            },
        }
        with self._open() as store:
            try:
                old = store.read_settings_control_verified(CONTROL_KEY)
            except StoreIntegrityError as exc:
                raise SettingsIntegrityError("retained Settings audit is unavailable") from exc
            if old is None:
                raise SettingsIntegrityError("Settings require explicit initialization")
            if old[0] != expected_revision:
                raise SettingsConflict("stale Settings revision")
            config, registry = _decode(old[1])
            if registry["entries"][0]["approval_status"] != "pending":
                raise SettingsConflict("model review transition already recorded")
            registry["revision"] += 1
            registry["change_ref"] = canonical_approval_ref
            registry["current_bindings"] = dict(canonical_bindings)
            registry["entries"][0]["bindings"] = dict(canonical_bindings)
            registry["entries"][0]["approval_status"] = "approved"
            registry["entries"][0]["approval_ref"] = canonical_approval_ref
            registry["entries"][0]["review_evidence"] = canonical_review_evidence
            return self._commit(store, config, registry, expected_revision, environ=env)

    def record_model_binding_change(self, binding, value, *, reason_ref, expected_revision):
        """Record a relevant provider/model evidence change and stale its approval."""
        if (type(binding) is not str or binding not in MODEL_BINDINGS
                or type(value) is not str or len(value) > 256 or not value.strip()
                or _has_unsafe_binding_chars(value)
                or type(reason_ref) is not str or len(reason_ref) > 256 or not reason_ref.strip()
                or _has_unsafe_binding_chars(reason_ref)):
            raise SettingsValidationError({"model_binding": "revision_and_reason_required"})
        clean_value = value.strip()
        clean_reason_ref = reason_ref.strip()
        with self._open() as store:
            try:
                old = store.read_settings_control_verified(CONTROL_KEY)
            except StoreIntegrityError as exc:
                raise SettingsIntegrityError("retained Settings audit is unavailable") from exc
            if old is None:
                raise SettingsIntegrityError("Settings require explicit initialization")
            if old[0] != expected_revision:
                raise SettingsConflict("stale Settings revision")
            config, registry = _decode(old[1])
            existing = registry["current_bindings"][binding]
            if type(existing) is str and existing.strip() == clean_value:
                raise SettingsConflict("model binding is unchanged")
            registry["revision"] += 1
            registry["change_ref"] = clean_reason_ref
            registry["current_bindings"][binding] = clean_value
            return self._commit(store, config, registry, expected_revision)

    @staticmethod
    def _before_rotation_commit():
        """No-op test seam immediately before key rotation commit."""

    @staticmethod
    def _validate_provider_and_revision(provider, expected_revision):
        errors = {}
        if type(provider) is not str or provider not in ALLOWED_PROVIDERS:
            errors["provider"] = "unsupported_provider"
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            errors["expected_revision"] = "nonnegative_integer_required"
        if errors:
            raise SettingsValidationError(errors)

    def set_managed_provider_key(
        self, provider, api_key, *, expected_revision=None, environ=None
    ):
        """Encrypt and atomically commit a managed provider API key without readback."""
        self._validate_provider_and_revision(provider, expected_revision)
        try:
            cleaned_key = validate_provider_api_key(api_key)
        except ValueError as exc:
            raise SettingsValidationError({"api_key": "valid_api_key_required"}) from exc

        env = os.environ if environ is None else environ
        enc_key = load_provider_encryption_key(env)
        if type(env.get(PROVIDER_KEY_NEXT_ENV_VAR, "")) is str and env.get(PROVIDER_KEY_NEXT_ENV_VAR, "").strip():
            raise SettingsConflict(
                "provider key rotation is staged; complete or clear staged rotation before saving a managed key"
            )
        raw_kv = env.get(PROVIDER_KEY_VERSION_ENV_VAR, "")
        explicit_kv = None
        if type(raw_kv) is str and raw_kv.strip():
            try:
                explicit_kv = validate_key_version(raw_kv.strip())
            except ValueError as exc:
                raise ProviderKeyError(
                    "invalid provider key version", reason="invalid_protection_key"
                ) from exc

        def _decrypts_with_active_key(row):
            envelope_obj = parse_provider_envelope_json(row["envelope_json"])
            rec = provider_record_id(row["provider"], row["credential_revision"])
            decrypt_provider_key(
                envelope_obj,
                key=enc_key,
                provider=row["provider"],
                record_id=rec,
                key_version=row["key_version"],
            )

        with self._open() as store:
            rows = store.read_provider_credentials()
            existing = rows.get(provider)
            actual_rev = existing["credential_revision"] if existing else 0
            if expected_revision is not None and actual_rev != expected_revision:
                raise SettingsConflict("stale provider credential revision")

            active_kv = None
            for row in rows.values():
                if row["source"] != "managed":
                    continue
                if row["provider"] != provider:
                    try:
                        _decrypts_with_active_key(row)
                    except (ProviderKeyError, ProviderKeyCryptoError) as exc:
                        raise SettingsConflict(
                            "existing managed provider key uses a different or unreadable protection key"
                        ) from exc
                    if active_kv is None:
                        active_kv = row["key_version"]
                elif active_kv is None:
                    try:
                        _decrypts_with_active_key(row)
                    except (ProviderKeyError, ProviderKeyCryptoError):
                        pass
                    else:
                        active_kv = row["key_version"]

            key_version = explicit_kv if explicit_kv is not None else active_kv
            if key_version is None:
                existing_kvs = [
                    row["key_version"] for row in rows.values() if row.get("key_version")
                ]
                key_version = (
                    "kv-1"
                    if "kv-1" not in existing_kvs
                    else next_key_version_label(existing_kvs, environ=env)
                )

            new_rev = actual_rev + 1
            rec_id = provider_record_id(provider, new_rev)
            envelope = encrypt_provider_key(
                cleaned_key,
                key=enc_key,
                provider=provider,
                record_id=rec_id,
                key_version=key_version,
            )
            envelope_json = json.dumps(
                envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            )
            digest = StateStore.provider_credential_digest(
                provider, "managed", new_rev, key_version, envelope_json
            )
            event = OperationEvent.build(
                "settings",
                f"provider-source-{provider}-rev-{new_rev}",
                "result",
                {
                    "control_key": "provider_source",
                    "control_revision": new_rev,
                    "evidence_digest": digest,
                    "outcome": "committed",
                    "reason": "provider_managed",
                },
                component="settings",
            )
            try:
                store.write_provider_credential_audited(
                    provider,
                    "managed",
                    actual_rev,
                    key_version=key_version,
                    envelope_json=envelope_json,
                    event=event,
                )
            except ValueError as exc:
                if "stale provider credential revision" in str(exc):
                    raise SettingsConflict("stale provider credential revision") from exc
                raise
            creds = self._present_credentials(
                store.read_provider_credentials(), environ=env
            )
            return {
                "status": "committed",
                "provider": provider,
                "credential": creds[provider],
                "provider_credentials": creds,
            }

    def remove_provider_key(self, provider, *, expected_revision=None, environ=None):
        """Write a durable disabled tombstone that blocks silent env fallback."""
        self._validate_provider_and_revision(provider, expected_revision)
        env = os.environ if environ is None else environ
        with self._open() as store:
            rows = store.read_provider_credentials()
            existing = rows.get(provider)
            actual_rev = existing["credential_revision"] if existing else 0
            if expected_revision is not None and actual_rev != expected_revision:
                raise SettingsConflict("stale provider credential revision")
            new_rev = actual_rev + 1
            digest = StateStore.provider_credential_digest(
                provider, "disabled", new_rev, None, None
            )
            event = OperationEvent.build(
                "settings",
                f"provider-source-{provider}-rev-{new_rev}",
                "result",
                {
                    "control_key": "provider_source",
                    "control_revision": new_rev,
                    "evidence_digest": digest,
                    "outcome": "disabled",
                    "reason": "provider_disabled",
                },
                component="settings",
            )
            try:
                store.write_provider_credential_audited(
                    provider,
                    "disabled",
                    actual_rev,
                    key_version=None,
                    envelope_json=None,
                    event=event,
                )
            except ValueError as exc:
                if "stale provider credential revision" in str(exc):
                    raise SettingsConflict("stale provider credential revision") from exc
                raise
            creds = self._present_credentials(
                store.read_provider_credentials(), environ=env
            )
            return {
                "status": "disabled",
                "provider": provider,
                "credential": creds[provider],
                "provider_credentials": creds,
            }

    def select_environment_provider_source(
        self, provider, *, expected_revision=None, environ=None
    ):
        """Explicitly switch a provider to an available environment or keygate source."""
        self._validate_provider_and_revision(provider, expected_revision)
        env = os.environ if environ is None else environ
        env_var = PROVIDER_ENV_VARS[provider]
        keygate_cred = _resolve_keygate_credential(provider, env, rev_tag="check")
        if keygate_cred is not None:
            if not keygate_cred.available:
                raise SettingsValidationError({"provider": "environment_key_unavailable"})
        elif not (env.get(env_var, "") or "").strip():
            raise SettingsValidationError({"provider": "environment_key_unavailable"})
        with self._open() as store:
            rows = store.read_provider_credentials()
            existing = rows.get(provider)
            actual_rev = existing["credential_revision"] if existing else 0
            if expected_revision is not None and actual_rev != expected_revision:
                raise SettingsConflict("stale provider credential revision")
            new_rev = actual_rev + 1
            digest = StateStore.provider_credential_digest(
                provider, "environment", new_rev, None, None
            )
            event = OperationEvent.build(
                "settings",
                f"provider-source-{provider}-rev-{new_rev}",
                "result",
                {
                    "control_key": "provider_source",
                    "control_revision": new_rev,
                    "evidence_digest": digest,
                    "outcome": "committed",
                    "reason": "provider_environment",
                },
                component="settings",
            )
            try:
                store.write_provider_credential_audited(
                    provider,
                    "environment",
                    actual_rev,
                    key_version=None,
                    envelope_json=None,
                    event=event,
                )
            except ValueError as exc:
                if "stale provider credential revision" in str(exc):
                    raise SettingsConflict("stale provider credential revision") from exc
                raise
            creds = self._present_credentials(
                store.read_provider_credentials(), environ=env
            )
            return {
                "status": "committed",
                "provider": provider,
                "credential": creds[provider],
                "provider_credentials": creds,
            }

    def rotate_provider_key_encryption_key(
        self,
        *,
        old_key=None,
        new_key=None,
        new_key_version=None,
        environ=None,
    ):
        """Stage, decrypt-verify, re-encrypt, and atomically commit key rotation."""
        env = os.environ if environ is None else environ
        active_key = (
            load_provider_encryption_key(env)
            if old_key is None
            else coerce_and_validate_key(old_key, env_name="old_key", environ=env)
        )
        next_key = (
            load_next_provider_encryption_key(env, current_key=active_key)
            if new_key is None
            else coerce_and_validate_key(new_key, env_name="new_key", environ=env)
        )
        if constant_time_equals(active_key, next_key):
            raise ProviderKeyError(
                "new protection key must be distinct from old key",
                reason="rotation_key_unchanged",
            )

        with self._open() as store:
            rows = store.read_provider_credentials()
            managed_rows = [row for row in rows.values() if row["source"] == "managed"]
            if not managed_rows:
                target_kv = None
                if new_key_version is not None:
                    try:
                        target_kv = validate_key_version(new_key_version)
                    except ValueError as exc:
                        raise SettingsValidationError(
                            {"new_key_version": "invalid_key_version"}
                        ) from exc
                return {
                    "status": "rotated",
                    "rotated_providers": [],
                    "key_version": target_kv,
                    "provider_credentials": self._present_credentials(rows, environ=env),
                }

            try:
                target_kv = next_key_version_label(
                    [row["key_version"] for row in managed_rows],
                    requested=new_key_version,
                    environ=env,
                )
            except ValueError as exc:
                raise SettingsValidationError(
                    {"new_key_version": "invalid_key_version"}
                ) from exc

            staged = stage_key_rotation(
                managed_rows,
                old_key=active_key,
                new_key=next_key,
                new_key_version=target_kv,
            )
            self._before_rotation_commit()
            batch_digest = StateStore.provider_rotation_digest(staged)
            max_rev = max(item["new_revision"] for item in staged)
            event = OperationEvent.build(
                "settings",
                f"provider-key-rotation-{batch_digest[:16]}",
                "result",
                {
                    "control_key": "provider_source",
                    "control_revision": max_rev,
                    "count": len(staged),
                    "evidence_digest": batch_digest,
                    "outcome": "committed",
                    "reason": "provider_key_rotated",
                },
                component="settings",
            )
            rotated = store.rotate_provider_key_envelopes_audited(staged, event)
            updated_rows = store.read_provider_credentials()
            if new_key is None:
                creds = self._present_credentials(updated_rows, environ=env)
            else:
                non_managed = {
                    p: r for p, r in updated_rows.items() if r["source"] != "managed"
                }
                creds = self._present_credentials(non_managed, environ=env)
                for item in staged:
                    prov = item["provider"]
                    creds[prov] = {
                        "source": "managed",
                        "status": "configured",
                        "credential_revision": f"{prov}:managed:rev-{item['new_revision']}",
                        "key_version": target_kv,
                    }
            return {
                "status": "rotated",
                "rotated_providers": rotated,
                "key_version": target_kv,
                "provider_credentials": creds,
            }

    def resolve_provider_credential(self, provider, *, environ=None):
        """Server-only resolution of effective provider credential for next request."""
        return resolve_effective_provider_credential(
            self.root, provider, environ=environ
        )


DEFAULT_LISTEN_HOST = "0.0.0.0"
DEFAULT_LISTEN_PORT = 8000
_ALLOWED_LISTEN_HOSTS = frozenset({"0.0.0.0", "127.0.0.1"})
DEFAULT_STORAGE_DIR = "/app/data"
DEFAULT_DATA_DIR = "techpulse_data"
_PORT_RE = re.compile(r"[1-9][0-9]{0,4}\Z")
_VOLUME_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\Z")
_FORBIDDEN_PATH_CHARS = frozenset("\x00\r\n\"'$`;&|:")
_FORBIDDEN_HOST_URL_CHARS = frozenset("\"'`$\\{}")
_ALLOWED_OPT_IN_VALUES = frozenset({"", "0", "1", "true", "false", "yes", "no"})

COMPOSE_SECRET_ENV_NAMES = (
    "API_SECRET_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
    "TECHPULSE_BOOTSTRAP_TOKEN",
    "TECHPULSE_MFA_ENCRYPTION_KEY",
    "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY",
)
_DISTINCT_SECRET_NAMES = (
    "API_SECRET_KEY",
    "TECHPULSE_BOOTSTRAP_TOKEN",
    "TECHPULSE_MFA_ENCRYPTION_KEY",
    "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY",
)
DEPLOYMENT_PROFILE_ENV_VAR = "TECHPULSE_DEPLOYMENT_PROFILE"
_ALLOWED_DEPLOYMENT_PROFILES = frozenset({"homelab", "public"})


def parse_deployment_profile(environ: Optional[Mapping[str, str]] = None) -> str:
    """Resolve deployment profile: 'homelab' (default) or 'public' (keygate mandatory)."""
    env = os.environ if environ is None else environ
    raw = env.get(DEPLOYMENT_PROFILE_ENV_VAR, "")
    if type(raw) is not str:
        raise ValueError("invalid_deployment_profile")
    cleaned = raw.strip().lower()
    if not cleaned:
        return "homelab"
    if cleaned not in _ALLOWED_DEPLOYMENT_PROFILES:
        raise ValueError("invalid_deployment_profile")
    return cleaned


COMPOSE_ENV_ALLOWLIST = (
    "TZ",
    "HOST_URL",
    "PORT",
    "TECHPULSE_LISTEN_HOST",
    "TECHPULSE_LISTEN_PORT",
    "TRUSTED_PROXIES",
    "TECHPULSE_PRIVATE_HTTP_OPT_IN",
    "TECHPULSE_AUTH_SECURITY_ACCEPTED",
    DEPLOYMENT_PROFILE_ENV_VAR,
    "TECHPULSE_HOMELAB_GENERAL_FETCH",
    "TECHPULSE_HOMELAB_WINDOW_DAYS",
    "TECHPULSE_TLDR_DISCOVERY",
    "TECHPULSE_STUDIO_VOICEOVER",
    "TECHPULSE_STUDIO_VOICE_MALE",
    "TECHPULSE_STUDIO_VOICE_FEMALE",
    "TECHPULSE_MFA_ENCRYPTION_KEY_FILE",
    "TECHPULSE_BOOTSTRAP_TOKEN_FILE",
    PROVIDER_KEY_NEXT_ENV_VAR,
    PROVIDER_KEY_VERSION_ENV_VAR,
    PROVIDER_KEY_VERSION_NEXT_ENV_VAR,
    "CRON_SCHEDULE",
    "STORAGE_DIR",
    *KEYGATE_ENV_NAMES,
    *KEYGATE_ALIAS_ENV_NAMES,
    *COMPOSE_SECRET_ENV_NAMES,
)


class DeploymentConfigError(ValueError):
    """Non-secret deployment, port, origin, storage, or key-separation validation failed."""

    def __init__(self, message: str, *, reason: str = "invalid_deployment_config"):
        self.reason = reason
        super().__init__(message)


@dataclass(frozen=True)
class DeploymentConfig:
    """Validated non-secret deployment snapshot for preflight and Compose rendering."""

    host_port: int
    listen_port: int
    host_url: str
    storage_dir: str
    data_dir: str
    transport_policy: TransportPolicy
    env_allowlist: Tuple[str, ...]
    secret_env_names: Tuple[str, ...]
    configured_secret_names: Tuple[str, ...]
    deployment_profile: str = "homelab"
    keygate_env: Tuple[Tuple[str, str], ...] = ()

    def __repr__(self) -> str:
        return (
            f"DeploymentConfig(host_port={self.host_port}, listen_port={self.listen_port}, "
            f"host_url={self.host_url!r}, storage_dir={self.storage_dir!r}, "
            f"data_dir={self.data_dir!r}, mode={self.transport_policy.mode!r}, "
            f"configured_secret_names={self.configured_secret_names!r})"
        )


def validate_listener_host(
    raw_value: object,
    *,
    env_name: str = "TECHPULSE_LISTEN_HOST",
    default: str = DEFAULT_LISTEN_HOST,
) -> str:
    """Strictly validate bind host as 0.0.0.0 or 127.0.0.1 without fallback on invalid values."""
    if raw_value is None or raw_value == "":
        return default
    if type(raw_value) is not str or raw_value not in _ALLOWED_LISTEN_HOSTS:
        raise DeploymentConfigError(
            f"{env_name} must be '0.0.0.0' or '127.0.0.1'",
            reason="invalid_listen_host",
        )
    return raw_value


def validate_listener_port(
    raw_value: object,
    *,
    env_name: str = "TECHPULSE_LISTEN_PORT",
    default: Optional[int] = DEFAULT_LISTEN_PORT,
) -> int:
    """Strictly parse a TCP port in 1..65535 without shell parsing or invalid fallback."""
    if raw_value is None or raw_value == "":
        if default is None:
            raise DeploymentConfigError(f"{env_name} is required", reason="missing_port")
        return default
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, str)):
        raise DeploymentConfigError(
            f"{env_name} must be a decimal integer in 1..65535",
            reason="invalid_port",
        )
    if isinstance(raw_value, int):
        port = raw_value
    else:
        if not _PORT_RE.fullmatch(raw_value):
            raise DeploymentConfigError(
                f"{env_name} must be a decimal integer in 1..65535",
                reason="invalid_port",
            )
        port = int(raw_value)
    if not (1 <= port <= 65535):
        raise DeploymentConfigError(
            f"{env_name} must be in 1..65535",
            reason="invalid_port",
        )
    return port


def _validate_safe_abs_path(raw_value: object, *, env_name: str, reason: str) -> str:
    if type(raw_value) is not str:
        raise DeploymentConfigError(f"{env_name} must be a string", reason=reason)
    if (
        not raw_value
        or raw_value != raw_value.strip()
        or any(ch in _FORBIDDEN_PATH_CHARS or ch.isspace() for ch in raw_value)
        or not raw_value.startswith("/")
        or raw_value.startswith("//")
    ):
        raise DeploymentConfigError(
            f"{env_name} must be a clean absolute path",
            reason=reason,
        )
    if ".." in raw_value.split("/"):
        raise DeploymentConfigError(
            f"{env_name} must not contain '..' path segments",
            reason=reason,
        )
    normalized = posixpath.normpath(raw_value)
    if not normalized.startswith("/") or normalized == "/":
        raise DeploymentConfigError(
            f"{env_name} must be a non-root absolute directory path",
            reason=reason,
        )
    return normalized


def validate_storage_dir(
    raw_value: object,
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> str:
    """Validate STORAGE_DIR (default /app/data) without allowing traversal or secret overlap."""
    if raw_value is None or raw_value == "":
        return DEFAULT_STORAGE_DIR
    normalized = _validate_safe_abs_path(
        raw_value, env_name="STORAGE_DIR", reason="invalid_storage_dir"
    )
    env = os.environ if environ is None else environ
    for secret_name in COMPOSE_SECRET_ENV_NAMES:
        secret_val = env.get(secret_name, "")
        if isinstance(secret_val, str) and secret_val.strip() and constant_time_equals(normalized, secret_val.strip()):
            raise DeploymentConfigError(
                "STORAGE_DIR must be distinct from secret values",
                reason="invalid_storage_dir",
            )
    return normalized


def resolve_runtime_storage_dir(
    environ: Optional[Mapping[str, str]] = None,
    *,
    default: str = DEFAULT_STORAGE_DIR,
) -> str:
    """Resolve runtime STORAGE_DIR, falling back cleanly when unset or empty."""
    env = os.environ if environ is None else environ
    raw = env.get("STORAGE_DIR")
    if raw is None or raw == "":
        return validate_storage_dir(default, environ=env)
    return validate_storage_dir(raw, environ=env)


def validate_data_dir(raw_value: object) -> str:
    """Validate TECHPULSE_DATA_DIR as either a safe named volume or absolute host path."""
    if raw_value is None or raw_value == "":
        return DEFAULT_DATA_DIR
    if type(raw_value) is not str or not raw_value or raw_value != raw_value.strip():
        raise DeploymentConfigError(
            "TECHPULSE_DATA_DIR must be a named volume or absolute path",
            reason="invalid_data_dir",
        )
    if any(ch in _FORBIDDEN_PATH_CHARS or ch.isspace() for ch in raw_value):
        raise DeploymentConfigError(
            "TECHPULSE_DATA_DIR contains forbidden characters",
            reason="invalid_data_dir",
        )
    if raw_value.startswith("/"):
        return _validate_safe_abs_path(
            raw_value, env_name="TECHPULSE_DATA_DIR", reason="invalid_data_dir"
        )
    if not _VOLUME_NAME_RE.fullmatch(raw_value) or ".." in raw_value:
        raise DeploymentConfigError(
            "TECHPULSE_DATA_DIR must be a valid Docker volume name or absolute host path",
            reason="invalid_data_dir",
        )
    return raw_value


def _validate_installation_secrets(env: Mapping[str, str]) -> Tuple[str, ...]:
    """Validate configured encryption keys and pairwise separation without exposing values."""
    configured: list[str] = []
    for name in COMPOSE_SECRET_ENV_NAMES:
        val = env.get(name, "")
        if isinstance(val, str) and val.strip():
            configured.append(name)

    raw_mfa = env.get("TECHPULSE_MFA_ENCRYPTION_KEY", "")
    raw_mfa_file = env.get(MFA_KEY_FILE_ENV_VAR, "")
    if (isinstance(raw_mfa, str) and raw_mfa.strip()) or (isinstance(raw_mfa_file, str) and raw_mfa_file.strip()):
        try:
            load_mfa_encryption_key(env)
        except MfaKeyError as exc:
            raise DeploymentConfigError(
                "TECHPULSE_MFA_ENCRYPTION_KEY is invalid",
                reason="invalid_encryption_key",
            ) from exc
        if isinstance(raw_mfa_file, str) and raw_mfa_file.strip() and MFA_KEY_FILE_ENV_VAR not in configured:
            configured.append(MFA_KEY_FILE_ENV_VAR)

    raw_boot_file = env.get(BOOTSTRAP_TOKEN_FILE_ENV_VAR, "")
    if isinstance(raw_boot_file, str) and raw_boot_file.strip():
        _tok, boot_err = resolve_bootstrap_token_from_env(env)
        if boot_err is not None:
            raise DeploymentConfigError(
                f"{BOOTSTRAP_TOKEN_FILE_ENV_VAR} is invalid",
                reason=boot_err,
            )
        if BOOTSTRAP_TOKEN_FILE_ENV_VAR not in configured:
            configured.append(BOOTSTRAP_TOKEN_FILE_ENV_VAR)

    raw_provider_key = env.get("TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY", "")
    if isinstance(raw_provider_key, str) and raw_provider_key.strip():
        try:
            load_provider_encryption_key(env)
        except ProviderKeyError as exc:
            raise DeploymentConfigError(
                f"TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY check failed ({exc.reason})",
                reason=exc.reason,
            ) from exc

    present_distinct = []
    for name in _DISTINCT_SECRET_NAMES:
        val = env.get(name, "")
        if isinstance(val, str) and val.strip():
            present_distinct.append((name, val.strip()))
    if isinstance(raw_mfa_file, str) and raw_mfa_file.strip():
        try:
            present_distinct.append((MFA_KEY_FILE_ENV_VAR, read_secret_file_strict(raw_mfa_file, env_name=MFA_KEY_FILE_ENV_VAR)))
        except ValueError:
            pass
    if isinstance(raw_boot_file, str) and raw_boot_file.strip():
        try:
            present_distinct.append((BOOTSTRAP_TOKEN_FILE_ENV_VAR, read_secret_file_strict(raw_boot_file, env_name=BOOTSTRAP_TOKEN_FILE_ENV_VAR)))
        except ValueError:
            pass
    for idx, (left_name, left_val) in enumerate(present_distinct):
        for right_name, right_val in present_distinct[idx + 1:]:
            if constant_time_equals(left_val, right_val):
                raise DeploymentConfigError(
                    f"{left_name} and {right_name} must be strictly distinct",
                    reason="key_separation_violation",
                )
    return tuple(configured)


def _check_host_url_chars(value: str) -> None:
    if any(
        ord(ch) < 0x20
        or ord(ch) == 0x7F
        or ch.isspace()
        or ch in _FORBIDDEN_HOST_URL_CHARS
        for ch in value
    ):
        raise DeploymentConfigError(
            "HOST_URL contains forbidden control, whitespace, quote, or interpolation characters",
            reason="host_url_invalid",
        )


def _validate_rfc_hostname(hostname: str) -> None:
    if not hostname or len(hostname) > 253:
        raise DeploymentConfigError("HOST_URL hostname is invalid", reason="host_url_invalid")
    try:
        ipaddress.ip_address(hostname)
        return
    except ValueError:
        pass
    if hostname.endswith("."):
        raise DeploymentConfigError("HOST_URL hostname must not end with '.'", reason="host_url_invalid")
    if any(not _HOST_LABEL_RE.fullmatch(label) for label in hostname.split(".")):
        raise DeploymentConfigError(
            "HOST_URL hostname contains non-RFC characters",
            reason="host_url_invalid",
        )


def _resolve_validated_transport_policy(env: Mapping[str, str]) -> TransportPolicy:
    raw_host = env.get("HOST_URL")
    if raw_host is not None:
        if type(raw_host) is not str:
            raise DeploymentConfigError("HOST_URL must be a string", reason="host_url_invalid")
        if raw_host != "":
            _check_host_url_chars(raw_host)
    policy = resolve_transport_policy(env)
    if not policy.allowed or not policy.configured_base_url:
        reason = policy.block_reason or "host_url_invalid"
        raise DeploymentConfigError(
            f"Configured HOST_URL is unavailable ({reason})",
            reason=reason,
        )
    _check_host_url_chars(policy.configured_base_url)
    parsed = urlparse(policy.configured_base_url)
    _validate_rfc_hostname(parsed.hostname or "")
    return policy


def resolve_configured_app_base(environ: Optional[Mapping[str, str]] = None) -> str:
    """Resolve the validated configured root HOST_URL without request-host fallback."""
    env = os.environ if environ is None else environ
    policy = _resolve_validated_transport_policy(env)
    return policy.configured_base_url


def validate_deployment_config(
    environ: Optional[Mapping[str, str]] = None,
) -> DeploymentConfig:
    """Validate all non-secret deployment inputs and key separation before Compose emission."""
    env = os.environ if environ is None else environ
    listen_port = validate_listener_port(
        env.get("TECHPULSE_LISTEN_PORT"),
        env_name="TECHPULSE_LISTEN_PORT",
        default=DEFAULT_LISTEN_PORT,
    )
    host_port = validate_listener_port(
        env.get("PORT"),
        env_name="PORT",
        default=DEFAULT_LISTEN_PORT,
    )
    raw_opt_in = env.get("TECHPULSE_PRIVATE_HTTP_OPT_IN", "")
    if (
        not isinstance(raw_opt_in, str)
        or any(ch in _FORBIDDEN_PATH_CHARS for ch in raw_opt_in)
        or raw_opt_in.strip().lower() not in _ALLOWED_OPT_IN_VALUES
    ):
        raise DeploymentConfigError(
            "TECHPULSE_PRIVATE_HTTP_OPT_IN must be a valid boolean flag (0/1/true/false)",
            reason="invalid_private_http_opt_in",
        )
    validate_listener_host(env.get("TECHPULSE_LISTEN_HOST"), env_name="TECHPULSE_LISTEN_HOST")
    try:
        deployment_profile = parse_deployment_profile(env)
    except ValueError as exc:
        raise DeploymentConfigError(
            "TECHPULSE_DEPLOYMENT_PROFILE must be 'homelab' or 'public'",
            reason="invalid_deployment_profile",
        ) from exc
    try:
        keygate_enabled = parse_keygate_enabled(env)
    except ValueError as exc:
        raise DeploymentConfigError(
            "TECHPULSE_LLM_KEYGATE_ENABLED must be 0, 1, true, or false",
            reason="invalid_keygate_flag",
        ) from exc
    if not keygate_enabled and is_provider_keygate_managed(environ=env):
        keygate_enabled = True
    any_keygate_url = False
    has_tok_path = False
    if keygate_enabled:
        raw_tok_path = get_configured_keygate_token_path(env)
        has_tok_path = isinstance(raw_tok_path, str) and bool(raw_tok_path.strip())
        if has_tok_path:
            try:
                caller_token = read_keygate_caller_token(raw_tok_path)
            except ValueError as exc:
                raise DeploymentConfigError(
                    f"{KEYGATE_CALLER_TOKEN_FILE_ENV_VAR} check failed ({exc})",
                    reason=str(exc),
                ) from exc
            for secret_name in COMPOSE_SECRET_ENV_NAMES:
                secret_val = env.get(secret_name, "")
                if (
                    isinstance(secret_val, str)
                    and secret_val.strip()
                    and constant_time_equals(caller_token, secret_val.strip())
                ):
                    raise DeploymentConfigError(
                        f"{KEYGATE_CALLER_TOKEN_FILE_ENV_VAR} must be distinct from {secret_name}",
                        reason="key_separation_violation",
                    )
        for provider, url_env_var in KEYGATE_PROVIDER_URL_ENV_VARS.items():
            raw_kg_url = get_configured_keygate_url(provider, env)
            raw_provider_key = env.get(PROVIDER_ENV_VARS[provider], "")
            has_raw_key = isinstance(raw_provider_key, str) and bool(raw_provider_key.strip())
            if raw_kg_url is None or raw_kg_url == "":
                if has_raw_key:
                    raise DeploymentConfigError(
                        f"{url_env_var} is required when keygate is enabled and {PROVIDER_ENV_VARS[provider]} is set",
                        reason="keygate_url_missing",
                    )
                continue
            any_keygate_url = True
            try:
                validate_keygate_url(raw_kg_url, provider=provider)
            except ValueError as exc:
                raise DeploymentConfigError(
                    f"{url_env_var} is invalid",
                    reason="invalid_keygate_url",
                ) from exc
            if has_raw_key:
                raise DeploymentConfigError(
                    f"{PROVIDER_ENV_VARS[provider]} must be blank when {url_env_var} is enabled in keygate mode",
                    reason="raw_key_forbidden_in_keygate_mode",
                )
        if any_keygate_url and not has_tok_path:
            raise DeploymentConfigError(
                f"{KEYGATE_CALLER_TOKEN_FILE_ENV_VAR} is required when a keygate URL is configured",
                reason="keygate_caller_token_required",
            )
    if deployment_profile == "public" and (
        not keygate_enabled or not any_keygate_url or not has_tok_path
    ):
        raise DeploymentConfigError(
            "llm-keygate is required on public deployments",
            reason="keygate_required_for_public_deployment",
        )
    if deployment_profile == "public" and not str(env.get("API_SECRET_KEY", "")).strip():
        raise DeploymentConfigError(
            "API_SECRET_KEY is required on public deployments",
            reason="api_secret_required_for_public_deployment",
        )
    policy = _resolve_validated_transport_policy(env)
    storage_dir = validate_storage_dir(env.get("STORAGE_DIR"), environ=env)
    data_dir = validate_data_dir(env.get("TECHPULSE_DATA_DIR"))
    configured_secrets = _validate_installation_secrets(env)
    keygate_env_items = tuple(
        (name, str(env[name]).strip())
        for name in KEYGATE_ENV_NAMES
        if isinstance(env.get(name), str) and str(env[name]).strip()
    ) if keygate_enabled else ()
    return DeploymentConfig(
        host_port=host_port,
        listen_port=listen_port,
        host_url=policy.configured_base_url,
        storage_dir=storage_dir,
        data_dir=data_dir,
        transport_policy=policy,
        env_allowlist=COMPOSE_ENV_ALLOWLIST,
        secret_env_names=COMPOSE_SECRET_ENV_NAMES,
        configured_secret_names=configured_secrets,
        deployment_profile=deployment_profile,
        keygate_env=keygate_env_items,
    )


def render_compose_model(config: DeploymentConfig) -> str:
    """Emit a deterministic, non-secret Docker Compose model from a validated DeploymentConfig."""
    if not isinstance(config, DeploymentConfig):
        raise TypeError("DeploymentConfig instance required")
    _check_host_url_chars(config.host_url)
    _validate_rfc_hostname(urlparse(config.host_url).hostname or "")
    trusted_proxies = ",".join(config.transport_policy.trusted_proxies)
    opt_in_flag = "1" if config.transport_policy.private_http_opt_in else "0"
    if config.deployment_profile not in _ALLOWED_DEPLOYMENT_PROFILES:
        raise DeploymentConfigError("invalid deployment profile", reason="invalid_deployment_profile")
    lines = [
        "services:",
        "  techpulse-os:",
        "    build: .",
        "    pull_policy: build",
        "    container_name: techpulse-os",
        "    restart: always",
        "    ports:",
        f'      - "{config.host_port}:{config.listen_port}"',
        "    environment:",
        "      - TZ=Asia/Singapore",
        f"      - HOST_URL={config.host_url}",
        f"      - PORT={config.host_port}",
        f"      - TECHPULSE_LISTEN_PORT={config.listen_port}",
        f"      - TRUSTED_PROXIES={trusted_proxies}",
        f"      - TECHPULSE_PRIVATE_HTTP_OPT_IN={opt_in_flag}",
        f"      - TECHPULSE_DEPLOYMENT_PROFILE={config.deployment_profile}",
        "      - CRON_SCHEDULE",
        f"      - STORAGE_DIR={config.storage_dir}",
    ]
    for kg_name, kg_value in config.keygate_env:
        if (
            kg_name not in KEYGATE_ENV_NAMES
            or any(
                ch in _FORBIDDEN_HOST_URL_CHARS
                or ord(ch) < 33
                or ord(ch) == 127
                or 0x80 <= ord(ch) <= 0x9F
                or ch in ("\u0085", "\u2028", "\u2029")
                or unicodedata.category(ch) == "Cf"
                for ch in kg_value
            )
        ):
            raise DeploymentConfigError("invalid keygate env value", reason="invalid_keygate_url")
        lines.append(f"      - {kg_name}={kg_value}")
    for secret_name in config.secret_env_names:
        lines.append(f"      - {secret_name}")
    lines.extend([
        "    volumes:",
        f"      - {config.data_dir}:{config.storage_dir}",
        "    logging:",
        '      driver: "json-file"',
        "      options:",
        '        max-size: "10m"',
        '        max-file: "3"',
    ])
    if not config.data_dir.startswith("/"):
        lines.extend([
            "",
            "volumes:",
            f"  {config.data_dir}:",
            "    driver: local",
        ])
    return "\n".join(lines) + "\n"


def run_listener_serve(
    environ: Optional[Mapping[str, str]] = None,
    *,
    runner=None,
) -> int:
    """Validate TECHPULSE_LISTEN_HOST and TECHPULSE_LISTEN_PORT and launch uvicorn programmatically."""
    env = os.environ if environ is None else environ
    listen_host = validate_listener_host(
        env.get("TECHPULSE_LISTEN_HOST"),
        env_name="TECHPULSE_LISTEN_HOST",
        default=DEFAULT_LISTEN_HOST,
    )
    listen_port = validate_listener_port(
        env.get("TECHPULSE_LISTEN_PORT"),
        env_name="TECHPULSE_LISTEN_PORT",
        default=DEFAULT_LISTEN_PORT,
    )
    if runner is None:
        import uvicorn
        runner = uvicorn.run
    runner("src.main:app", host=listen_host, port=listen_port, workers=1)
    return listen_port


def run_loopback_healthcheck(
    environ: Optional[Mapping[str, str]] = None,
    *,
    opener=None,
    timeout: float = 4.0,
) -> dict:
    """Validate only TECHPULSE_LISTEN_PORT and probe http://127.0.0.1:<listen_port>/healthz."""
    env = os.environ if environ is None else environ
    listen_port = validate_listener_port(
        env.get("TECHPULSE_LISTEN_PORT"),
        env_name="TECHPULSE_LISTEN_PORT",
        default=DEFAULT_LISTEN_PORT,
    )
    url = f"http://127.0.0.1:{listen_port}/healthz"
    req = urllib.request.Request(url, method="GET")
    open_fn = (
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        if opener is None
        else opener
    )
    try:
        with open_fn(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            raw_body = resp.read()
    except (http.client.HTTPException, urllib.error.URLError, OSError, ValueError) as exc:
        raise DeploymentConfigError(
            f"Loopback healthcheck failed on 127.0.0.1:{listen_port} ({type(exc).__name__})",
            reason="healthcheck_failed",
        ) from exc
    if status != 200:
        raise DeploymentConfigError(
            f"Loopback healthcheck returned HTTP {status}",
            reason="healthcheck_failed",
        )
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeploymentConfigError(
            "Loopback healthcheck returned invalid JSON",
            reason="healthcheck_failed",
        ) from exc
    if (
        not isinstance(payload, dict)
        or payload.get("status") != "healthy"
        or payload.get("service") != "techpulse-os"
    ):
        raise DeploymentConfigError(
            "Loopback healthcheck reported unhealthy state",
            reason="healthcheck_failed",
        )
    return payload


def run_init_auth(environ: Optional[Mapping[str, str]] = None) -> dict:
    """Initialize (in homelab mode) and inspect sole-admin auth bootstrap readiness without exposing secrets."""
    from src.auth.service import AdminAuthService, AuthIntegrityError

    env = os.environ if environ is None else environ
    storage_dir = resolve_runtime_storage_dir(env)
    svc = AdminAuthService(storage_dir)
    try:
        svc.ensure_homelab_bootstrap_ready(environ=env)
        bstate = svc.bootstrap_state(environ=env)
        mfa_ok = False
        try:
            load_mfa_encryption_key(env, storage_root=storage_dir, allow_auto_create=False)
            mfa_ok = True
        except MfaKeyError:
            mfa_ok = False
    except (AuthIntegrityError, MfaKeyError, OSError) as exc:
        raise DeploymentConfigError(
            f"Auth bootstrap status verification failed ({type(exc).__name__})",
            reason="auth_init_failed",
        ) from exc
    if bstate.marker_state == "corrupt":
        raise DeploymentConfigError(
            "Auth database state is corrupt",
            reason="auth_state_corrupt",
        )
    return {
        "status": "ok",
        "storage_dir": storage_dir,
        "bootstrap_state": bstate.to_public_dict(),
        "setup_open": bstate.setup_open,
        "account_present": bstate.account_present,
        "bootstrap_token_required": bstate.bootstrap_token_required,
        "mfa_encryption_key_ready": mfa_ok,
    }


def _cli_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.settings")
    parser.add_argument("command", choices=("preflight", "serve", "healthcheck", "init-auth"))
    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            config = validate_deployment_config(os.environ)
            sys.stdout.write(render_compose_model(config))
            if config.transport_policy.transport_warning:
                sys.stderr.write(config.transport_policy.transport_warning + "\n")
            return 0
        if args.command == "serve":
            run_listener_serve(os.environ)
            return 0
        if args.command == "healthcheck":
            run_loopback_healthcheck(os.environ)
            return 0
        if args.command == "init-auth":
            summary = run_init_auth(os.environ)
            sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
            return 0
    except DeploymentConfigError as exc:
        sys.stderr.write(f"Deployment {args.command} failed ({exc.reason}): {exc}\n")
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
