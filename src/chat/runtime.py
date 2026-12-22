"""Fail-closed runtime wiring for POST /api/chat (TP18/TP19/TP20).

Never forges a human-frozen T57EvaluationReceipt, never falls back to legacy
``process_grounded_chat``, and enforces ``llm-keygate`` on public deployments
(while keeping it optional on homelab deployments).
"""

from decimal import Decimal, InvalidOperation
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Mapping
import unicodedata
import uuid

from src.chat.events import (
    build_chat_answer_validator,
    read_chat_conversation,
    run_chat_attempt,
)
from src.chat.provider_contracts import ProviderPrice
from src.chat.providers import plan_provider_call
from src.chat.requests import build_grounded_chat_request
from src.evidence_store import EvidenceStore, EvidenceUnavailable
from src.generation.support_contracts import (
    AtomicVerificationContext,
    AtomicVerificationResult,
    T57CaseOutcome,
    T57EvaluationReceipt,
)
from src.settings import SettingsIntegrityError, SettingsService, parse_deployment_profile
from src.state_store import StateStore, StoreIntegrityError

MAX_T57_RECEIPT_BYTES = 128 * 1024
MIN_SPAN_LEN = 8
VERIFIER_ID = "tp20-deterministic-quote-attribution-verifier-v1"
_SPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CLAUSE_SPLIT_RE = re.compile(
    r"[;!?\u2012\u2013\u2014\u2015]+|(?<![0-9])[.,:]+|[.,:]+(?![0-9])|--|\s-\s|\b(?:but|yet|however|while|although|whereas|though|unlike|instead)\b"
)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?%?")
_COMPARATOR_RE = re.compile(r"(?:>=|<=|!=|<|>)")
_APOSTROPHE_TRANS = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'"})
_GENERIC_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
)
_USAGE_ALLOWED_INT_FIELDS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
)
_NEGATION_RE = re.compile(
    r"\b(?:not|never|no|none|neither|nor|hardly|seldom|cannot|can't|won't|don't|doesn't|didn't|"
    r"isn't|aren't|wasn't|weren't|haven't|hasn't|hadn't|couldn't|wouldn't|shouldn't|"
    r"without|absent|disabled|false|lacks?|lacked|fails?|failed|excludes?|excluded|"
    r"rarely|unable|prevents?|prevented|den(?:y|ies|ied)|missing|removed)\b"
)
_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "have", "has", "had", "into", "also", "than", "then", "its", "their", "our",
    "can", "will", "would", "could", "should", "about", "when", "what", "which",
    "who", "how", "why", "does", "did", "done", "been", "being", "over", "under",
    "more", "most", "some", "such", "only", "both", "each", "very", "just", "per",
})
_UNAPPROVED_DETAIL = "Chat model and adapter are not approved"
_PUBLIC_KEYGATE_DETAIL = "Public deployments require llm-keygate for chat provider calls"
_STATUS_MESSAGES = {
    "grounding_unavailable": "Grounding unavailable: saved full-article evidence for this episode could not be loaded.",
    "clarification_required": "Clarification required: specify which topic or saved article in this episode you mean.",
    "input_budget_exceeded": "Input budget exceeded: request exceeds the 20,000-token single-call limit.",
    "invalid_request": "Invalid chat request.",
}
_REQUIRED_RECEIPT_KEYS = frozenset({
    "schema_version",
    "evaluation_id",
    "is_human_frozen_gold",
    "total_cases",
    "matched_cases",
    "false_accepts",
    "false_rejections",
    "abstentions",
    "verdict_mismatches",
    "all_required_categories_covered",
    "all_cases_matched",
    "adoption_eligible",
    "blocking_reasons",
    "receipt_digest",
    "outcomes",
    "verifier_id",
    "verifier_sha256",
})
_REQUIRED_OUTCOME_KEYS = frozenset({
    "case_id",
    "category",
    "expected_valid",
    "actual_valid",
    "expected_verdict",
    "actual_verdict",
    "matched",
    "disposition_kind",
})
_LINE_BREAK_CONTROLS = frozenset({"\u0085", "\u2028", "\u2029"})


