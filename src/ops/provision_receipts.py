"""Hardened operator CLI for provisioning TechPulse OS receipts and model approvals.

Subcommands:
  t57           Evaluate a human-frozen gold T57 case suite and write distinct
                chat (17-key) and/or generation (18-key) verifier-bound receipts.
                Note: --human-frozen-gold is an operator-attested provenance
                boundary unless paired with --cases-sha256 (still operator-supplied;
                no detached cryptographic signature verification is performed).
  tts-pin       Run an isolated edge-tts==7.4.2 probe and write a verified
                non-synthetic TTSPinEvaluationReceipt.
                Note: DEFAULT_WHEEL_SHA256 matches the DEPLOYMENT.md pin for
                edge-tts==7.4.2 (py3-none-any). Supply --wheel-file to hash the
                installed/downloaded wheel archive directly on disk; otherwise
                wheel_sha256 is checked against direct_url.json when present and
                otherwise treated as an operator/manifest-attested digest.
  approve-model Write a 0600 runtime model bindings file and commit a revision-bound
                TP44 model approval via SettingsService.
                Note: review_file gate references that are absolute paths and any
                supplied --report-file are hashed on disk against artifact_sha256
                and report_sha256 (fail-closed on missing or mismatched digests).
                Symbolic gate references and omitted --report-file remain
                operator-attested anchors.
  verify        Read-only verification of receipts, runtime bindings, and settings.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import importlib.metadata
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import secrets
import stat
import sys
import unicodedata
from typing import Any, Callable, Mapping

from src.audio_contracts import (
    AUDIO_CONTRACT_SCHEMA_VERSION,
    DEFAULT_APPROVED_TTS_LICENSES,
    TTSPinEvaluationReceipt,
    compute_tts_pin_receipt_digest,
    is_sha256_hex,
)
from src.chat import runtime as chat_runtime
from src.evidence_contracts import SourceUnit, source_unit_from_dict
from src.generation import runtime as gen_runtime
from src.generation.support_contracts import (
    CLAIM_TYPES,
    SUPPORT_VERDICTS,
    T57_CATEGORIES,
    CitationRef,
    ClaimUnit,
    T57Case,
    T57EvaluationReceipt,
)
from src.generation.support_validator import evaluate_t57_cases
from src.settings import (
    MAX_RUNTIME_BINDINGS_BYTES,
    MODEL_BINDINGS,
    RUNTIME_BINDINGS_FILE_ENV_VAR,
    RUNTIME_BINDINGS_JSON_ENV_VAR,
    SettingsService,
    _load_runtime_bindings_override,
)


DEFAULT_CHAT_T57_OUT = "/app/data/receipts/chat_t57_receipt.json"
DEFAULT_GEN_T57_OUT = "/app/data/receipts/generation_t57_receipt.json"
DEFAULT_TTS_PIN_OUT = "/app/data/receipts/tts_pin_receipt.json"
DEFAULT_WHEEL_SHA256 = "af0a696013273e8637d44fa3fc7b261d6a3f00f1a28de6994e053a34037b2953"
DEFAULT_LICENSE_SPDX = "LGPL-3.0-only"
DEFAULT_VOICE = "en-US-AndrewNeural"
DEFAULT_PROBE_TEXT = "TechPulse audio pin probe."
DEFAULT_STORAGE_DIR = "/app/data"
DEFAULT_BINDINGS_OUT = "/app/data/receipts/runtime_model_bindings.json"

MAX_CASES_FILE_BYTES = 2 * 1024 * 1024
MAX_REVIEW_FILE_BYTES = 64 * 1024
MAX_EVIDENCE_FILE_BYTES = 16 * 1024 * 1024
TTS_PROBE_TIMEOUT_SECONDS = 30.0

_LINE_BREAK_CONTROLS = frozenset({"\u0085", "\u2028", "\u2029"})
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_VOICE_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_APPROVAL_GATE_NAMES = frozenset({
    "real_article_pass_ref",
    "price_pass_ref",
    "capability_pass_ref",
    "adapter_pass_ref",
    "budget_pass_ref",
    "grounding_pass_ref",
    "citation_pass_ref",
    "pi_pass_ref",
})
_REVIEW_REQUIRED_KEYS = frozenset({
    "decision",
    "reviewed_settings_revision",
    "approval_ref",
    "approval_event",
    "bindings",
    *_APPROVAL_GATE_NAMES,
})
_APPROVAL_EVENT_KEYS = frozenset({
    "review_stage",
    "verdict",
    "reviewed_settings_revision",
    "approval_ref",
    "report_sha256",
})
_GATE_KEYS = frozenset({"verdict", "artifact_sha256", "reference"})
_CASE_REQUIRED_KEYS = frozenset({
    "case_id",
    "category",
    "expected_valid",
    "expected_verdict",
    "units",
    "claims",
    "output_sentences",
})
_CASE_OPTIONAL_KEYS = frozenset({"interpretation_claims", "uncertainty_claims"})
_CLAIM_REQUIRED_KEYS = frozenset({
    "claim_id",
    "claim_text",
    "claim_type",
    "citations",
    "caveat_block_ids",
    "publisher_attribution",
})
_CLAIM_OPTIONAL_KEYS = frozenset({"cross_article_relation", "target_article_ids"})
_CITATION_KEYS = frozenset({
    "article_id",
    "version_id",
    "passage_id",
    "start",
    "end",
    "quoted_span",
})


class ProvisionError(RuntimeError):
    """Fail-closed operator provisioning error carrying only a safe static code."""

    def __init__(self, code: str, *, extra: Mapping[str, Any] | None = None):
        self.code = code
        self.extra: dict[str, Any] = dict(extra) if extra else {}
        super().__init__(code)


ProbeRunner = Callable[[str, str], tuple[bool, float, str, int]]


def _emit_ok(payload: Mapping[str, Any]) -> None:
    out = {"ok": True, **payload}
    sys.stdout.write(json.dumps(out, sort_keys=True) + "\n")


def _emit_error(
    code: str,
    exc: BaseException | None = None,
    *,
    extra: Mapping[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {"ok": False, "error": code}
    if exc is not None:
        payload["exception_type"] = type(exc).__name__
    if extra:
        payload.update(extra)
    sys.stderr.write(json.dumps(payload, sort_keys=True) + "\n")


def _has_unsafe_unicode(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F or ch in _LINE_BREAK_CONTROLS:
            return True
        if unicodedata.category(ch) in ("Cf", "Co", "Cs"):
            return True
    return False


def _validate_safe_str(raw: object, code: str, *, max_len: int = 256) -> str:
    if type(raw) is not str:
        raise ProvisionError(code)
    if len(raw) > max_len or _has_unsafe_unicode(raw):
        raise ProvisionError(code)
    cleaned = raw.strip()
    if not cleaned:
        raise ProvisionError(code)
    return cleaned


def _validate_safe_abs_path(raw: object) -> Path:
    if type(raw) is not str:
        raise ProvisionError("invalid_path_type")
    if not raw or raw != raw.strip():
        raise ProvisionError("invalid_path")
    if "\x00" in raw or _has_unsafe_unicode(raw):
        raise ProvisionError("unsafe_path_chars")
    if not raw.startswith("/") or raw.startswith("//"):
        raise ProvisionError("path_not_absolute")
    if raw.endswith("/"):
        raise ProvisionError("invalid_path")
    segments = raw.split("/")
    if ".." in segments:
        raise ProvisionError("path_traversal")
    if "." in segments:
        raise ProvisionError("invalid_path")
    candidate = Path(raw)
    if not candidate.is_absolute() or ".." in candidate.parts or not candidate.name:
        raise ProvisionError("invalid_path")
    return candidate


def _no_duplicate_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if type(key) is not str:
            raise ProvisionError("invalid_json_key_type")
        if key in obj:
            raise ProvisionError("duplicate_json_key")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    raise ProvisionError("invalid_json_constant")


def _parse_strict_json(raw: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_pairs_hook,
            parse_constant=_reject_json_constant,
        )
    except ProvisionError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ProvisionError("invalid_json") from exc
    if type(parsed) is not dict:
        raise ProvisionError("json_object_required")
    return parsed


def _open_parent_dirfd(candidate: Path, *, create_missing: bool) -> int:
    """Open parent directory via step-by-step O_DIRECTORY|O_NOFOLLOW dir_fd traversal."""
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
    cur_fd = -1
    try:
        cur_fd = os.open(candidate.anchor, anchor_flags)
        root_st = os.fstat(cur_fd)
        if not stat.S_ISDIR(root_st.st_mode) or root_st.st_uid not in allowed_uids:
            raise ProvisionError("unsafe_parent_directory")
        for part in candidate.parts[1:-1]:
            if not part or part in (".", ".."):
                raise ProvisionError("invalid_path_segment")
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError as exc:
                if not create_missing:
                    raise ProvisionError("parent_directory_missing") from exc
                try:
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                os.fsync(cur_fd)
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
            pst = os.fstat(cur_fd)
            if not stat.S_ISDIR(pst.st_mode) or pst.st_uid not in allowed_uids:
                raise ProvisionError("unsafe_parent_directory")
            if (pst.st_mode & 0o022) != 0 and not (pst.st_mode & stat.S_ISVTX):
                raise ProvisionError("unsafe_parent_directory")
        result_fd = cur_fd
        cur_fd = -1
        return result_fd
    except ProvisionError:
        raise
    except OSError as exc:
        raise ProvisionError("parent_directory_open_failed") from exc
    finally:
        if cur_fd >= 0:
            try:
                os.close(cur_fd)
            except OSError:
                pass


def _stat_dirfd_optional(parent_fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ProvisionError("target_stat_failed") from exc


def _read_bounded_bytes_and_mode_dirfd(
    parent_fd: int,
    name: str,
    max_bytes: int,
) -> tuple[bytes, int]:
    """Read a regular, safe-mode, owner/root-owned file and its permission bits via dir_fd."""
    allowed_uids = (0, os.geteuid())
    leaf_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        ls = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError as exc:
        raise ProvisionError("file_stat_failed") from exc
    if stat.S_ISLNK(ls.st_mode) or not stat.S_ISREG(ls.st_mode):
        raise ProvisionError("target_not_regular_file")
    if ls.st_uid not in allowed_uids or (ls.st_mode & 0o022) != 0:
        raise ProvisionError("unsafe_file_permissions")
    if ls.st_size <= 0 or ls.st_size > max_bytes:
        raise ProvisionError("file_size_out_of_bounds")
    fd = -1
    try:
        fd = os.open(name, leaf_flags, dir_fd=parent_fd)
        fs = os.fstat(fd)
        if (fs.st_dev, fs.st_ino) != (ls.st_dev, ls.st_ino):
            raise ProvisionError("file_identity_changed")
        if not stat.S_ISREG(fs.st_mode):
            raise ProvisionError("target_not_regular_file")
        if fs.st_uid not in allowed_uids or (fs.st_mode & 0o022) != 0:
            raise ProvisionError("unsafe_file_permissions")
        if fs.st_size <= 0 or fs.st_size > max_bytes:
            raise ProvisionError("file_size_out_of_bounds")
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(16384, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total == 0 or total > max_bytes:
            raise ProvisionError("file_size_out_of_bounds")
        return b"".join(chunks), stat.S_IMODE(fs.st_mode)
    except ProvisionError:
        raise
    except OSError as exc:
        raise ProvisionError("file_read_failed") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_bounded_bytes_dirfd(parent_fd: int, name: str, max_bytes: int) -> bytes:
    """Read a regular, safe-mode, owner/root-owned file relative to a pinned dir_fd."""
    data, _mode = _read_bounded_bytes_and_mode_dirfd(parent_fd, name, max_bytes)
    return data


def _read_bounded_bytes_path(path: Path, max_bytes: int) -> bytes:
    parent_fd = _open_parent_dirfd(path, create_missing=False)
    try:
        return _read_bounded_bytes_dirfd(parent_fd, path.name, max_bytes)
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _verify_file_sha256_path(
    path: Path,
    expected_sha256: str,
    *,
    max_bytes: int,
    mismatch_code: str,
) -> str:
    raw = _read_bounded_bytes_path(path, max_bytes)
    actual = hashlib.sha256(raw).hexdigest()
    if not hmac.compare_digest(actual, expected_sha256):
        raise ProvisionError(mismatch_code)
    return actual


def _read_bounded_json_path(path: Path, max_bytes: int) -> dict[str, Any]:
    raw = _read_bounded_bytes_path(path, max_bytes)
    return _parse_strict_json(raw)


def _snapshot_target_dirfd(
    parent_fd: int,
    target_name: str,
    max_bytes: int,
) -> tuple[bool, bytes | None, int | None]:
    """Snapshot an existing target file and mode prior to mutation, failing closed on unsafe targets."""
    st = _stat_dirfd_optional(parent_fd, target_name)
    if st is None:
        return False, None, None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ProvisionError("target_not_regular_file")
    prior, prior_mode = _read_bounded_bytes_and_mode_dirfd(parent_fd, target_name, max_bytes)
    return True, prior, prior_mode


def _atomic_write_mode_dirfd(
    parent_fd: int,
    target_name: str,
    data: bytes,
    *,
    mode: int = 0o600,
    on_replaced: Callable[[], None] | None = None,
) -> None:
    """Atomically write bytes with explicit mode via dir_fd-pinned temp file and fsync."""
    safe_mode = mode & 0o777
    tmp_name = f".{target_name}.tmp-{secrets.token_hex(8)}"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    replaced = False
    try:
        fd = os.open(tmp_name, flags, safe_mode, dir_fd=parent_fd)
        os.fchmod(fd, safe_mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            step = os.write(fd, view[written:])
            if step <= 0:
                raise ProvisionError("file_write_short")
            written += step
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_name, target_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        replaced = True
        if on_replaced is not None:
            on_replaced()
        os.fsync(parent_fd)
    except ProvisionError:
        raise
    except OSError as exc:
        raise ProvisionError("atomic_write_failed") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not replaced:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass


def _atomic_write_0600_dirfd(
    parent_fd: int,
    target_name: str,
    data: bytes,
    *,
    on_replaced: Callable[[], None] | None = None,
) -> None:
    """Atomically write bytes with mode 0600 via dir_fd-pinned temp file and fsync."""
    _atomic_write_mode_dirfd(
        parent_fd, target_name, data, mode=0o600, on_replaced=on_replaced
    )


def _rollback_target_dirfd(
    parent_fd: int,
    target_name: str,
    existed: bool,
    prior_bytes: bytes | None,
    prior_mode: int | None = None,
) -> None:
    """Restore prior file contents and mode (never group/other-writable) or unlink new target."""
    if existed:
        if prior_bytes is None:
            raise ProvisionError("rollback_missing_prior_bytes")
        restore_mode = 0o600 if prior_mode is None else (prior_mode & 0o777 & ~0o022)
        _atomic_write_mode_dirfd(parent_fd, target_name, prior_bytes, mode=restore_mode)
    else:
        try:
            os.unlink(target_name, dir_fd=parent_fd)
        except FileNotFoundError:
            return
        os.fsync(parent_fd)


def _perform_rollback(
    replaced_targets: list[tuple[str, int, str, bool, bytes | None, int | None]],
) -> list[str]:
    """Attempt rollback of every replaced target; return safe static labels that failed."""
    failed_labels: list[str] = []
    for label, parent_fd, name, existed, prior_bytes, prior_mode in reversed(replaced_targets):
        try:
            _rollback_target_dirfd(parent_fd, name, existed, prior_bytes, prior_mode)
        except BaseException:
            failed_labels.append(label)
    return failed_labels


def _handle_rollback_failure(primary: BaseException, failed_labels: list[str]) -> None:
    """Attach safe static rollback failure metadata without leaking raw exception messages."""
    if not failed_labels:
        return
    if isinstance(primary, ProvisionError):
        primary.extra["rollback_failed"] = True
        primary.extra["rollback_failed_targets"] = list(failed_labels)
        raise primary
    if isinstance(primary, Exception):
        raise ProvisionError(
            "rollback_failed",
            extra={
                "rollback_failed": True,
                "rollback_failed_targets": list(failed_labels),
                "primary_error_type": type(primary).__name__,
            },
        ) from primary
    # Non-Exception BaseException (e.g. KeyboardInterrupt / SystemExit): emit a
    # sanitized static rollback indicator to stderr so callers never lose visibility.
    payload = {
        "ok": False,
        "error": "rollback_failed",
        "exception_type": type(primary).__name__,
        "rollback_failed": True,
        "rollback_failed_targets": list(failed_labels),
    }
    try:
        sys.stderr.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _validate_exact_safe_str(raw: object, code: str, *, max_len: int = 16384) -> str:
    if type(raw) is not str:
        raise ProvisionError(code)
    if not raw.strip() or len(raw) > max_len or _has_unsafe_unicode(raw):
        raise ProvisionError(code)
    return raw


def _parse_citation_ref(raw: object) -> CitationRef:
    if type(raw) is not dict or not all(type(k) is str for k in raw) or set(raw.keys()) != _CITATION_KEYS:
        raise ProvisionError("invalid_t57_citation")
    article_id = _validate_safe_str(raw["article_id"], "invalid_t57_citation")
    version_id = _validate_safe_str(raw["version_id"], "invalid_t57_citation")
    passage_id = _validate_safe_str(raw["passage_id"], "invalid_t57_citation")
    start = raw["start"]
    end = raw["end"]
    if type(start) is not int or type(end) is not int or start < 0 or end <= start:
        raise ProvisionError("invalid_t57_citation")
    quoted_span = _validate_exact_safe_str(raw["quoted_span"], "invalid_t57_citation")
    return CitationRef(
        article_id=article_id,
        version_id=version_id,
        passage_id=passage_id,
        start=start,
        end=end,
        quoted_span=quoted_span,
    )


def _parse_claim_unit(raw: object) -> ClaimUnit:
    if type(raw) is not dict or not all(type(k) is str for k in raw):
        raise ProvisionError("invalid_t57_claim")
    keys = set(raw.keys())
    if not _CLAIM_REQUIRED_KEYS <= keys or not keys <= (_CLAIM_REQUIRED_KEYS | _CLAIM_OPTIONAL_KEYS):
        raise ProvisionError("invalid_t57_claim")
    claim_id = _validate_safe_str(raw["claim_id"], "invalid_t57_claim")
    claim_text = _validate_exact_safe_str(raw["claim_text"], "invalid_t57_claim")
    claim_type = raw["claim_type"]
    if type(claim_type) is not str or claim_type not in CLAIM_TYPES:
        raise ProvisionError("invalid_t57_claim")
    publisher = _validate_exact_safe_str(raw["publisher_attribution"], "invalid_t57_claim", max_len=256)
    raw_cites = raw["citations"]
    if type(raw_cites) is not list:
        raise ProvisionError("invalid_t57_claim")
    citations = tuple(_parse_citation_ref(item) for item in raw_cites)
    raw_caveats = raw["caveat_block_ids"]
    if type(raw_caveats) is not list:
        raise ProvisionError("invalid_t57_claim")
    caveat_ids = tuple(
        _validate_safe_str(cid, "invalid_t57_claim") for cid in raw_caveats
    )
    cross = raw.get("cross_article_relation", False)
    if type(cross) is not bool:
        raise ProvisionError("invalid_t57_claim")
    raw_targets = raw.get("target_article_ids", [])
    if type(raw_targets) is not list:
        raise ProvisionError("invalid_t57_claim")
    target_ids = tuple(
        _validate_safe_str(tid, "invalid_t57_claim") for tid in raw_targets
    )
    return ClaimUnit(
        claim_id=claim_id,
        claim_text=claim_text,
        claim_type=claim_type,
        citations=citations,
        caveat_block_ids=caveat_ids,
        publisher_attribution=publisher,
        cross_article_relation=cross,
        target_article_ids=target_ids,
    )


def _parse_t57_cases(data: dict[str, Any]) -> list[T57Case]:
    if set(data.keys()) != {"cases"} or type(data["cases"]) is not list or not data["cases"]:
        raise ProvisionError("invalid_t57_cases_payload")
    cases: list[T57Case] = []
    for item in data["cases"]:
        if type(item) is not dict:
            raise ProvisionError("invalid_t57_case")
        keys = set(item.keys())
        if not _CASE_REQUIRED_KEYS <= keys or not keys <= (_CASE_REQUIRED_KEYS | _CASE_OPTIONAL_KEYS):
            raise ProvisionError("invalid_t57_case")
        case_id = _validate_safe_str(item["case_id"], "invalid_t57_case")
        category = item["category"]
        if type(category) is not str or category not in T57_CATEGORIES:
            raise ProvisionError("invalid_t57_case")
        expected_valid = item["expected_valid"]
        expected_verdict = item["expected_verdict"]
        if type(expected_valid) is not bool:
            raise ProvisionError("invalid_t57_case")
        if type(expected_verdict) is not str or expected_verdict not in SUPPORT_VERDICTS:
            raise ProvisionError("invalid_t57_case")
        raw_units = item["units"]
        if type(raw_units) is not list or not raw_units:
            raise ProvisionError("invalid_t57_case")
        units: list[SourceUnit] = []
        for raw_unit in raw_units:
            try:
                units.append(source_unit_from_dict(raw_unit))
            except ValueError as exc:
                raise ProvisionError("invalid_t57_source_unit") from exc
        raw_claims = item["claims"]
        if type(raw_claims) is not list:
            raise ProvisionError("invalid_t57_case")
        claims = tuple(_parse_claim_unit(c) for c in raw_claims)
        raw_sentences = item["output_sentences"]
        if type(raw_sentences) is not list:
            raise ProvisionError("invalid_t57_case")
        sentences = tuple(
            _validate_exact_safe_str(s, "invalid_t57_case") for s in raw_sentences
        )
        raw_interp = item.get("interpretation_claims", [])
        raw_uncert = item.get("uncertainty_claims", [])
        if type(raw_interp) is not list or type(raw_uncert) is not list:
            raise ProvisionError("invalid_t57_case")
        cases.append(
            T57Case(
                case_id=case_id,
                category=category,
                expected_valid=expected_valid,
                expected_verdict=expected_verdict,
                units=tuple(units),
                claims=claims,
                output_sentences=sentences,
                interpretation_claims=tuple(_parse_claim_unit(c) for c in raw_interp),
                uncertainty_claims=tuple(_parse_claim_unit(c) for c in raw_uncert),
            )
        )
    return cases


def _serialize_t57_outcomes(receipt: T57EvaluationReceipt) -> list[dict[str, Any]]:
    return [
        {
            "case_id": o.case_id,
            "category": o.category,
            "expected_valid": o.expected_valid,
            "actual_valid": o.actual_valid,
            "expected_verdict": o.expected_verdict,
            "actual_verdict": o.actual_verdict,
            "matched": o.matched,
            "disposition_kind": o.disposition_kind,
        }
        for o in receipt.outcomes
    ]


def _serialize_chat_t57_receipt(receipt: T57EvaluationReceipt) -> dict[str, Any]:
    """Serialize the exact 17-key chat T57 receipt schema (no verifier_binding_sha256)."""
    payload = {
        "schema_version": receipt.schema_version,
        "evaluation_id": receipt.evaluation_id,
        "is_human_frozen_gold": receipt.is_human_frozen_gold,
        "total_cases": receipt.total_cases,
        "matched_cases": receipt.matched_cases,
        "false_accepts": receipt.false_accepts,
        "false_rejections": receipt.false_rejections,
        "abstentions": receipt.abstentions,
        "verdict_mismatches": receipt.verdict_mismatches,
        "all_required_categories_covered": receipt.all_required_categories_covered,
        "all_cases_matched": receipt.all_cases_matched,
        "adoption_eligible": receipt.adoption_eligible,
        "blocking_reasons": list(receipt.blocking_reasons),
        "receipt_digest": receipt.receipt_digest,
        "verifier_id": chat_runtime.VERIFIER_ID,
        "verifier_sha256": chat_runtime.VERIFIER_CODE_SHA256,
        "outcomes": _serialize_t57_outcomes(receipt),
    }
    if set(payload.keys()) != chat_runtime._REQUIRED_RECEIPT_KEYS:
        raise ProvisionError("chat_t57_schema_mismatch")
    return payload


def _serialize_generation_t57_receipt(receipt: T57EvaluationReceipt) -> dict[str, Any]:
    """Serialize the exact 18-key generation T57 receipt schema with verifier binding."""
    binding = gen_runtime.compute_t57_verifier_binding_sha256(
        gen_runtime.VERIFIER_ID,
        gen_runtime.GENERATION_VERIFIER_CODE_SHA256,
        receipt.receipt_digest,
    )
    payload = {
        "schema_version": receipt.schema_version,
        "evaluation_id": receipt.evaluation_id,
        "is_human_frozen_gold": receipt.is_human_frozen_gold,
        "total_cases": receipt.total_cases,
        "matched_cases": receipt.matched_cases,
        "false_accepts": receipt.false_accepts,
        "false_rejections": receipt.false_rejections,
        "abstentions": receipt.abstentions,
        "verdict_mismatches": receipt.verdict_mismatches,
        "all_required_categories_covered": receipt.all_required_categories_covered,
        "all_cases_matched": receipt.all_cases_matched,
        "adoption_eligible": receipt.adoption_eligible,
        "blocking_reasons": list(receipt.blocking_reasons),
        "receipt_digest": receipt.receipt_digest,
        "verifier_id": gen_runtime.VERIFIER_ID,
        "verifier_sha256": gen_runtime.GENERATION_VERIFIER_CODE_SHA256,
        "verifier_binding_sha256": binding,
        "outcomes": _serialize_t57_outcomes(receipt),
    }
    if set(payload.keys()) != gen_runtime._REQUIRED_T57_KEYS:
        raise ProvisionError("generation_t57_schema_mismatch")
    return payload


def _encode_json_bytes(payload: Mapping[str, Any], max_bytes: int, code: str) -> bytes:
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False).encode("utf-8")
    if len(encoded) == 0 or len(encoded) > max_bytes:
        raise ProvisionError(code)
    return encoded


def provision_t57(
    *,
    target: str,
    cases_file: str,
    evaluation_id: str,
    human_frozen_gold: bool,
    chat_out: str = DEFAULT_CHAT_T57_OUT,
    generation_out: str = DEFAULT_GEN_T57_OUT,
    cases_sha256: str | None = None,
) -> dict[str, Any]:
    """Evaluate human-frozen T57 cases and atomically write distinct receipt files.

    Operator-attested boundary: ``human_frozen_gold=True`` is an operator-attested
    provenance assertion (no detached cryptographic signature verification is
    performed). Optionally pass ``cases_sha256`` to pin the exact SHA-256 digest
    of ``cases_file`` before parsing.
    """
    if type(target) is not str or target not in ("chat", "generation", "both"):
        raise ProvisionError("invalid_t57_target")
    if human_frozen_gold is not True:
        raise ProvisionError("human_frozen_gold_required")
    eval_id = _validate_safe_str(evaluation_id, "invalid_evaluation_id")
    cases_path = _validate_safe_abs_path(cases_file)

    expected_cases_sha: str | None = None
    if cases_sha256 is not None:
        if type(cases_sha256) is not str:
            raise ProvisionError("invalid_cases_sha256")
        expected_cases_sha = cases_sha256.strip().lower()
        if not is_sha256_hex(expected_cases_sha):
            raise ProvisionError("invalid_cases_sha256")

    if target in ("chat", "both"):
        chat_path = _validate_safe_abs_path(chat_out)
    else:
        chat_path = None
    if target in ("generation", "both"):
        gen_path = _validate_safe_abs_path(generation_out)
    else:
        gen_path = None
    if target == "both" and chat_path is not None and gen_path is not None:
        chat_norm = posixpath.normpath(str(chat_path))
        gen_norm = posixpath.normpath(str(gen_path))
        if chat_norm == gen_norm or (
            posixpath.dirname(chat_norm) == posixpath.dirname(gen_norm)
            and posixpath.basename(chat_norm).casefold() == posixpath.basename(gen_norm).casefold()
        ):
            raise ProvisionError("duplicate_t57_output_paths")

    cases_bytes = _read_bounded_bytes_path(cases_path, MAX_CASES_FILE_BYTES)
    actual_cases_sha = hashlib.sha256(cases_bytes).hexdigest()
    if expected_cases_sha is not None and not hmac.compare_digest(actual_cases_sha, expected_cases_sha):
        raise ProvisionError("cases_digest_mismatch")
    cases_data = _parse_strict_json(cases_bytes)
    cases = _parse_t57_cases(cases_data)

    prepared: list[tuple[str, Path, bytes, str, Callable[[str], T57EvaluationReceipt | None], int]] = []
    if chat_path is not None:
        chat_receipt = evaluate_t57_cases(
            eval_id,
            cases,
            chat_runtime.default_quote_claim_verifier,
            is_human_frozen_gold=True,
        )
        if not chat_receipt.adoption_eligible:
            raise ProvisionError("chat_t57_not_adoption_eligible")
        chat_payload = _serialize_chat_t57_receipt(chat_receipt)
        chat_bytes = _encode_json_bytes(
            chat_payload, chat_runtime.MAX_T57_RECEIPT_BYTES, "chat_t57_receipt_too_large"
        )
        prepared.append((
            "chat",
            chat_path,
            chat_bytes,
            chat_receipt.receipt_digest,
            chat_runtime.load_t57_receipt_file,
            chat_runtime.MAX_T57_RECEIPT_BYTES,
        ))
    if gen_path is not None:
        gen_receipt = evaluate_t57_cases(
            eval_id,
            cases,
            gen_runtime.default_generation_claim_verifier,
            is_human_frozen_gold=True,
        )
        if not gen_receipt.adoption_eligible:
            raise ProvisionError("generation_t57_not_adoption_eligible")
        gen_payload = _serialize_generation_t57_receipt(gen_receipt)
        gen_bytes = _encode_json_bytes(
            gen_payload, gen_runtime.MAX_T57_RECEIPT_BYTES, "generation_t57_receipt_too_large"
        )
        prepared.append((
            "generation",
            gen_path,
            gen_bytes,
            gen_receipt.receipt_digest,
            gen_runtime.load_t57_receipt_file,
            gen_runtime.MAX_T57_RECEIPT_BYTES,
        ))

    opened: list[tuple[str, Path, int, bytes, str, Callable[[str], T57EvaluationReceipt | None], bool, bytes | None, int | None]] = []
    seen_targets: set[tuple[int, int, str]] = set()
    try:
        for label, path, data, expected_digest, loader_fn, max_bytes in prepared:
            parent_fd = _open_parent_dirfd(path, create_missing=True)
            try:
                dir_st = os.fstat(parent_fd)
                target_key = (dir_st.st_dev, dir_st.st_ino, path.name.casefold())
                if target_key in seen_targets:
                    raise ProvisionError("duplicate_t57_output_paths")
                seen_targets.add(target_key)
                existed, prior_bytes, prior_mode = _snapshot_target_dirfd(parent_fd, path.name, max_bytes)
            except BaseException:
                try:
                    os.close(parent_fd)
                except OSError:
                    pass
                raise
            opened.append((label, path, parent_fd, data, expected_digest, loader_fn, existed, prior_bytes, prior_mode))

        replaced_targets: list[tuple[str, int, str, bool, bytes | None, int | None]] = []
        outputs: dict[str, dict[str, Any]] = {}
        try:
            for label, path, parent_fd, data, expected_digest, loader_fn, existed, prior_bytes, prior_mode in opened:
                def _mark_replaced(
                    _label: str = label,
                    _parent_fd: int = parent_fd,
                    _name: str = path.name,
                    _existed: bool = existed,
                    _prior_bytes: bytes | None = prior_bytes,
                    _prior_mode: int | None = prior_mode,
                ) -> None:
                    replaced_targets.append((_label, _parent_fd, _name, _existed, _prior_bytes, _prior_mode))

                _atomic_write_0600_dirfd(parent_fd, path.name, data, on_replaced=_mark_replaced)
                reloaded = loader_fn(str(path))
                if (
                    reloaded is None
                    or not reloaded.adoption_eligible
                    or reloaded.receipt_digest != expected_digest
                ):
                    raise ProvisionError(f"{label}_t57_reload_verification_failed")
                outputs[label] = {
                    "path": str(path),
                    "receipt_digest": reloaded.receipt_digest,
                    "total_cases": reloaded.total_cases,
                    "matched_cases": reloaded.matched_cases,
                }
            # Final post-write cross-check ensuring multi-target runs did not clobber an earlier target.
            if len(opened) > 1:
                for label, path, _parent_fd, _data, expected_digest, loader_fn, _existed, _prior_bytes, _prior_mode in opened:
                    rechecked = loader_fn(str(path))
                    if (
                        rechecked is None
                        or not rechecked.adoption_eligible
                        or rechecked.receipt_digest != expected_digest
                    ):
                        raise ProvisionError(f"{label}_t57_reload_verification_failed")
        except BaseException as exc:
            failed_labels = _perform_rollback(replaced_targets)
            _handle_rollback_failure(exc, failed_labels)
            raise

        return {
            "command": "t57",
            "target": target,
            "evaluation_id": eval_id,
            "cases_sha256": actual_cases_sha,
            "cases_sha256_pinned": expected_cases_sha is not None,
            "receipts": outputs,
        }
    finally:
        for _label, _path, parent_fd, _data, _digest, _loader, _existed, _prior, _mode in opened:
            try:
                os.close(parent_fd)
            except OSError:
                pass


def _run_isolated_tts_probe(voice: str, probe_text: str) -> tuple[bool, float, str, int]:
    """Run an isolated edge-tts probe and measure decoded MP3 duration via mutagen."""
    try:
        import edge_tts
        from mutagen.mp3 import MP3

        async def _collect() -> bytes:
            communicate = edge_tts.Communicate(probe_text, voice)
            chunks: list[bytes] = []
            async for chunk in communicate.stream():
                if isinstance(chunk, Mapping) and chunk.get("type") == "audio":
                    data = chunk.get("data")
                    if isinstance(data, (bytes, bytearray)) and data:
                        chunks.append(bytes(data))
            return b"".join(chunks)

        async def _run_with_timeout() -> bytes:
            return await asyncio.wait_for(_collect(), timeout=TTS_PROBE_TIMEOUT_SECONDS)

        audio_bytes = asyncio.run(_run_with_timeout())
        if not audio_bytes:
            return False, 0.0, "", 0
        decoded = MP3(io.BytesIO(audio_bytes))
        duration = float(decoded.info.length)
        if not math.isfinite(duration) or duration <= 0.0:
            return False, 0.0, "", len(audio_bytes)
        digest = hashlib.sha256(audio_bytes).hexdigest()
        return True, duration, digest, len(audio_bytes)
    except Exception:
        return False, 0.0, "", 0


def _cross_check_installed_tts_wheel_digest(expected_wheel_sha256: str) -> bool:
    """Verify installed edge-tts direct_url.json archive hash(es) when present.

    Validates both PEP 610 ``archive_info.hashes.sha256`` and legacy
    ``archive_info.hash`` (case-insensitive ``sha256=`` prefix). Fails closed
    if metadata is malformed, if either digest disagrees with
    ``expected_wheel_sha256``, or if both fields are present and conflict.
    Returns True only when at least one valid sha256 field matched with zero
    conflicts, or False when neither field is recorded.
    """
    try:
        dist = importlib.metadata.distribution(gen_runtime.EXPECTED_TTS_PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError as exc:
        raise ProvisionError("tts_package_missing") from exc
    raw_direct_url = dist.read_text("direct_url.json")
    if raw_direct_url is None:
        return False
    parsed = _parse_strict_json(raw_direct_url.encode("utf-8"))
    archive_info = parsed.get("archive_info")
    if archive_info is None:
        return False
    if type(archive_info) is not dict:
        raise ProvisionError("tts_wheel_metadata_invalid")

    recorded_digests: list[str] = []

    raw_hashes = archive_info.get("hashes")
    if raw_hashes is not None:
        if type(raw_hashes) is not dict:
            raise ProvisionError("tts_wheel_metadata_invalid")
        if "sha256" in raw_hashes and raw_hashes["sha256"] is not None:
            sha_val = raw_hashes["sha256"]
            if type(sha_val) is not str:
                raise ProvisionError("tts_wheel_metadata_invalid")
            norm_sha = sha_val.strip().lower()
            if not is_sha256_hex(norm_sha):
                raise ProvisionError("tts_wheel_metadata_invalid")
            recorded_digests.append(norm_sha)

    raw_hash = archive_info.get("hash")
    if raw_hash is not None:
        if type(raw_hash) is not str:
            raise ProvisionError("tts_wheel_metadata_invalid")
        stripped_hash = raw_hash.strip()
        if "=" not in stripped_hash:
            raise ProvisionError("tts_wheel_metadata_invalid")
        algo, _, val = stripped_hash.partition("=")
        if algo.strip().lower() == "sha256":
            norm_legacy = val.strip().lower()
            if not is_sha256_hex(norm_legacy):
                raise ProvisionError("tts_wheel_metadata_invalid")
            recorded_digests.append(norm_legacy)

    if not recorded_digests:
        return False
    for digest in recorded_digests:
        if not hmac.compare_digest(digest, expected_wheel_sha256):
            raise ProvisionError("tts_wheel_digest_mismatch")
    if len(recorded_digests) > 1 and not hmac.compare_digest(recorded_digests[0], recorded_digests[1]):
        raise ProvisionError("tts_wheel_digest_mismatch")
    return True


def provision_tts_pin(
    *,
    out: str = DEFAULT_TTS_PIN_OUT,
    evaluation_id: str,
    wheel_sha256: str = DEFAULT_WHEEL_SHA256,
    wheel_file: str | None = None,
    license_spdx: str = DEFAULT_LICENSE_SPDX,
    voice: str = DEFAULT_VOICE,
    probe_text: str = DEFAULT_PROBE_TEXT,
    probe_runner: ProbeRunner | None = None,
) -> dict[str, Any]:
    """Verify edge-tts==7.4.2 via probe and atomically write TTSPinEvaluationReceipt.

    ``DEFAULT_WHEEL_SHA256`` matches the ``DEPLOYMENT.md`` pin for
    ``edge-tts==7.4.2`` (``py3-none-any``). Pass ``wheel_file`` to hash the
    wheel archive directly on disk; otherwise ``wheel_sha256`` is cross-checked
    against installed ``direct_url.json`` when present and otherwise remains an
    operator/manifest-attested digest.
    """
    out_path = _validate_safe_abs_path(out)
    eval_id = _validate_safe_str(evaluation_id, "invalid_evaluation_id")
    if type(wheel_sha256) is not str:
        raise ProvisionError("invalid_wheel_sha256")
    wheel_sha = wheel_sha256.strip().lower()
    if not is_sha256_hex(wheel_sha):
        raise ProvisionError("invalid_wheel_sha256")
    lic = _validate_safe_str(license_spdx, "invalid_license_spdx")
    if lic not in DEFAULT_APPROVED_TTS_LICENSES:
        raise ProvisionError("unapproved_tts_license")
    voice_id = _validate_safe_str(voice, "invalid_voice", max_len=128)
    if not _VOICE_RE.fullmatch(voice_id):
        raise ProvisionError("invalid_voice")
    text = _validate_safe_str(probe_text, "invalid_probe_text", max_len=500)

    wheel_verified_on_disk = False
    if wheel_file is not None:
        wheel_path = _validate_safe_abs_path(wheel_file)
        _verify_file_sha256_path(
            wheel_path,
            wheel_sha,
            max_bytes=MAX_EVIDENCE_FILE_BYTES,
            mismatch_code="tts_wheel_digest_mismatch",
        )
        wheel_verified_on_disk = True

    try:
        installed_version = importlib.metadata.version(gen_runtime.EXPECTED_TTS_PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError as exc:
        raise ProvisionError("tts_package_missing") from exc
    if installed_version != gen_runtime.EXPECTED_TTS_PACKAGE_VERSION:
        raise ProvisionError("tts_package_version_mismatch")
    if _cross_check_installed_tts_wheel_digest(wheel_sha):
        wheel_verified_on_disk = True

    runner = _run_isolated_tts_probe if probe_runner is None else probe_runner
    result = runner(voice_id, text)
    if type(result) is not tuple or len(result) != 4:
        raise ProvisionError("tts_probe_failed")
    passed, duration, audio_sha, byte_len = result
    if (
        passed is not True
        or type(duration) not in (int, float)
        or type(duration) is bool
        or not math.isfinite(float(duration))
        or float(duration) <= 0.0
        or not is_sha256_hex(audio_sha)
        or type(byte_len) is not int
        or byte_len <= 0
    ):
        raise ProvisionError("tts_probe_failed")

    probe_ref = f"edge-tts:{voice_id}:sha256={audio_sha}:bytes={byte_len}:dur={float(duration):.3f}s"
    draft = TTSPinEvaluationReceipt(
        schema_version=AUDIO_CONTRACT_SCHEMA_VERSION,
        evaluation_id=eval_id,
        package_name=gen_runtime.EXPECTED_TTS_PACKAGE_NAME,
        package_version=gen_runtime.EXPECTED_TTS_PACKAGE_VERSION,
        wheel_sha256=wheel_sha,
        license_spdx=lic,
        isolated_probe_passed=True,
        probe_evidence_ref=probe_ref,
        is_synthetic_fixture=False,
        adoption_eligible=True,
        blocking_reasons=(),
        receipt_digest="0" * 64,
    )
    digest = compute_tts_pin_receipt_digest(draft)
    receipt = TTSPinEvaluationReceipt(
        schema_version=draft.schema_version,
        evaluation_id=draft.evaluation_id,
        package_name=draft.package_name,
        package_version=draft.package_version,
        wheel_sha256=draft.wheel_sha256,
        license_spdx=draft.license_spdx,
        isolated_probe_passed=draft.isolated_probe_passed,
        probe_evidence_ref=draft.probe_evidence_ref,
        is_synthetic_fixture=draft.is_synthetic_fixture,
        adoption_eligible=draft.adoption_eligible,
        blocking_reasons=draft.blocking_reasons,
        receipt_digest=digest,
    )
    payload = {
        "schema_version": receipt.schema_version,
        "evaluation_id": receipt.evaluation_id,
        "package_name": receipt.package_name,
        "package_version": receipt.package_version,
        "wheel_sha256": receipt.wheel_sha256,
        "license_spdx": receipt.license_spdx,
        "isolated_probe_passed": receipt.isolated_probe_passed,
        "probe_evidence_ref": receipt.probe_evidence_ref,
        "is_synthetic_fixture": receipt.is_synthetic_fixture,
        "adoption_eligible": receipt.adoption_eligible,
        "blocking_reasons": list(receipt.blocking_reasons),
        "receipt_digest": receipt.receipt_digest,
    }
    if set(payload.keys()) != gen_runtime._REQUIRED_TTS_PIN_KEYS:
        raise ProvisionError("tts_pin_schema_mismatch")
    encoded = _encode_json_bytes(
        payload, gen_runtime.MAX_TTS_PIN_RECEIPT_BYTES, "tts_pin_receipt_too_large"
    )

    parent_fd = _open_parent_dirfd(out_path, create_missing=True)
    try:
        existed, prior_bytes, prior_mode = _snapshot_target_dirfd(
            parent_fd, out_path.name, gen_runtime.MAX_TTS_PIN_RECEIPT_BYTES
        )
        replaced_targets: list[tuple[str, int, str, bool, bytes | None, int | None]] = []
        try:
            def _mark_replaced() -> None:
                replaced_targets.append(("tts_pin", parent_fd, out_path.name, existed, prior_bytes, prior_mode))

            _atomic_write_0600_dirfd(parent_fd, out_path.name, encoded, on_replaced=_mark_replaced)
            reloaded = gen_runtime.load_tts_pin_receipt_file(
                str(out_path), expected_wheel_sha256=wheel_sha
            )
            if (
                reloaded is None
                or not reloaded.adoption_eligible
                or reloaded.receipt_digest != digest
            ):
                raise ProvisionError("tts_pin_reload_verification_failed")
        except BaseException as exc:
            failed_labels = _perform_rollback(replaced_targets)
            _handle_rollback_failure(exc, failed_labels)
            raise
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass

    return {
        "command": "tts-pin",
        "path": str(out_path),
        "evaluation_id": eval_id,
        "package_name": receipt.package_name,
        "package_version": receipt.package_version,
        "wheel_sha256": wheel_sha,
        "wheel_digest_verified_on_disk": wheel_verified_on_disk,
        "license_spdx": lic,
        "receipt_digest": digest,
        "duration_seconds": round(float(duration), 3),
        "byte_length": byte_len,
    }


def _validate_review_payload(
    raw_review: dict[str, Any],
    *,
    expected_revision: int,
) -> tuple[dict[str, Any], dict[str, str]]:
    if not all(type(k) is str for k in raw_review):
        raise ProvisionError("invalid_review_payload")
    if set(raw_review.keys()) != _REVIEW_REQUIRED_KEYS:
        raise ProvisionError("invalid_review_payload")
    decision = raw_review["decision"]
    if type(decision) is not str or decision != "approved":
        raise ProvisionError("invalid_review_decision")
    rev_in_review = raw_review["reviewed_settings_revision"]
    if type(rev_in_review) is not int or rev_in_review != expected_revision:
        raise ProvisionError("review_revision_mismatch")
    approval_ref = _validate_safe_str(raw_review["approval_ref"], "invalid_approval_ref")

    approval_event = raw_review["approval_event"]
    if (
        type(approval_event) is not dict
        or not all(type(k) is str for k in approval_event)
        or set(approval_event.keys()) != _APPROVAL_EVENT_KEYS
        or type(approval_event["review_stage"]) is not str
        or approval_event["review_stage"] != "TP44"
        or type(approval_event["verdict"]) is not str
        or approval_event["verdict"] != "PASS"
        or type(approval_event["reviewed_settings_revision"]) is not int
        or approval_event["reviewed_settings_revision"] != expected_revision
        or type(approval_event["approval_ref"]) is not str
        or approval_event["approval_ref"] != approval_ref
        or type(approval_event["report_sha256"]) is not str
        or not _SHA256_RE.fullmatch(approval_event["report_sha256"])
    ):
        raise ProvisionError("invalid_approval_event")

    gates: dict[str, dict[str, str]] = {}
    for gate_name in sorted(_APPROVAL_GATE_NAMES):
        gate = raw_review[gate_name]
        if (
            type(gate) is not dict
            or not all(type(k) is str for k in gate)
            or set(gate.keys()) != _GATE_KEYS
            or type(gate["verdict"]) is not str
            or gate["verdict"] != "PASS"
            or type(gate["artifact_sha256"]) is not str
            or not _SHA256_RE.fullmatch(gate["artifact_sha256"])
        ):
            raise ProvisionError("invalid_review_gate")
        ref_str = _validate_safe_str(gate["reference"], "invalid_review_gate")
        gates[gate_name] = {
            "verdict": "PASS",
            "artifact_sha256": gate["artifact_sha256"],
            "reference": ref_str,
        }

    raw_bindings = raw_review["bindings"]
    if (
        type(raw_bindings) is not dict
        or not all(type(k) is str for k in raw_bindings)
        or set(raw_bindings.keys()) != MODEL_BINDINGS
    ):
        raise ProvisionError("invalid_model_bindings")
    cleaned_bindings: dict[str, str] = {}
    for key in sorted(MODEL_BINDINGS):
        cleaned_bindings[key] = _validate_safe_str(raw_bindings[key], "invalid_model_bindings")

    normalized_review: dict[str, Any] = {
        "decision": "approved",
        "approval_ref": approval_ref,
        "approval_event": {
            "review_stage": "TP44",
            "verdict": "PASS",
            "reviewed_settings_revision": expected_revision,
            "approval_ref": approval_ref,
            "report_sha256": approval_event["report_sha256"],
        },
        "reviewed_settings_revision": expected_revision,
        "bindings": cleaned_bindings,
        **gates,
    }
    return normalized_review, cleaned_bindings


def _verify_review_evidence_digests(
    review_payload: dict[str, Any],
    *,
    report_file: str | None = None,
) -> dict[str, Any]:
    """Hash on-disk report and absolute-path gate artifacts against review SHA-256 digests."""
    report_digest_verified = False
    if report_file is not None:
        report_path = _validate_safe_abs_path(report_file)
        _verify_file_sha256_path(
            report_path,
            review_payload["approval_event"]["report_sha256"],
            max_bytes=MAX_EVIDENCE_FILE_BYTES,
            mismatch_code="approval_report_digest_mismatch",
        )
        report_digest_verified = True

    verified_gates: list[str] = []
    attested_gates: list[str] = []
    for gate_name in sorted(_APPROVAL_GATE_NAMES):
        gate = review_payload[gate_name]
        ref = gate["reference"]
        if ref.startswith("/"):
            artifact_path = _validate_safe_abs_path(ref)
            _verify_file_sha256_path(
                artifact_path,
                gate["artifact_sha256"],
                max_bytes=MAX_EVIDENCE_FILE_BYTES,
                mismatch_code="gate_artifact_digest_mismatch",
            )
            verified_gates.append(gate_name)
        else:
            attested_gates.append(gate_name)

    return {
        "report_digest_verified": report_digest_verified,
        "verified_gate_artifacts": verified_gates,
        "operator_attested_gate_refs": attested_gates,
    }


def provision_approve_model(
    *,
    storage_dir: str = DEFAULT_STORAGE_DIR,
    bindings_out: str = DEFAULT_BINDINGS_OUT,
    review_file: str,
    report_file: str | None = None,
    expected_revision: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Write 0600 runtime model bindings and commit TP44 approval with pre-commit rollback.

    Operator-attested boundary: ``review_file`` gate references that are absolute
    file paths and any supplied ``report_file`` are hashed on disk and must match
    ``artifact_sha256`` / ``report_sha256`` (failing closed on missing, unsafe, or
    mismatched files). Symbolic gate references and an omitted ``report_file``
    remain operator-attested anchors.
    """
    storage_path = _validate_safe_abs_path(storage_dir)
    bindings_path = _validate_safe_abs_path(bindings_out)
    review_path = _validate_safe_abs_path(review_file)

    raw_review = _read_bounded_json_path(review_path, MAX_REVIEW_FILE_BYTES)
    service = SettingsService(storage_path)
    if expected_revision is None:
        current_settings = service.read(environ=environ)
        target_rev = current_settings["revision"]
    else:
        if type(expected_revision) is not int or expected_revision < 1:
            raise ProvisionError("invalid_expected_revision")
        target_rev = expected_revision

    review_payload, cleaned_bindings = _validate_review_payload(
        raw_review, expected_revision=target_rev
    )
    evidence_verification = _verify_review_evidence_digests(
        review_payload, report_file=report_file
    )
    encoded_bindings = _encode_json_bytes(
        cleaned_bindings, MAX_RUNTIME_BINDINGS_BYTES, "bindings_payload_too_large"
    )

    parent_fd = _open_parent_dirfd(bindings_path, create_missing=True)
    try:
        # Snapshot existing target BEFORE mutating disk; fail closed if unreadable/oversized/symlink.
        existed, prior_bytes, prior_mode = _snapshot_target_dirfd(
            parent_fd, bindings_path.name, MAX_RUNTIME_BINDINGS_BYTES
        )
        replaced_targets: list[tuple[str, int, str, bool, bytes | None, int | None]] = []
        db_committed = False
        try:
            def _mark_replaced() -> None:
                replaced_targets.append(("bindings", parent_fd, bindings_path.name, existed, prior_bytes, prior_mode))

            _atomic_write_0600_dirfd(
                parent_fd, bindings_path.name, encoded_bindings, on_replaced=_mark_replaced
            )
            merged_env = dict(os.environ if environ is None else environ)
            merged_env[RUNTIME_BINDINGS_FILE_ENV_VAR] = str(bindings_path)
            merged_env.pop(RUNTIME_BINDINGS_JSON_ENV_VAR, None)
            # record_model_approval commits SQLite and returns _present(..., environ=merged_env).
            verified = service.record_model_approval(
                review_payload, expected_revision=target_rev, environ=merged_env
            )
            db_committed = True
            if not isinstance(verified, Mapping) or verified.get("selected_model_status") != "approved":
                raise ProvisionError(
                    "model_approval_post_commit_verification_failed",
                    extra={"db_committed": True, "bindings_retained": True},
                )
        except BaseException as exc:
            # Never roll back bindings_path after SQLite commit to prevent split-brain state.
            if not db_committed:
                failed_labels = _perform_rollback(replaced_targets)
                _handle_rollback_failure(exc, failed_labels)
            raise
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass

    return {
        "command": "approve-model",
        "storage_dir": str(storage_path),
        "bindings_path": str(bindings_path),
        "revision": verified["revision"],
        "registry_revision": verified["registry_revision"],
        "selected_model_status": verified["selected_model_status"],
        "evidence_verification": evidence_verification,
    }