def _has_unsafe_unicode(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F or ch in _LINE_BREAK_CONTROLS:
            return True
        if unicodedata.category(ch) == "Cf":
            return True
    return False


def _norm_nfkc(text: str) -> str:
    return _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", text or "")).strip()


def _positive_decimal_str(raw: object) -> str | None:
    if type(raw) is not str:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return cleaned


def resolve_configured_chat_price(
    snapshot: object,
    environ: Mapping[str, str],
) -> ProviderPrice | None:
    """Build a verified ProviderPrice only when explicit env config matches snapshot revision."""
    expected_rev = getattr(snapshot, "price_revision", None)
    if type(expected_rev) is not str or not expected_rev.strip():
        return None
    raw_rev = environ.get("TECHPULSE_CHAT_PRICE_REVISION", "").strip()
    raw_in = _positive_decimal_str(environ.get("TECHPULSE_CHAT_INPUT_USD_PER_M"))
    raw_out = _positive_decimal_str(environ.get("TECHPULSE_CHAT_OUTPUT_USD_PER_M"))
    if not raw_rev or raw_rev != expected_rev or raw_in is None or raw_out is None:
        return None
    return ProviderPrice(
        price_revision=raw_rev,
        input_usd_per_million_tokens=raw_in,
        output_usd_per_million_tokens=raw_out,
        verified=True,
    )


def _no_duplicate_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate_json_key")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid_json_constant:{token}")


def _parents_symlink_free(candidate: Path) -> bool:
    if ".." in candidate.parts:
        return False
    current = Path(candidate.anchor)
    for part in candidate.parts[1:-1]:
        current = current / part
        try:
            st = os.lstat(current)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
        # Reject group/world-writable non-sticky parent directories.
        if (st.st_mode & 0o022) != 0 and not (st.st_mode & stat.S_ISVTX):
            return False
    return True


def _read_bounded_fd(fd: int, limit: int) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    while total <= limit:
        chunk = os.read(fd, min(16384, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    if total == 0 or total > limit:
        return None
    return b"".join(chunks)


def default_quote_claim_verifier(context: AtomicVerificationContext) -> AtomicVerificationResult:
    """Deterministic quote, attribution, caveat, and lexical-grounding verifier (zero LLM calls)."""
    claim = context.claim
    if not claim.citations or not context.cited_blocks:
        return AtomicVerificationResult(
            claim_id=claim.claim_id,
            verdict="insufficient",
            exact_evidence_spans=(),
            reason="missing_citations",
        )
    if type(claim.claim_text) is not str or not claim.claim_text.strip() or _has_unsafe_unicode(claim.claim_text):
        return AtomicVerificationResult(
            claim_id=claim.claim_id,
            verdict="insufficient",
            exact_evidence_spans=(),
            reason="unsafe_claim_text",
        )

    # 1. Per-article publisher attribution check (fail closed on missing or unsafe values).
    if type(claim.publisher_attribution) is not str or _has_unsafe_unicode(claim.publisher_attribution):
        return AtomicVerificationResult(
            claim_id=claim.claim_id,
            verdict="insufficient",
            exact_evidence_spans=(),
            reason="unsafe_publisher_attribution",
        )
    pub_by_article = {
        aid: _norm_nfkc(pub).lower()
        for aid, pub in (context.publisher_attributions or ())
        if isinstance(aid, str) and isinstance(pub, str) and pub.strip()
    }
    claim_pub = _norm_nfkc(claim.publisher_attribution).lower()
    if not pub_by_article or not claim_pub:
        return AtomicVerificationResult(
            claim_id=claim.claim_id,
            verdict="insufficient",
            exact_evidence_spans=(),
            reason="missing_publisher_attribution",
        )
    cited_article_pubs: set[str] = set()
    for ref in claim.citations:
        expected_pub = pub_by_article.get(ref.article_id)
        if not expected_pub:
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="insufficient",
                exact_evidence_spans=(),
                reason="missing_publisher_attribution",
            )
        cited_article_pubs.add(expected_pub)
        if not claim.cross_article_relation and claim_pub != expected_pub:
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="contradicted",
                exact_evidence_spans=(),
                attribution_conflict=True,
                reason="publisher_attribution_mismatch",
            )
    if claim.cross_article_relation and claim_pub not in cited_article_pubs:
        return AtomicVerificationResult(
            claim_id=claim.claim_id,
            verdict="contradicted",
            exact_evidence_spans=(),
            attribution_conflict=True,
            reason="publisher_attribution_mismatch",
        )

    # 2. Qualifying caveats are enforced at answer scope by support_validator.py across
    #    claims + uncertainty_claims (per-claim checks here would block parse_cited_answer).

    # 3. Anchored slice verification against bound blocks (NFKC, no Cf/control chars).
    block_by_id = {b.block_id: b for b in context.cited_blocks}
    matched_spans: list[str] = []
    for ref in claim.citations:
        if type(ref.quoted_span) is not str or _has_unsafe_unicode(ref.quoted_span):
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="insufficient",
                exact_evidence_spans=tuple(matched_spans),
                reason="unsafe_quoted_span",
            )
        span = _norm_nfkc(ref.quoted_span)
        if len(span) < MIN_SPAN_LEN:
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="insufficient",
                exact_evidence_spans=tuple(matched_spans),
                reason="span_too_short",
            )
        if type(ref.start) is not int or type(ref.end) is not int or ref.start < 0 or ref.end <= ref.start:
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="insufficient",
                exact_evidence_spans=tuple(matched_spans),
                reason="invalid_span_offsets",
            )
        block_match = None
        direct_block = block_by_id.get(ref.passage_id)
        if direct_block is not None:
            if ref.end <= len(direct_block.text) and _norm_nfkc(direct_block.text[ref.start:ref.end]) == span:
                block_match = direct_block
        else:
            for block in context.cited_blocks:
                if ref.end <= len(block.text) and _norm_nfkc(block.text[ref.start:ref.end]) == span:
                    block_match = block
                    break
        if block_match is None:
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="insufficient",
                exact_evidence_spans=tuple(matched_spans),
                reason="anchored_span_mismatch",
            )
        raw_slice = block_match.text[ref.start:ref.end]
        if _has_unsafe_unicode(raw_slice):
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="insufficient",
                exact_evidence_spans=tuple(matched_spans),
                reason="unsafe_block_slice",
            )
        matched_spans.append(_norm_nfkc(raw_slice))

    # 4. Ground claim_text negation polarity, numeric/comparator tokens & lexical terms against anchored spans.
    norm_claim = _norm_nfkc(claim.claim_text).translate(_APOSTROPHE_TRANS).lower()
    if claim.claim_type == "interpretation" and norm_claim.startswith("caveat:"):
        norm_claim = norm_claim[len("caveat:"):].strip()
    joined_source = " ".join(matched_spans).translate(_APOSTROPHE_TRANS).lower()
    claim_clauses = [cl.strip() for cl in _CLAUSE_SPLIT_RE.split(norm_claim) if cl.strip()] or [norm_claim]
    source_clauses: list[str] = []
    for raw_span in matched_spans:
        norm_span = raw_span.translate(_APOSTROPHE_TRANS).lower()
        parts = [cl.strip() for cl in _CLAUSE_SPLIT_RE.split(norm_span) if cl.strip()]
        source_clauses.extend(parts or [norm_span])
    source_clause_data = [
        (
            bool(_NEGATION_RE.search(scl)),
            [
                tok
                for tok in _TOKEN_RE.findall(scl)
                if (tok.isdigit() or len(tok) >= 3 or tok == "no") and tok not in _STOP_WORDS
            ],
            set(_NUMBER_RE.findall(scl)),
            set(_COMPARATOR_RE.findall(scl)),
        )
        for scl in source_clauses
    ]
    for cl in claim_clauses:
        cl_neg = bool(_NEGATION_RE.search(cl))
        cl_tokens = [
            tok
            for tok in _TOKEN_RE.findall(cl)
            if (tok.isdigit() or len(tok) >= 3 or tok == "no") and tok not in _STOP_WORDS
        ]
        cl_token_set = set(cl_tokens)
        best_neg, best_tokens, best_numbers, best_comparators = max(
            source_clause_data,
            key=lambda item: len((cl_token_set & set(item[1])) - {"no"}),
        )
        best_token_set = set(best_tokens)
        if cl_neg != best_neg:
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="contradicted",
                exact_evidence_spans=tuple(matched_spans),
                reason="negation_polarity_mismatch",
            )
        if cl_tokens and not cl_token_set.issubset(best_token_set):
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="insufficient",
                exact_evidence_spans=tuple(matched_spans),
                reason="claim_terms_not_in_cited_source",
            )
        for num in _NUMBER_RE.findall(cl):
            if num not in best_numbers:
                return AtomicVerificationResult(
                    claim_id=claim.claim_id,
                    verdict="insufficient",
                    exact_evidence_spans=tuple(matched_spans),
                    reason="claim_numbers_not_in_cited_source",
                )
        for comp in _COMPARATOR_RE.findall(cl):
            if comp not in best_comparators:
                return AtomicVerificationResult(
                    claim_id=claim.claim_id,
                    verdict="insufficient",
                    exact_evidence_spans=tuple(matched_spans),
                    reason="claim_comparators_not_in_cited_source",
                )
        shared_set = cl_token_set & best_token_set
        if len(shared_set) >= 2:
            claim_pos: dict[str, int] = {}
            for idx, tok in enumerate(cl_tokens):
                if tok in shared_set:
                    claim_pos.setdefault(tok, idx)
            source_pos: dict[str, int] = {}
            for idx, tok in enumerate(best_tokens):
                if tok in shared_set:
                    source_pos.setdefault(tok, idx)
            unique_shared = list(claim_pos.keys())
            if len(unique_shared) >= 2:
                for i in range(len(unique_shared)):
                    for j in range(i + 1, len(unique_shared)):
                        a, b = unique_shared[i], unique_shared[j]
                        if (claim_pos[a] - claim_pos[b]) * (source_pos[a] - source_pos[b]) < 0:
                            return AtomicVerificationResult(
                                claim_id=claim.claim_id,
                                verdict="insufficient",
                                exact_evidence_spans=tuple(matched_spans),
                                reason="token_order_mismatch",
                            )
    claim_tokens = [
        tok for tok in _TOKEN_RE.findall(norm_claim)
        if (tok.isdigit() or len(tok) >= 3 or tok == "no") and tok not in _STOP_WORDS
    ]
    if not claim_tokens:
        return AtomicVerificationResult(
            claim_id=claim.claim_id,
            verdict="insufficient",
            exact_evidence_spans=tuple(matched_spans),
            reason="claim_has_no_verifiable_terms",
        )
    source_tokens = set(_TOKEN_RE.findall(joined_source))
    unsupported_tokens = [tok for tok in claim_tokens if tok not in source_tokens]
    if unsupported_tokens:
        return AtomicVerificationResult(
            claim_id=claim.claim_id,
            verdict="insufficient",
            exact_evidence_spans=tuple(matched_spans),
            reason="claim_terms_not_in_cited_source",
        )

    return AtomicVerificationResult(
        claim_id=claim.claim_id,
        verdict="supported",
        exact_evidence_spans=tuple(matched_spans),
        reason="exact_quote_and_claim_verified",
    )