def verify_receipts(
    *,
    chat_t57: str | None = None,
    generation_t57: str | None = None,
    tts_pin: str | None = None,
    wheel_sha256: str | None = None,
    bindings_file: str | None = None,
    storage_dir: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Read-only verification of requested receipt files, bindings, and settings."""
    if not any(v is not None for v in (chat_t57, generation_t57, tts_pin, bindings_file, storage_dir)):
        raise ProvisionError("no_verify_targets_specified")

    checks: dict[str, bool] = {}
    validated_bindings_path: Path | None = None

    if chat_t57 is not None:
        chat_path = _validate_safe_abs_path(chat_t57)
        loaded = chat_runtime.load_t57_receipt_file(str(chat_path))
        checks["chat_t57"] = bool(loaded is not None and loaded.adoption_eligible)

    if generation_t57 is not None:
        gen_path = _validate_safe_abs_path(generation_t57)
        loaded = gen_runtime.load_t57_receipt_file(str(gen_path))
        checks["generation_t57"] = bool(loaded is not None and loaded.adoption_eligible)

    if tts_pin is not None:
        tts_path = _validate_safe_abs_path(tts_pin)
        raw_sha = DEFAULT_WHEEL_SHA256 if wheel_sha256 is None else wheel_sha256
        if type(raw_sha) is not str:
            raise ProvisionError("invalid_wheel_sha256")
        wheel_sha = raw_sha.strip().lower()
        if not is_sha256_hex(wheel_sha):
            raise ProvisionError("invalid_wheel_sha256")
        loaded_tts = gen_runtime.load_tts_pin_receipt_file(
            str(tts_path), expected_wheel_sha256=wheel_sha
        )
        checks["tts_pin"] = bool(loaded_tts is not None and loaded_tts.adoption_eligible)

    if bindings_file is not None:
        validated_bindings_path = _validate_safe_abs_path(bindings_file)
        file_keys_ok = False
        try:
            parsed_bindings = _read_bounded_json_path(
                validated_bindings_path, MAX_RUNTIME_BINDINGS_BYTES
            )
            if (
                type(parsed_bindings) is dict
                and all(type(k) is str for k in parsed_bindings)
                and set(parsed_bindings.keys()) == MODEL_BINDINGS
            ):
                file_keys_ok = all(
                    type(parsed_bindings[k]) is str
                    and bool(parsed_bindings[k].strip())
                    and len(parsed_bindings[k]) <= 256
                    and not _has_unsafe_unicode(parsed_bindings[k])
                    for k in MODEL_BINDINGS
                )
        except ProvisionError:
            file_keys_ok = False
        merged, has_override = _load_runtime_bindings_override(
            {RUNTIME_BINDINGS_FILE_ENV_VAR: str(validated_bindings_path)}
        )
        all_present = all(
            type(merged.get(k)) is str and bool(merged[k].strip()) for k in MODEL_BINDINGS
        )
        checks["bindings_file"] = bool(file_keys_ok and has_override and all_present)

    if storage_dir is not None:
        storage_path = _validate_safe_abs_path(storage_dir)
        verify_env = dict(os.environ)
        verify_env.pop(RUNTIME_BINDINGS_JSON_ENV_VAR, None)
        if validated_bindings_path is not None:
            verify_env[RUNTIME_BINDINGS_FILE_ENV_VAR] = str(validated_bindings_path)
        try:
            payload = SettingsService(storage_path).read(environ=verify_env)
            checks["storage_dir"] = payload.get("selected_model_status") == "approved"
        except Exception:
            checks["storage_dir"] = False

    all_ok = all(checks.values())
    return all_ok, {"command": "verify", "checks": checks}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.ops.provision_receipts",
        description="Hardened TechPulse OS operator receipt and approval provisioning CLI.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_t57 = sub.add_parser(
        "t57",
        help="Evaluate operator-attested human-frozen gold T57 suite and emit receipt(s).",
    )
    p_t57.add_argument("--target", choices=("chat", "generation", "both"), required=True)
    p_t57.add_argument("--cases-file", required=True)
    p_t57.add_argument("--cases-sha256", default=None, help="Optional pinned SHA-256 digest of cases-file.")
    p_t57.add_argument("--evaluation-id", required=True)
    p_t57.add_argument(
        "--human-frozen-gold",
        action="store_true",
        help="Operator-attested provenance assertion (use --cases-sha256 to pin file digest).",
    )
    p_t57.add_argument("--chat-out", default=DEFAULT_CHAT_T57_OUT)
    p_t57.add_argument("--generation-out", default=DEFAULT_GEN_T57_OUT)

    p_tts = sub.add_parser("tts-pin", help="Run isolated edge-tts probe and emit TTS pin receipt.")
    p_tts.add_argument("--out", default=DEFAULT_TTS_PIN_OUT)
    p_tts.add_argument("--evaluation-id", required=True)
    p_tts.add_argument(
        "--wheel-sha256",
        default=DEFAULT_WHEEL_SHA256,
        help="Expected wheel SHA-256 (default matches DEPLOYMENT.md pin for edge-tts==7.4.2).",
    )
    p_tts.add_argument(
        "--wheel-file",
        default=None,
        help="Optional local wheel archive path to hash directly against --wheel-sha256.",
    )
    p_tts.add_argument("--license-spdx", default=DEFAULT_LICENSE_SPDX)
    p_tts.add_argument("--voice", default=DEFAULT_VOICE)
    p_tts.add_argument("--probe-text", default=DEFAULT_PROBE_TEXT)

    p_app = sub.add_parser("approve-model", help="Write 0600 bindings and record TP44 approval.")
    p_app.add_argument("--storage-dir", default=DEFAULT_STORAGE_DIR)
    p_app.add_argument("--bindings-out", default=DEFAULT_BINDINGS_OUT)
    p_app.add_argument("--review-file", required=True)
    p_app.add_argument(
        "--report-file",
        default=None,
        help="Optional on-disk TP44 report path hashed against approval_event.report_sha256.",
    )
    p_app.add_argument("--expected-revision", type=int, default=None)

    p_ver = sub.add_parser("verify", help="Read-only verification of receipts, bindings, and settings.")
    p_ver.add_argument("--chat-t57", default=None)
    p_ver.add_argument("--generation-t57", default=None)
    p_ver.add_argument("--tts-pin", default=None)
    p_ver.add_argument("--wheel-sha256", default=None)
    p_ver.add_argument("--bindings-file", default=None)
    p_ver.add_argument("--storage-dir", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if type(exc.code) is int else 2
        if code != 0:
            _emit_error("invalid_arguments")
        return code

    try:
        if args.subcommand == "t57":
            result = provision_t57(
                target=args.target,
                cases_file=args.cases_file,
                evaluation_id=args.evaluation_id,
                human_frozen_gold=bool(args.human_frozen_gold),
                chat_out=args.chat_out,
                generation_out=args.generation_out,
                cases_sha256=args.cases_sha256,
            )
            _emit_ok(result)
            return 0
        if args.subcommand == "tts-pin":
            result = provision_tts_pin(
                out=args.out,
                evaluation_id=args.evaluation_id,
                wheel_sha256=args.wheel_sha256,
                wheel_file=args.wheel_file,
                license_spdx=args.license_spdx,
                voice=args.voice,
                probe_text=args.probe_text,
            )
            _emit_ok(result)
            return 0
        if args.subcommand == "approve-model":
            result = provision_approve_model(
                storage_dir=args.storage_dir,
                bindings_out=args.bindings_out,
                review_file=args.review_file,
                report_file=args.report_file,
                expected_revision=args.expected_revision,
            )
            _emit_ok(result)
            return 0
        if args.subcommand == "verify":
            all_ok, result = verify_receipts(
                chat_t57=args.chat_t57,
                generation_t57=args.generation_t57,
                tts_pin=args.tts_pin,
                wheel_sha256=args.wheel_sha256,
                bindings_file=args.bindings_file,
                storage_dir=args.storage_dir,
            )
            if not all_ok:
                _emit_error("verify_failed", extra={"checks": result["checks"]})
                return 1
            _emit_ok(result)
            return 0
        _emit_error("unknown_subcommand")
        return 1
    except ProvisionError as exc:
        _emit_error(exc.code, exc, extra=exc.extra or None)
        return 1
    except Exception as exc:
        _emit_error("unexpected_error", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