VERIFIER_CODE_SHA256 = hashlib.sha256(
    (
        inspect.getsource(_has_unsafe_unicode)
        + inspect.getsource(_norm_nfkc)
        + inspect.getsource(default_quote_claim_verifier)
        + repr((
            VERIFIER_ID,
            MIN_SPAN_LEN,
            _SPACE_RE.pattern,
            _TOKEN_RE.pattern,
            _CLAUSE_SPLIT_RE.pattern,
            _NUMBER_RE.pattern,
            _COMPARATOR_RE.pattern,
            _NEGATION_RE.pattern,
            sorted(_APOSTROPHE_TRANS.items()),
            sorted(_LINE_BREAK_CONTROLS),
            sorted(_STOP_WORDS),
        ))
    ).encode("utf-8")
).hexdigest()


def _is_non_bool_int(value: object) -> bool:
    return type(value) is int


def load_t57_receipt_file(path_str: str) -> T57EvaluationReceipt | None:
    """Safely load a bounded, non-symlink, verifier-bound T57 receipt JSON file."""
    if type(path_str) is not str or not path_str.strip() or "\x00" in path_str:
        return None
    candidate = Path(path_str.strip())
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    if not _parents_symlink_free(candidate):
        return None
    try:
        lstat_res = os.lstat(candidate)
        if stat.S_ISLNK(lstat_res.st_mode) or not stat.S_ISREG(lstat_res.st_mode):
            return None
        if (lstat_res.st_mode & 0o022) != 0 or lstat_res.st_uid not in (0, os.geteuid()):
            return None
        if lstat_res.st_size <= 0 or lstat_res.st_size > MAX_T57_RECEIPT_BYTES:
            return None
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(candidate, flags)
        try:
            fstat_res = os.fstat(fd)
            if (fstat_res.st_dev, fstat_res.st_ino) != (lstat_res.st_dev, lstat_res.st_ino):
                return None
            if not stat.S_ISREG(fstat_res.st_mode) or (fstat_res.st_mode & 0o022) != 0:
                return None
            if fstat_res.st_uid not in (0, os.geteuid()):
                return None
            if fstat_res.st_size <= 0 or fstat_res.st_size > MAX_T57_RECEIPT_BYTES:
                return None
            raw = _read_bounded_fd(fd, MAX_T57_RECEIPT_BYTES)
        finally:
            os.close(fd)
        if raw is None:
            return None
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_pairs_hook,
            parse_constant=_reject_json_constant,
        )
        if type(data) is not dict or set(data.keys()) != _REQUIRED_RECEIPT_KEYS:
            return None
        if data["verifier_id"] != VERIFIER_ID or data["verifier_sha256"] != VERIFIER_CODE_SHA256:
            return None
        if type(data["outcomes"]) is not list or type(data["blocking_reasons"]) is not list:
            return None
        if not all(type(r) is str for r in data["blocking_reasons"]):
            return None
        for int_key in (
            "schema_version", "total_cases", "matched_cases", "false_accepts",
            "false_rejections", "abstentions", "verdict_mismatches",
        ):
            if not _is_non_bool_int(data[int_key]) or data[int_key] < 0:
                return None
        for bool_key in (
            "is_human_frozen_gold", "all_required_categories_covered",
            "all_cases_matched", "adoption_eligible",
        ):
            if type(data[bool_key]) is not bool:
                return None
        outcomes = []
        for item in data["outcomes"]:
            if type(item) is not dict or set(item.keys()) != _REQUIRED_OUTCOME_KEYS:
                return None
            outcomes.append(
                T57CaseOutcome(
                    case_id=item["case_id"],
                    category=item["category"],
                    expected_valid=item["expected_valid"],
                    actual_valid=item["actual_valid"],
                    expected_verdict=item["expected_verdict"],
                    actual_verdict=item["actual_verdict"],
                    matched=item["matched"],
                    disposition_kind=item["disposition_kind"],
                )
            )
        return T57EvaluationReceipt(
            schema_version=data["schema_version"],
            evaluation_id=data["evaluation_id"],
            is_human_frozen_gold=data["is_human_frozen_gold"],
            total_cases=data["total_cases"],
            matched_cases=data["matched_cases"],
            false_accepts=data["false_accepts"],
            false_rejections=data["false_rejections"],
            abstentions=data["abstentions"],
            all_required_categories_covered=data["all_required_categories_covered"],
            all_cases_matched=data["all_cases_matched"],
            adoption_eligible=data["adoption_eligible"],
            outcomes=tuple(outcomes),
            blocking_reasons=tuple(data["blocking_reasons"]),
            receipt_digest=data["receipt_digest"],
            verdict_mismatches=data["verdict_mismatches"],
        )
    except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError, RecursionError):
        return None


def _sanitize_meta(value: object, secrets: tuple[str, ...], *, max_len: int = 120) -> str:
    if type(value) is not str:
        return ""
    chars = []
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F or ch in _LINE_BREAK_CONTROLS:
            chars.append(" ")
        elif unicodedata.category(ch) == "Cf":
            continue
        else:
            chars.append(ch)
    cleaned = _SPACE_RE.sub(" ", "".join(chars)).strip()
    for secret in secrets:
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
        if secret and len(secret) >= 16:
            prefix = secret[:12]
            if prefix in cleaned:
                cleaned = cleaned.replace(prefix, "[REDACTED]")
    for pattern in _GENERIC_SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned[:max_len]


def _collect_secrets(credential: Any, env: Mapping[str, str]) -> tuple[str, ...]:
    items = [
        getattr(credential, "api_key", None),
        getattr(credential, "caller_token", None),
        env.get("API_SECRET_KEY"),
        env.get("GEMINI_API_KEY"),
        env.get("OPENROUTER_API_KEY"),
        env.get("TECHPULSE_BOOTSTRAP_TOKEN"),
        env.get("TECHPULSE_MFA_ENCRYPTION_KEY"),
        env.get("TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY"),
        env.get("TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT"),
    ]
    cleaned = [s.strip() for s in items if isinstance(s, str) and len(s.strip()) >= 8]
    return tuple(dict.fromkeys(cleaned))


def _sanitize_usage(raw_usage: object) -> dict[str, int] | None:
    if type(raw_usage) is not dict:
        return None
    sanitized: dict[str, int] = {}
    for key in _USAGE_ALLOWED_INT_FIELDS:
        val = raw_usage.get(key)
        if type(val) is int and val >= 0:
            sanitized[key] = val
    return sanitized or None


def _sanitize_cost_usd(raw_cost: object) -> str | None:
    if raw_cost is None or type(raw_cost) is bool:
        return None
    try:
        dec = Decimal(str(raw_cost).strip())
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return str(dec)


def _format_event_row(event: Mapping[str, Any], secrets: tuple[str, ...]) -> dict[str, Any]:
    raw_text = event.get("text")
    return {
        "attempt_id": _sanitize_meta(event.get("attempt_id"), secrets, max_len=160),
        "sequence": event.get("sequence"),
        "kind": _sanitize_meta(event.get("kind"), secrets, max_len=64),
        "stage": _sanitize_meta(event.get("stage"), secrets, max_len=64),
        "status": _sanitize_meta(event.get("status"), secrets, max_len=64),
        "reason": _sanitize_meta(event.get("reason") or "", secrets, max_len=160),
        "observed_at_utc": _sanitize_meta(event.get("observed_at_utc"), secrets, max_len=64),
        "text": _sanitize_meta(raw_text, secrets, max_len=400) if raw_text is not None else None,
    }


def _provider_summary(record: Any, usage: dict[str, Any] | None, secrets: tuple[str, ...]) -> str:
    provider = _sanitize_meta(record.actual_provider or "unknown", secrets, max_len=40) or "unknown"
    parts = [f"provider={provider}"]
    model = _sanitize_meta(record.actual_model or "", secrets, max_len=80)
    if model:
        parts.append(f"model={model}")
    finish = _sanitize_meta(record.finish_reason or "", secrets, max_len=40)
    if finish:
        parts.append(f"finish={finish}")
    if isinstance(usage, dict):
        in_tok = usage.get("input_tokens")
        out_tok = usage.get("output_tokens")
        if type(in_tok) is int and type(out_tok) is int:
            parts.append(f"tokens={in_tok}in/{out_tok}out")
    if record.actual_cost_usd:
        cost = _sanitize_meta(str(record.actual_cost_usd), secrets, max_len=24)
        if cost:
            parts.append(f"cost=${cost}")
    return " · ".join(parts)


async def execute_episode_chat(
    storage_dir: str | Path,
    *,
    episode_id: str,
    query: str,
    request_id: str | None = None,
    attempt_id: str | None = None,
    client_idempotency_key: str | None = None,
    environ: Mapping[str, str] | None = None,
    transport: Any = None,
    price_override: ProviderPrice | None = None,
    t57_receipt_override: T57EvaluationReceipt | None = None,
    claim_verifier: Callable[[AtomicVerificationContext], AtomicVerificationResult] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run one fail-closed TP18/TP19/TP20 grounded chat turn for ``episode_id``."""
    env = os.environ if environ is None else environ
    try:
        deployment_profile = parse_deployment_profile(env)
    except ValueError:
        return 503, {"detail": _UNAPPROVED_DETAIL}

    state_root = Path(storage_dir) / "state"
    if not state_root.is_dir():
        return 503, {"detail": _UNAPPROVED_DETAIL}

    req_id = (request_id or "").strip() or f"req-{uuid.uuid4().hex}"
    att_id = (attempt_id or "").strip() or f"{req_id}:attempt-1"
    idem_key = (client_idempotency_key or "").strip() or req_id

    try:
        with StateStore.open(state_root) as store:
            evidence_store = EvidenceStore(store)
            settings_service = SettingsService(storage_dir)
            settings_payload = settings_service.read(environ=env)
            config = settings_payload.get("config") if isinstance(settings_payload, dict) else None
            provider = config.get("chat_provider", "gemini") if isinstance(config, dict) else "gemini"
            if provider not in ("gemini", "openrouter"):
                return 503, {"detail": _UNAPPROVED_DETAIL}

            credential = settings_service.resolve_provider_credential(provider, environ=env)
            if deployment_profile == "public" and credential.source != "keygate":
                return 503, {"detail": _PUBLIC_KEYGATE_DETAIL}
            if not credential.available:
                return 503, {"detail": _UNAPPROVED_DETAIL}

            credential_override = {
                "source": credential.source,
                "status": credential.status,
                "credential_revision": credential.credential_revision,
            }
            if credential.reason is not None:
                credential_override["reason"] = credential.reason

            conversation = read_chat_conversation(store, episode_id)
            request = build_grounded_chat_request(
                request_id=req_id,
                attempt_id=att_id,
                client_idempotency_key=idem_key,
                episode_id=episode_id,
                question=query,
                state_store=store,
                evidence_store=evidence_store,
                settings_source=settings_payload,
                completed_history=conversation.completed_turns,
                credential_override=credential_override,
            )

            snapshot = request.settings_snapshot
            if (
                request.status == "dispatch_blocked"
                or snapshot is None
                or snapshot.selected_model_status != "approved"
                or not snapshot.approved_chat_available
            ):
                return 503, {"detail": _UNAPPROVED_DETAIL}
            if request.status in ("grounding_unavailable", "clarification_required", "input_budget_exceeded", "invalid_request"):
                return 200, {
                    "status": request.status,
                    "reason": request.blocking_reason,
                    "episode_id": request.episode_id,
                    "request_id": request.request_id,
                    "attempt_id": request.attempt_id,
                    "message": _STATUS_MESSAGES.get(request.status, "Chat request cannot be dispatched."),
                }

            price = (
                price_override
                if price_override is not None
                else resolve_configured_chat_price(snapshot, env)
            )
            receipt = (
                t57_receipt_override
                if t57_receipt_override is not None
                else load_t57_receipt_file(env.get("TECHPULSE_CHAT_T57_RECEIPT_FILE", ""))
            )
            if price is None or receipt is None:
                return 503, {"detail": _UNAPPROVED_DETAIL}

            plan = plan_provider_call(request, credential, price)
            if not plan.allowed:
                if plan.refusal_category in ("admission", "credential", "price"):
                    return 503, {"detail": _UNAPPROVED_DETAIL}
                return 200, {
                    "status": "preflight_refused",
                    "reason": plan.refusal_reason,
                    "episode_id": request.episode_id,
                    "request_id": request.request_id,
                    "attempt_id": request.attempt_id,
                }

            units = []
            for _article_id, version_id in request.bound_unit_versions:
                try:
                    units.append(evidence_store.read(version_id))
                except EvidenceUnavailable:
                    return 200, {
                        "status": "grounding_unavailable",
                        "reason": "bound_source_unit_unavailable",
                        "episode_id": request.episode_id,
                        "request_id": request.request_id,
                        "attempt_id": request.attempt_id,
                        "message": _STATUS_MESSAGES["grounding_unavailable"],
                    }

            secrets = _collect_secrets(credential, env)
            validator = build_chat_answer_validator(
                units=tuple(units),
                claim_verifier=claim_verifier or default_quote_claim_verifier,
                t57_receipt=receipt,
            )
            record = await run_chat_attempt(
                store,
                request,
                plan,
                credential,
                validator,
                transport=transport,
            )
            raw_events = store.read_chat_events(record.attempt_id)
            events = [_format_event_row(ev, secrets) for ev in raw_events]
            usage = None
            if record.usage_json:
                try:
                    usage = _sanitize_usage(json.loads(record.usage_json))
                except (TypeError, ValueError, RecursionError):
                    usage = None
            safe_cost = _sanitize_cost_usd(record.actual_cost_usd)
            safe_provider = _sanitize_meta(record.actual_provider or "", secrets, max_len=40) or None
            safe_model = _sanitize_meta(record.actual_model or "", secrets, max_len=80) or None
            safe_finish = _sanitize_meta(record.finish_reason or "", secrets, max_len=40) or None
            safe_reason = _sanitize_meta(record.terminal_reason or "", secrets, max_len=160)
            summary = _provider_summary(record, usage, secrets)

            if record.state == "complete" and record.answer_json:
                answer_obj = json.loads(record.answer_json)
                claims = answer_obj.get("claims") or []
                citations = [
                    ref
                    for claim in claims
                    if isinstance(claim, dict)
                    for ref in (claim.get("citations") or [])
                    if isinstance(ref, dict)
                ]
                cited_passage_ids = sorted(
                    {ref.get("passage_id") for ref in citations if type(ref.get("passage_id")) is str}
                )
                return 200, {
                    "status": "answered",
                    "turn_id": record.attempt_id,
                    "attempt_id": record.attempt_id,
                    "request_id": record.request_id,
                    "episode_id": record.episode_id,
                    "answer": answer_obj.get("answer_text", ""),
                    "answer_explanation": answer_obj.get("explanation"),
                    "claims": claims,
                    "citations": citations,
                    "cited_passages": cited_passage_ids,
                    "events": events,
                    "provider_summary": summary,
                    "actual_provider": safe_provider,
                    "actual_model": safe_model,
                    "finish_reason": safe_finish,
                    "usage": usage,
                    "actual_cost_usd": safe_cost,
                    "terminal_reason": safe_reason,
                }

            return 200, {
                "status": record.state,
                "attempt_id": record.attempt_id,
                "request_id": record.request_id,
                "episode_id": record.episode_id,
                "terminal_reason": safe_reason,
                "events": events,
                "provider_summary": summary,
                "actual_provider": safe_provider,
                "actual_model": safe_model,
                "finish_reason": safe_finish,
                "usage": usage,
                "actual_cost_usd": safe_cost,
                "message": f"Chat attempt ended ({record.state}: {safe_reason}). No partial draft was accepted.",
            }
    except (OSError, SettingsIntegrityError, StoreIntegrityError, ValueError):
        return 503, {"detail": _UNAPPROVED_DETAIL}
