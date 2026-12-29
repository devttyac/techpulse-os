"""Fail-closed runtime wiring for TP12/TP16/TP17/TP21 PublicationStages.

Never forges human-frozen T57EvaluationReceipt or non-synthetic
TTSPinEvaluationReceipt objects, never falls back to legacy Host A/B narration
or domain audio, and enforces hardened bounded file/JSON loading plus
deterministic claim/citation verification before committing any episode.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import hmac
import inspect
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Mapping
import unicodedata

from src.acquisition.homelab_fetch import (
    fetch_and_extract_homelab_batch,
    is_homelab_general_fetch_enabled,
)
from src.audio_contracts import (
    TTSPinEvaluationReceipt,
    sanitize_failure_reason,
    validate_tts_pin_receipt,
)
from src.curation.assessment import assess_curation_candidates
from src.curation.candidate import (
    CANDIDATE_SCHEMA_VERSION,
    CandidateResourceEnvelope,
    LocalCandidateBinding,
)
from src.curation.eligibility import evaluate_curation_batch
from src.curation.history import EventDossier, HistorySnapshot, PairComparisonResult
from src.curation.ranking import DEFAULT_MAX_PER_PRIMARY, select_ranked_candidates
from src.curation.semantic import SemanticChunkAssessment
from src.evidence_contracts import (
    SourceUnit,
    original_publication_event,
    validate_source_unit,
)
from src.evidence_store import EvidenceStore, EvidenceUnavailable
from src.run_coordinator import FrozenWindow, capture_zone_rules, frozen_window
from src.generation.briefing import _validate_t57_gate, generate_domain_briefings
from src.generation.briefing_contracts import (
    ALLOWED_PRIMARY_DOMAINS,
    BriefingDraft,
    BriefingSelectionInput,
    BriefingTakeawayDraft,
    InterviewAngleDraft,
    PracticalImplicationDraft,
)
from src.generation.narration import generate_episode_narration
from src.generation.studio_voiceover import (
    StudioVoiceoverRenderer,
    is_studio_voiceover_enabled,
)
from src.generation.narration_contracts import (
    CueAlignmentContract,
    EpisodeNarrationDraft,
    NarrationEpisodeRequest,
    NarrationGenerationFailure,
    NarrationSegmentDraft,
    NarrationSourceInput,
    NarrationStoryDraft,
    NarrationStoryPlan,
)
from src.generation.support_contracts import (
    AtomicVerificationContext,
    AtomicVerificationResult,
    CitationRef,
    ClaimUnit,
    T57CaseOutcome,
    T57EvaluationReceipt,
)
from src.publication_pipeline import (
    AcquisitionResult,
    CurationResult,
    GenerationRequest,
    GenerationResult,
    PublicationStages,
)
from src.tts_engine import render_episode_main_audio


GENERATION_T57_RECEIPT_ENV_VAR = "TECHPULSE_GENERATION_T57_RECEIPT_FILE"
CHAT_T57_RECEIPT_ENV_VAR = "TECHPULSE_CHAT_T57_RECEIPT_FILE"
TTS_PIN_RECEIPT_ENV_VAR = "TECHPULSE_TTS_PIN_RECEIPT_FILE"
TTS_EXPECTED_WHEEL_SHA256_ENV_VAR = "TECHPULSE_TTS_EXPECTED_WHEEL_SHA256"

EXPECTED_TTS_PACKAGE_NAME = "edge-tts"
EXPECTED_TTS_PACKAGE_VERSION = "7.4.2"
DEFAULT_PRESENTER_NAME = "Alex Mercer"
DEFAULT_VOICE_ID = "en-US-AndrewNeural"

GENERATOR_ID = "tp16-tp17-deterministic-grounded-runtime-v1"
VERIFIER_ID = "tp20-deterministic-quote-attribution-verifier-v1"

MAX_ACQUIRED_UNITS = 24
MAX_T57_RECEIPT_BYTES = 128 * 1024
MAX_TTS_PIN_RECEIPT_BYTES = 16 * 1024
MIN_SPAN_LEN = 8
MAX_TAKEAWAYS_PER_ARTICLE = 3

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_SPACE_RE = re.compile(r"\s+")
_MARKUP_TAG_RE = re.compile(r"<[^>]*>")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_REF_IMAGE_RE = re.compile(r"!\[[^\]]*\]\[[^\]]*\]")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_ACTIVE_VECTOR_RE = re.compile(
    r"<\s*/?\s*[a-zA-Z!/?]|!\[[^\]]*\]\([^)]*\)|!\[[^\]]*\]\[[^\]]*\]|\b(?:javascript|vbscript|data):",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CURATOR_BINDING_VERSION = "deterministic-runtime-curator-v2"
_DOMAIN_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sec", (
        r"security", r"vulnerability", r"vulnerabilities", r"cve(?:-\d{4}-\d+)?",
        r"cryptograph\w*", r"hardening", r"exploit\w*", r"authentication",
        r"authorization", r"auth[nz]", r"oauth\w*", r"privacy", r"threat\w*",
        r"zero[- ]trust", r"ransomware", r"malware", r"phishing", r"encryption",
    )),
    ("ai", (
        r"model(?:s)?", r"llm(?:s)?", r"inference", r"ai\s+agent(?:s)?",
        r"agentic", r"embedding(?:s)?", r"neural", r"fine[- ]tun\w*",
        r"prompt(?:s|ing)?", r"transformer(?:s)?", r"diffusion", r"rag",
    )),
    ("data", (
        r"database(?:s)?", r"warehouse", r"lakehouse", r"data\s+pipeline(?:s)?",
        r"sql", r"compaction", r"kafka", r"spark", r"parquet", r"query\s+engine",
        r"olap", r"postgres\w*", r"storage\s+engine(?:s)?", r"backfill(?:s)?",
    )),
    ("finops", (
        r"finops", r"cost\s+optimi\w*", r"pricing", r"gpu\s+reservation(?:s)?",
        r"billing", r"utilization", r"cloud\s+spend", r"unit\s+economics",
    )),
    ("gov", (
        r"governance", r"compliance", r"regulation(?:s)?", r"regulatory",
        r"audit(?:s|ing)?", r"ai\s+policy", r"security\s+policy",
        r"governance\s+policy", r"license(?:s|ing)?",
        r"mas\s+(?:feat|trm|ai|rmg|notice|guideline\w*)",
        r"nist\s+(?:ai|sp|csf|800)", r"iso\s+27001", r"gdpr", r"pdpa",
    )),
    ("devops", (
        r"kubernetes", r"docker", r"ci/cd", r"observability", r"sre",
        r"deployment(?:s)?", r"container(?:s)?", r"terraform", r"helm",
        r"prometheus", r"opentelemetry", r"incident\s+response",
    )),
    ("cloud", (
        r"azure", r"aws", r"gcp", r"multi-region", r"serverless", r"cdn",
        r"bgp", r"dns", r"vpc", r"cloud\s+provider(?:s)?",
    )),
)
_DOMAIN_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (domain_id, re.compile(r"\b(?:" + "|".join(patterns) + r")\b", re.IGNORECASE))
    for domain_id, patterns in _DOMAIN_KEYWORDS
)
_CURATOR_BINDING_DIGEST = hashlib.sha256(
    (
        _CURATOR_BINDING_VERSION
        + ":"
        + json.dumps(
            [(d, list(p)) for d, p in _DOMAIN_KEYWORDS],
            sort_keys=True,
            separators=(",", ":"),
        )
    ).encode("utf-8")
).hexdigest()
_EVENT_OVERLAP_JACCARD_MIN = 0.6
_EVENT_OVERLAP_SHARED_MIN = 3
_CLAUSE_SPLIT_RE = re.compile(
    r"[;!?\u2012\u2013\u2014\u2015]+|(?<![0-9])[.,:]+|[.,:]+(?![0-9])|--|\s-\s|"
    r"\b(?:but|yet|however|while|although|whereas|though|unlike|instead)\b"
)
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?%?")
_COMPARATOR_RE = re.compile(r"(?:>=|<=|!=|<|>)")
_APOSTROPHE_TRANS = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'"})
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
_LINE_BREAK_CONTROLS = frozenset({"\u0085", "\u2028", "\u2029"})

_REQUIRED_T57_KEYS = frozenset({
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
    "verifier_binding_sha256",
})
_REQUIRED_T57_OUTCOME_KEYS = frozenset({
    "case_id",
    "category",
    "expected_valid",
    "actual_valid",
    "expected_verdict",
    "actual_verdict",
    "matched",
    "disposition_kind",
})
_REQUIRED_TTS_PIN_KEYS = frozenset({
    "schema_version",
    "evaluation_id",
    "package_name",
    "package_version",
    "wheel_sha256",
    "license_spdx",
    "isolated_probe_passed",
    "probe_evidence_ref",
    "is_synthetic_fixture",
    "adoption_eligible",
    "blocking_reasons",
    "receipt_digest",
})


def _has_unsafe_unicode(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F or ch in _LINE_BREAK_CONTROLS:
            return True
        if unicodedata.category(ch) in ("Cf", "Co", "Cs"):
            return True
    return False


def _norm_nfkc(text: str) -> str:
    return _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", text or "")).strip()


def _is_non_bool_int(value: object) -> bool:
    return type(value) is int


def _no_duplicate_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate_json_key")
        obj[key] = value
    return obj


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid_json_constant:{token}")


def _open_file_safely_dirfd(candidate: Path) -> int | None:
    """Open leaf file via step-by-step O_DIRECTORY|O_NOFOLLOW dir_fd traversal checking st_uid/mode."""
    if not candidate.is_absolute() or ".." in candidate.parts or not candidate.name:
        return None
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
    allowed_uids = (0, os.geteuid())
    dir_fd = -1
    try:
        dir_fd = os.open(candidate.anchor, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
        root_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(root_st.st_mode) or root_st.st_uid not in allowed_uids:
            os.close(dir_fd)
            return None
        for part in candidate.parts[1:-1]:
            if not part or part in (".", ".."):
                os.close(dir_fd)
                return None
            next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
            pst = os.fstat(dir_fd)
            if not stat.S_ISDIR(pst.st_mode) or pst.st_uid not in allowed_uids:
                os.close(dir_fd)
                return None
            if (pst.st_mode & 0o022) != 0 and not (pst.st_mode & stat.S_ISVTX):
                os.close(dir_fd)
                return None
        leaf_fd = os.open(candidate.name, leaf_flags, dir_fd=dir_fd)
        os.close(dir_fd)
        return leaf_fd
    except OSError:
        if dir_fd >= 0:
            try:
                os.close(dir_fd)
            except OSError:
                pass
        return None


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


def _load_bounded_json_file(path_str: object, max_bytes: int) -> dict[str, Any] | None:
    """Safely read and strictly parse a bounded, root/owner-owned non-symlink JSON file."""
    if type(path_str) is not str or not path_str.strip() or "\x00" in path_str:
        return None
    candidate = Path(path_str.strip())
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    try:
        ls = os.lstat(candidate)
        if stat.S_ISLNK(ls.st_mode) or not stat.S_ISREG(ls.st_mode):
            return None
        if (ls.st_mode & 0o022) != 0 or ls.st_uid not in (0, os.geteuid()):
            return None
        if ls.st_size <= 0 or ls.st_size > max_bytes:
            return None
        fd = _open_file_safely_dirfd(candidate)
        if fd is None:
            return None
        try:
            fs = os.fstat(fd)
            if (fs.st_dev, fs.st_ino) != (ls.st_dev, ls.st_ino):
                return None
            if not stat.S_ISREG(fs.st_mode) or (fs.st_mode & 0o022) != 0:
                return None
            if fs.st_uid not in (0, os.geteuid()):
                return None
            if fs.st_size <= 0 or fs.st_size > max_bytes:
                return None
            raw = _read_bounded_fd(fd, max_bytes)
        finally:
            os.close(fd)
        if raw is None:
            return None
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_pairs_hook,
            parse_constant=_reject_json_constant,
        )
        return data if type(data) is dict else None
    except (OSError, UnicodeDecodeError, ValueError, TypeError, RecursionError):
        return None


def default_generation_claim_verifier(context: AtomicVerificationContext) -> AtomicVerificationResult:
    """Deterministic quote, attribution, clause, and lexical-grounding verifier (zero LLM calls)."""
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
        for block in context.cited_blocks:
            canonical_pid = f"{ref.version_id}:{block.block_id}:0:{len(block.text)}"
            if ref.passage_id == canonical_pid:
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

    norm_claim = _norm_nfkc(claim.claim_text).translate(_APOSTROPHE_TRANS).lower()
    if claim.claim_type == "interpretation" and norm_claim.startswith("caveat:"):
        norm_claim = norm_claim[len("caveat:"):].strip()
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
    if claim.claim_type == "fact" and context.adjacent_qualification_blocks:
        covered_caveats = set(claim.caveat_block_ids)
        missing_quals: list[str] = []
        for adj in context.adjacent_qualification_blocks:
            if adj.block_id in covered_caveats:
                continue
            scoped_match = any(
                f"{ref.article_id}@{ref.version_id}:{adj.block_id}" in covered_caveats
                for ref in claim.citations
            )
            if not scoped_match:
                missing_quals.append(adj.block_id)
        if missing_quals:
            return AtomicVerificationResult(
                claim_id=claim.claim_id,
                verdict="insufficient",
                exact_evidence_spans=tuple(matched_spans),
                lost_qualifications=tuple(missing_quals),
                reason="missing_adjacent_qualification",
            )
    return AtomicVerificationResult(
        claim_id=claim.claim_id,
        verdict="supported",
        exact_evidence_spans=tuple(matched_spans),
        reason="exact_quote_and_claim_verified",
    )


GENERATION_VERIFIER_CODE_SHA256 = hashlib.sha256(
    (
        inspect.getsource(_has_unsafe_unicode)
        + inspect.getsource(_norm_nfkc)
        + inspect.getsource(default_generation_claim_verifier)
        + repr((
            VERIFIER_ID,
            MIN_SPAN_LEN,
            (_SPACE_RE.pattern, _SPACE_RE.flags),
            (_TOKEN_RE.pattern, _TOKEN_RE.flags),
            (_CLAUSE_SPLIT_RE.pattern, _CLAUSE_SPLIT_RE.flags),
            (_NUMBER_RE.pattern, _NUMBER_RE.flags),
            (_COMPARATOR_RE.pattern, _COMPARATOR_RE.flags),
            (_NEGATION_RE.pattern, _NEGATION_RE.flags),
            sorted(_APOSTROPHE_TRANS.items()),
            sorted(_LINE_BREAK_CONTROLS),
            sorted(_STOP_WORDS),
        ))
    ).encode("utf-8")
).hexdigest()


def _sanitize_spoken_plain_text(text: str) -> str:
    """Neutralize XML/SSML markup (after NFKC) and reject unsafe Unicode prior to TTS synthesis."""
    if type(text) is not str or _has_unsafe_unicode(text):
        raise ValueError("unsafe_spoken_text")
    normalized = _norm_nfkc(text)
    cleaned = _MARKUP_TAG_RE.sub(" ", normalized).replace("<", " ").replace(">", " ")
    cleaned = _norm_nfkc(cleaned)
    if not cleaned or _has_unsafe_unicode(cleaned):
        raise ValueError("unsafe_spoken_text")
    return cleaned


def compute_t57_verifier_binding_sha256(
    verifier_id: str,
    verifier_sha256: str,
    receipt_digest: str,
) -> str:
    """Bind external verifier metadata to receipt_digest to prevent sibling relabeling."""
    payload = json.dumps(
        {
            "receipt_digest": receipt_digest,
            "verifier_id": verifier_id,
            "verifier_sha256": verifier_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def load_t57_receipt_file(path_str: object) -> T57EvaluationReceipt | None:
    """Safely load a bounded, non-symlink, verifier-bound, human-frozen T57 receipt JSON file."""
    data = _load_bounded_json_file(path_str, MAX_T57_RECEIPT_BYTES)
    if data is None or set(data.keys()) != _REQUIRED_T57_KEYS:
        return None
    if data["verifier_id"] != VERIFIER_ID or data["verifier_sha256"] != GENERATION_VERIFIER_CODE_SHA256:
        return None
    if type(data["evaluation_id"]) is not str or not data["evaluation_id"].strip() or _has_unsafe_unicode(data["evaluation_id"]):
        return None
    if type(data["receipt_digest"]) is not str or not _SHA256_RE.fullmatch(data["receipt_digest"]):
        return None
    if type(data["verifier_binding_sha256"]) is not str or not _SHA256_RE.fullmatch(data["verifier_binding_sha256"]):
        return None
    expected_binding = compute_t57_verifier_binding_sha256(
        data["verifier_id"],
        data["verifier_sha256"],
        data["receipt_digest"],
    )
    if not hmac.compare_digest(data["verifier_binding_sha256"], expected_binding):
        return None
    if type(data["outcomes"]) is not list or type(data["blocking_reasons"]) is not list:
        return None
    if not all(type(r) is str and not _has_unsafe_unicode(r) for r in data["blocking_reasons"]):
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
        if type(item) is not dict or set(item.keys()) != _REQUIRED_T57_OUTCOME_KEYS:
            return None
        if (
            type(item["case_id"]) is not str or _has_unsafe_unicode(item["case_id"])
            or type(item["category"]) is not str or _has_unsafe_unicode(item["category"])
            or type(item["expected_valid"]) is not bool
            or type(item["actual_valid"]) is not bool
            or type(item["expected_verdict"]) is not str or _has_unsafe_unicode(item["expected_verdict"])
            or type(item["actual_verdict"]) is not str or _has_unsafe_unicode(item["actual_verdict"])
            or type(item["matched"]) is not bool
            or type(item["disposition_kind"]) is not str or _has_unsafe_unicode(item["disposition_kind"])
        ):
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
    receipt = T57EvaluationReceipt(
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
    ok, _reason = _validate_t57_gate(receipt, require_human_frozen_t57=True)
    return receipt if ok else None


def load_generation_t57_receipt(environ: Mapping[str, str]) -> T57EvaluationReceipt | None:
    """Load explicit TECHPULSE_GENERATION_T57_RECEIPT_FILE only (no chat fallback)."""
    path_str = environ.get(GENERATION_T57_RECEIPT_ENV_VAR, "").strip()
    if not path_str:
        return None
    return load_t57_receipt_file(path_str)


def load_tts_pin_receipt_file(
    path_str: object,
    *,
    expected_wheel_sha256: str | None = None,
) -> TTSPinEvaluationReceipt | None:
    """Safely load and validate a non-synthetic edge-tts==7.4.2 TTSPinEvaluationReceipt."""
    if expected_wheel_sha256 is None or not _SHA256_RE.fullmatch(expected_wheel_sha256):
        return None
    data = _load_bounded_json_file(path_str, MAX_TTS_PIN_RECEIPT_BYTES)
    if data is None or set(data.keys()) != _REQUIRED_TTS_PIN_KEYS:
        return None
    if type(data["blocking_reasons"]) is not list or not all(
        type(r) is str and not _has_unsafe_unicode(r) for r in data["blocking_reasons"]
    ):
        return None
    for str_key in ("evaluation_id", "package_name", "package_version", "wheel_sha256", "license_spdx", "probe_evidence_ref", "receipt_digest"):
        if type(data[str_key]) is not str or _has_unsafe_unicode(data[str_key]):
            return None
    if not _is_non_bool_int(data["schema_version"]):
        return None
    try:
        receipt = TTSPinEvaluationReceipt(
            schema_version=data["schema_version"],
            evaluation_id=data["evaluation_id"],
            package_name=data["package_name"],
            package_version=data["package_version"],
            wheel_sha256=data["wheel_sha256"],
            license_spdx=data["license_spdx"],
            isolated_probe_passed=data["isolated_probe_passed"],
            probe_evidence_ref=data["probe_evidence_ref"],
            is_synthetic_fixture=data["is_synthetic_fixture"],
            adoption_eligible=data["adoption_eligible"],
            blocking_reasons=tuple(data["blocking_reasons"]),
            receipt_digest=data["receipt_digest"],
        )
    except (TypeError, ValueError):
        return None
    ok, _reason = validate_tts_pin_receipt(
        receipt,
        expected_package_name=EXPECTED_TTS_PACKAGE_NAME,
        expected_package_version=EXPECTED_TTS_PACKAGE_VERSION,
        expected_wheel_sha256=expected_wheel_sha256,
    )
    return receipt if ok else None


def load_tts_pin_receipt(environ: Mapping[str, str]) -> TTSPinEvaluationReceipt | None:
    path_str = environ.get(TTS_PIN_RECEIPT_ENV_VAR, "").strip()
    expected_sha = environ.get(TTS_EXPECTED_WHEEL_SHA256_ENV_VAR, "").strip().lower()
    if not path_str or not _SHA256_RE.fullmatch(expected_sha):
        return None
    return load_tts_pin_receipt_file(path_str, expected_wheel_sha256=expected_sha)


def _coverage_key(unit: SourceUnit) -> str:
    return f"cov:{unit.article_id}:{unit.version_id}"


def _sanitize_plain_display_text(text: str) -> str:
    """Strip HTML tags, Markdown images/exfil links, and unsafe Unicode for plain-text fields."""
    if type(text) is not str or _has_unsafe_unicode(text):
        return ""
    cleaned = _norm_nfkc(text)
    cleaned = _MD_IMAGE_RE.sub(" ", cleaned)
    cleaned = _MD_REF_IMAGE_RE.sub(" ", cleaned)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _MARKUP_TAG_RE.sub(" ", cleaned).replace("<", " ").replace(">", " ")
    cleaned = _norm_nfkc(cleaned)
    return "" if _has_unsafe_unicode(cleaned) else cleaned


def _derive_article_title(unit: SourceUnit) -> str:
    for block in unit.blocks:
        if block.kind == "heading" and block.text.strip():
            title = _sanitize_plain_display_text(block.text)
            if title:
                return title[:160]
    for block in unit.blocks:
        if block.kind != "qualification" and block.text.strip():
            lead = _sanitize_plain_display_text(block.text)
            if lead:
                return lead[:96].rstrip()
    if re.fullmatch(r"hl-[0-9a-f]+", unit.article_id):
        return "Technical Article"
    raw_fallback = unit.article_id.replace("-", " ").replace("_", " ").title()
    fallback = _sanitize_plain_display_text(raw_fallback)
    return fallback[:160] or "Technical Article"


def _infer_primary_domain(unit: SourceUnit) -> str:
    """Score all non-qualification blocks using word-boundary regexes (heading weight 2x)."""
    scores: dict[str, int] = {}
    for block in unit.blocks:
        if block.kind == "qualification":
            continue
        weight = 2 if block.kind == "heading" else 1
        text = block.text or ""
        for domain_id, pattern in _DOMAIN_REGEXES:
            hits = len(pattern.findall(text))
            if hits:
                scores[domain_id] = scores.get(domain_id, 0) + hits * weight
    if scores:
        # Deterministic tie-break: highest score, then declared _DOMAIN_KEYWORDS order.
        order = {domain_id: idx for idx, (domain_id, _) in enumerate(_DOMAIN_KEYWORDS)}
        return min(scores.keys(), key=lambda d: (-scores[d], order.get(d, 999)))
    return "arch" if "arch" in ALLOWED_PRIMARY_DOMAINS else sorted(ALLOWED_PRIMARY_DOMAINS)[0]


def _list_admitted_version_ids_page(
    store: Any,
    *,
    after_artifact_id: str = "",
    limit: int = 256,
) -> tuple[list[str], str | None]:
    if after_artifact_id:
        rows = store._db.execute(
            "SELECT artifact_id FROM artifacts WHERE artifact_id GLOB 'source-unit:*' AND artifact_id > ? ORDER BY artifact_id ASC LIMIT ?",
            (after_artifact_id, limit),
        ).fetchall()
    else:
        rows = store._db.execute(
            "SELECT artifact_id FROM artifacts WHERE artifact_id GLOB 'source-unit:*' ORDER BY artifact_id ASC LIMIT ?",
            (limit,),
        ).fetchall()
    out: list[str] = []
    last_aid: str | None = None
    for (aid,) in rows:
        if isinstance(aid, str) and aid.startswith("source-unit:"):
            last_aid = aid
            vid = aid[len("source-unit:"):]
            if _SHA256_RE.fullmatch(vid):
                out.append(vid)
    next_cursor = last_aid if len(rows) >= limit and last_aid else None
    return out, next_cursor


def _valid_discovery_candidate(candidate: object) -> bool:
    if not isinstance(candidate, dict):
        return False
    if candidate.get("evidence_status") != "discovery_only":
        return False
    if type(candidate.get("sponsor")) is not bool or candidate.get("sponsor") is not False:
        return False
    return True


async def acquire_admitted_sources(
    context: Any,
    store: Any,
    diagnostics: Any,
    *,
    environ: Mapping[str, str] | None = None,
    t57_receipt_override: T57EvaluationReceipt | None = None,
    homelab_fetcher: Callable[..., Any] | None = None,
) -> AcquisitionResult:
    """Acquire uncovered, already-admitted immutable SourceUnits from StateStore."""
    _ = context
    env = os.environ if environ is None else environ
    # Fail closed with source_not_admitted until a valid generation T57 receipt is present
    # (unless explicit homelab opt-in mode is active).
    homelab_enabled = is_homelab_general_fetch_enabled(env)
    if not homelab_enabled and t57_receipt_override is None and load_generation_t57_receipt(env) is None:
        return AcquisitionResult("not_admitted", (), "source_not_admitted")
    evidence = EvidenceStore(store)
    prioritized_vids: list[str] = []
    if homelab_enabled and isinstance(diagnostics, dict):
        transient = diagnostics.get("_transient_candidates")
        discovery = diagnostics.get("discovery")
        raw_candidates = (
            transient
            if isinstance(transient, list)
            else (discovery.get("candidates") if isinstance(discovery, dict) else None)
        )
        if isinstance(raw_candidates, list):
            if raw_candidates:
                valid_candidates = [c for c in raw_candidates if _valid_discovery_candidate(c)]
                rejected_candidates = len(raw_candidates) - len(valid_candidates)
                fetched_pairs, batch_summary = await fetch_and_extract_homelab_batch(
                    valid_candidates,
                    fetch_fn=homelab_fetcher,
                    environ=env,
                )
                saved = 0
                duplicate = 0
                save_failed = 0
                for unit, raw_bytes in fetched_pairs:
                    try:
                        vid, created = evidence.save_homelab_unit(unit, raw_bytes, environ=env)
                    except (ValueError, EvidenceUnavailable, OSError):
                        save_failed += 1
                        continue
                    prioritized_vids.append(vid)
                    if created:
                        saved += 1
                    else:
                        duplicate += 1
                diagnostics["homelab_acquisition"] = {
                    **batch_summary,
                    "rejected_candidates": rejected_candidates,
                    "saved": saved,
                    "duplicate": duplicate,
                    "save_failed": save_failed,
                }
            else:
                diagnostics["homelab_acquisition"] = {
                    "enabled": True,
                    "attempted": 0,
                    "admitted": 0,
                    "rejected_candidates": 0,
                    "saved": 0,
                    "duplicate": 0,
                    "save_failed": 0,
                }
    uncovered: list[str] = []
    seen_vids: set[str] = set()
    seen_any = False

    # Prioritize newly fetched homelab units ahead of paging older artifacts so
    # accumulated stale uncovered units cannot starve current-run articles.
    for vid in prioritized_vids:
        if vid in seen_vids:
            continue
        seen_vids.add(vid)
        try:
            unit = validate_source_unit(evidence.read(vid, environ=env, allow_homelab=homelab_enabled))
            seen_any = True
            if store.coverage_owner(_coverage_key(unit)) is None:
                uncovered.append(unit.version_id)
        except (EvidenceUnavailable, ValueError, TypeError):
            continue
        if len(uncovered) >= MAX_ACQUIRED_UNITS:
            break

    cursor = ""
    for _page in range(16):
        if len(uncovered) >= MAX_ACQUIRED_UNITS:
            break
        try:
            version_ids, next_cursor = _list_admitted_version_ids_page(
                store,
                after_artifact_id=cursor,
                limit=256,
            )
        except Exception:
            return AcquisitionResult("failed", (), "source_discovery_failed")
        if not version_ids:
            if not next_cursor:
                break
            cursor = next_cursor
            continue
        for vid in version_ids:
            if vid in seen_vids:
                continue
            seen_vids.add(vid)
            try:
                unit = validate_source_unit(evidence.read(vid, environ=env, allow_homelab=homelab_enabled))
                seen_any = True
                if store.coverage_owner(_coverage_key(unit)) is None:
                    uncovered.append(unit.version_id)
            except (EvidenceUnavailable, ValueError, TypeError):
                continue
            if len(uncovered) >= MAX_ACQUIRED_UNITS:
                break
        if len(uncovered) >= MAX_ACQUIRED_UNITS or not next_cursor:
            break
        cursor = next_cursor
    if not seen_any or not uncovered:
        return AcquisitionResult("not_admitted", (), "source_not_admitted")
    return AcquisitionResult("admitted", tuple(uncovered), None)


def _is_within_window(unit: SourceUnit, context: Any) -> bool:
    """Fail closed on missing/unparseable dates; enforce lower_utc <= published <= started_utc."""
    try:
        event = original_publication_event(unit)
        raw_val = getattr(event, "raw_value", "") if event is not None else ""
        if not isinstance(raw_val, str) or not raw_val.strip():
            return False
        text = raw_val.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        lower_utc = getattr(context, "lower_utc", None)
        if lower_utc is not None and parsed < lower_utc:
            return False
        return parsed <= context.started_utc
    except (ValueError, TypeError, AttributeError):
        return False


def _runtime_curator_binding() -> LocalCandidateBinding:
    """Honest evaluation-only binding for the deterministic local curator."""
    return LocalCandidateBinding(
        schema_version=CANDIDATE_SCHEMA_VERSION,
        candidate_id=_CURATOR_BINDING_VERSION,
        model_id="deterministic-word-boundary-domain-router-v2",
        pinned_revision="v2",
        artifact_sha256=_CURATOR_BINDING_DIGEST,
        license_spdx="Apache-2.0",
        license_reviewed=True,
        runtime_package="stdlib",
        runtime_version="python3",
        inference_mode="non_thinking_text_only",
        max_context_tokens=131072,
        reserved_overhead_tokens=4096,
        resources=CandidateResourceEnvelope(
            max_ram_mb=256,
            max_cpu_threads=1,
            max_seconds_per_unit=5,
            max_paid_usd=0,
        ),
        evaluation_status="evaluation_only",
        production_adopted=False,
        paid_fallback_allowed=False,
    )


def _title_event_tokens(unit: SourceUnit) -> frozenset[str]:
    title = _derive_article_title(unit).lower()
    return frozenset(
        tok for tok in _TOKEN_RE.findall(title)
        if (tok.isdigit() or len(tok) >= 3) and tok not in _STOP_WORDS
    )


def _tokens_indicate_same_event(left: frozenset[str], right: frozenset[str]) -> bool:
    if len(left) < _EVENT_OVERLAP_SHARED_MIN or len(right) < _EVENT_OVERLAP_SHARED_MIN:
        return False
    shared = len(left & right)
    if shared < _EVENT_OVERLAP_SHARED_MIN:
        return False
    union = len(left | right)
    return (shared / union) >= _EVENT_OVERLAP_JACCARD_MIN if union else False


def _derive_event_groups(eligible_inputs: tuple[Any, ...] | list[Any]) -> dict[str, str]:
    """Cluster same-run articles covering identical or near-duplicate events."""
    items: list[tuple[str, frozenset[str]]] = []
    for inp in eligible_inputs:
        toks = _title_event_tokens(inp.unit)
        if len(toks) >= _EVENT_OVERLAP_SHARED_MIN:
            items.append((inp.article_id, toks))
    parent: dict[str, str] = {aid: aid for aid, _ in items}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(items)):
        aid_i, toks_i = items[i]
        for j in range(i + 1, len(items)):
            aid_j, toks_j = items[j]
            if _tokens_indicate_same_event(toks_i, toks_j):
                ri, rj = _find(aid_i), _find(aid_j)
                if ri != rj:
                    if ri < rj:
                        parent[rj] = ri
                    else:
                        parent[ri] = rj

    groups: dict[str, str] = {}
    rep_tokens: dict[str, set[str]] = {}
    for aid, toks in items:
        rep = _find(aid)
        rep_tokens.setdefault(rep, set()).update(toks)
    for aid, _toks in items:
        rep = _find(aid)
        groups[aid] = " ".join(sorted(rep_tokens[rep])[:12])
    return groups


def _derive_event_group_key(unit: SourceUnit) -> str | None:
    """Normalize heading tokens to deduplicate articles covering the same event."""
    tokens = sorted(_title_event_tokens(unit))
    if len(tokens) < _EVENT_OVERLAP_SHARED_MIN:
        return None
    return " ".join(tokens[:12])


def _load_retained_history_snapshot(
    store: Any,
    evidence: EvidenceStore,
    context: Any,
    *,
    environ: Mapping[str, str],
    allow_homelab: bool,
) -> HistorySnapshot:
    """Load real EventDossiers from active retained episodes; fail closed if unreadable."""
    hist_rev = f"run:{getattr(context, 'run_id', 'unknown')}"
    if not hasattr(store, "active_episode_ids") or not hasattr(store, "episode"):
        return HistorySnapshot(history_revision=hist_rev, history_complete=False, dossiers=())
    dossiers: list[EventDossier] = []
    history_complete = True
    try:
        ep_ids = tuple(store.active_episode_ids())
    except Exception:
        return HistorySnapshot(history_revision=hist_rev, history_complete=False, dossiers=())
    for ep_id in ep_ids:
        try:
            ep = store.episode(ep_id)
        except Exception:
            history_complete = False
            continue
        if not isinstance(ep, dict):
            history_complete = False
            continue
        artifact_ids = ep.get("artifacts") or ()
        for aid in artifact_ids:
            if not isinstance(aid, str) or not aid.startswith("source-unit:"):
                continue
            vid = aid[len("source-unit:"):]
            if not _SHA256_RE.fullmatch(vid):
                continue
            try:
                unit = validate_source_unit(evidence.read(vid, environ=environ, allow_homelab=allow_homelab))
            except EvidenceUnavailable:
                history_complete = False
                continue
            except (ValueError, TypeError):
                history_complete = False
                continue
            facts = tuple(
                b.text[:400] for b in unit.blocks if b.kind != "qualification" and b.text.strip()
            )[:3]
            if not facts:
                continue
            quals = tuple(
                b.text[:300] for b in unit.blocks if b.kind == "qualification" and b.text.strip()
            )[:3]
            lex = tuple(sorted(_title_event_tokens(unit))[:16])
            dossiers.append(
                EventDossier(
                    dossier_id=f"dossier:{ep_id}:{unit.article_id}:{unit.version_id}",
                    event_id=f"evt:{unit.article_id}",
                    episode_id=str(ep_id),
                    article_id=unit.article_id,
                    version_id=unit.version_id,
                    supported_facts=facts,
                    qualifications=quals,
                    lexical_terms=lex,
                    full_body_available=True,
                )
            )
    rev_digest = hashlib.sha256(
        "|".join(sorted(d.dossier_id for d in dossiers)).encode("utf-8")
    ).hexdigest()[:12]
    return HistorySnapshot(
        history_revision=f"{hist_rev}:hist-{rev_digest}",
        history_complete=history_complete,
        dossiers=tuple(dossiers),
    )


HOMELAB_WINDOW_DAYS_ENV_VAR = "TECHPULSE_HOMELAB_WINDOW_DAYS"
DEFAULT_HOMELAB_WINDOW_DAYS = 14
MIN_HOMELAB_WINDOW_DAYS = 7
MAX_HOMELAB_WINDOW_DAYS = 30


def resolve_curation_window_days(environ: Mapping[str, str] | None = None) -> int:
    """Resolve curation freshness window in days (always 7 outside homelab general fetch)."""
    env = os.environ if environ is None else environ
    if not is_homelab_general_fetch_enabled(env):
        return 7
    raw = env.get(HOMELAB_WINDOW_DAYS_ENV_VAR)
    if raw is None or (type(raw) is str and not raw.strip()):
        return DEFAULT_HOMELAB_WINDOW_DAYS
    if type(raw) is not str:
        return DEFAULT_HOMELAB_WINDOW_DAYS
    cleaned = raw.strip()
    if not re.fullmatch(r"[+-]?[0-9]+", cleaned):
        return DEFAULT_HOMELAB_WINDOW_DAYS
    parsed = int(cleaned)
    if parsed < MIN_HOMELAB_WINDOW_DAYS or parsed > MAX_HOMELAB_WINDOW_DAYS:
        return max(MIN_HOMELAB_WINDOW_DAYS, min(MAX_HOMELAB_WINDOW_DAYS, parsed))
    return parsed


def _resolve_curation_window(
    context: Any,
    store: Any,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[Any, Any]:
    window_days = resolve_curation_window_days(environ)
    if hasattr(context, "zone_rules") and callable(context.zone_rules):
        zone_rules = context.zone_rules(store)
    else:
        zone_rules = capture_zone_rules(getattr(context, "timezone_id", "UTC"))
    if hasattr(context, "window") and callable(context.window):
        base_window = context.window()
        if (
            window_days > 7
            and isinstance(base_window, FrozenWindow)
            and getattr(base_window, "upper_utc", None) is not None
            and base_window == frozen_window(base_window.upper_utc, zone_rules, window_days=7)
        ):
            window = frozen_window(base_window.upper_utc, zone_rules, window_days=window_days)
        else:
            window = base_window
    else:
        window = frozen_window(context.started_utc, zone_rules, window_days=window_days)
    return window, zone_rules


async def curate_admitted_sources(
    context: Any,
    store: Any,
    version_ids: tuple[str, ...],
    *,
    environ: Mapping[str, str] | None = None,
) -> CurationResult:
    """Select eligible, uncovered SourceUnits through the real TP12-TP14 curation stack."""
    env = os.environ if environ is None else environ
    homelab_enabled = is_homelab_general_fetch_enabled(env)
    evidence = EvidenceStore(store)
    uncovered_units: list[SourceUnit] = []
    seen_articles: set[str] = set()
    for vid in version_ids:
        try:
            unit = validate_source_unit(evidence.read(vid, environ=env, allow_homelab=homelab_enabled))
        except (EvidenceUnavailable, ValueError, TypeError):
            continue
        if unit.article_id in seen_articles:
            continue
        key = _coverage_key(unit)
        try:
            if store.coverage_owner(key) is not None:
                continue
        except Exception:
            return CurationResult("failed", (), (), "coverage_unavailable")
        seen_articles.add(unit.article_id)
        uncovered_units.append(unit)
    if not uncovered_units:
        return CurationResult("no_content", (), (), "no_eligible_uncovered_sources")

    window_days = resolve_curation_window_days(env)
    try:
        window, zone_rules = _resolve_curation_window(context, store, environ=env)
    except (ValueError, TypeError, AttributeError):
        return CurationResult("failed", (), (), "invalid_frozen_window")

    candidate = _runtime_curator_binding()
    batch = evaluate_curation_batch(
        uncovered_units,
        window,
        zone_rules,
        candidate,
        window_days=window_days,
    )
    if not batch.eligible_inputs:
        return CurationResult("no_content", (), (), "no_eligible_uncovered_sources")

    domain_by_article = {inp.article_id: _infer_primary_domain(inp.unit) for inp in batch.eligible_inputs}
    event_groups = _derive_event_groups(batch.eligible_inputs)

    def _chunk_assessor(inp, chunk):
        primary = domain_by_article[inp.article_id]
        return SemanticChunkAssessment(
            chunk_id=chunk.chunk_id,
            block_ids=chunk.block_ids,
            proposed_primary_domain=primary,
            secondary_tags=(),
            usefulness_band="substantive_explanatory",
            supporting_passage_ids=chunk.passage_ids,
            caveat_block_ids=chunk.caveat_block_ids,
            rationale_basis="whole_article_main_purpose",
            explanation=f"Deterministic whole-article domain classification: {primary}",
        )

    def _comparator(inp, target_obj, _full_body):
        cand_tokens = _title_event_tokens(inp.unit)
        if isinstance(target_obj, SourceUnit):
            target_id = target_obj.article_id
            target_kind = "same_run"
            target_tokens = _title_event_tokens(target_obj)
            same_id = (
                inp.unit.article_id == target_obj.article_id
                or inp.unit.version_id == target_obj.version_id
            )
        else:
            target_id = target_obj.dossier_id
            target_kind = "dossier"
            target_tokens = frozenset(target_obj.lexical_terms)
            same_id = (
                inp.unit.article_id == target_obj.article_id
                or inp.unit.version_id == target_obj.version_id
            )
        if same_id or _tokens_indicate_same_event(cand_tokens, target_tokens):
            support = (inp.unit.passages[0].passage_id,) if inp.unit.passages else ()
            return PairComparisonResult(
                target_id=target_id,
                target_kind=target_kind,
                verdict="same",
                supporting_passage_ids=support,
                superficial_change_only=True,
                reason="repeated_event_overlap",
            )
        return PairComparisonResult(
            target_id=target_id,
            target_kind=target_kind,
            verdict="distinct",
            supporting_passage_ids=(),
            reason="distinct_event_by_token_comparison",
        )

    history = _load_retained_history_snapshot(
        store,
        evidence,
        context,
        environ=env,
        allow_homelab=homelab_enabled,
    )
    assessments = assess_curation_candidates(
        batch.eligible_inputs,
        history,
        _chunk_assessor,
        _comparator,
        full_body_lookup=lambda vid: evidence.read(vid, environ=env, allow_homelab=homelab_enabled),
    )
    receipt = select_ranked_candidates(
        assessments,
        batch.eligible_inputs,
        candidate,
        max_per_primary=DEFAULT_MAX_PER_PRIMARY,
        complementary_event_groups=event_groups or None,
    )
    if not receipt.selected:
        return CurationResult("no_content", (), (), "no_eligible_uncovered_sources")
    selected_versions = tuple(item.version_id for item in receipt.selected)
    coverage_keys = tuple(f"cov:{item.article_id}:{item.version_id}" for item in receipt.selected)
    return CurationResult("selected", selected_versions, coverage_keys, None)


def _unit_caveat_blocks(unit: SourceUnit) -> list[Any]:
    return [b for b in unit.blocks if b.kind == "qualification" and b.text.strip()]


def _passage_for_block(unit: SourceUnit, block_id: str) -> Any | None:
    for p in unit.passages:
        if p.block_id == block_id and len(_norm_nfkc(p.text)) >= MIN_SPAN_LEN:
            return p
    return None


def _full_cite(unit: SourceUnit, passage: Any) -> CitationRef:
    return CitationRef(
        article_id=unit.article_id,
        version_id=unit.version_id,
        passage_id=passage.passage_id,
        start=0,
        end=len(passage.text),
        quoted_span=passage.text,
    )


def _select_fact_passages(unit: SourceUnit, caveat_id_set: set[str]) -> list[Any]:
    """Select non-qualification passages preferring body blocks and rejecting active vectors."""
    block_kind_by_id = {b.block_id: b.kind for b in unit.blocks}
    candidates = [
        p for p in unit.passages
        if p.block_id not in caveat_id_set
        and len(_norm_nfkc(p.text)) >= MIN_SPAN_LEN
        and not _has_unsafe_unicode(p.text)
        and not _ACTIVE_VECTOR_RE.search(_norm_nfkc(p.text))
    ]
    body_first = [p for p in candidates if block_kind_by_id.get(p.block_id) != "heading"]
    return body_first if body_first else candidates


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _has_verifiable_claim_tokens(span_text: str) -> bool:
    norm = _norm_nfkc(span_text).translate(_APOSTROPHE_TRANS).lower()
    return any(
        (tok.isdigit() or len(tok) >= 3 or tok == "no") and tok not in _STOP_WORDS
        for tok in _TOKEN_RE.findall(norm)
    )


def _iter_anchored_sentence_spans(passage_text: str) -> list[tuple[int, int, str]]:
    """Split a passage into verbatim-anchored sentence spans (start, end, exact_slice)."""
    spans: list[tuple[int, int, str]] = []
    if not isinstance(passage_text, str) or not passage_text.strip():
        return spans
    cursor = 0
    for part in _SENTENCE_SPLIT_RE.split(passage_text):
        piece = part.strip()
        if not piece:
            continue
        idx = passage_text.find(piece, cursor)
        if idx < 0:
            continue
        end = idx + len(piece)
        cursor = end
        if len(_norm_nfkc(piece)) >= MIN_SPAN_LEN and not _has_unsafe_unicode(piece) and _has_verifiable_claim_tokens(piece):
            spans.append((idx, end, passage_text[idx:end]))
    return spans


def _build_practice_talking_point_claims(
    unit: SourceUnit,
    fact_passages: list[Any],
    caveat_blocks: list[Any],
    caveat_block_ids: tuple[str, ...],
    publisher: str,
    base_id: str,
) -> tuple[ClaimUnit, ...]:
    """Build 3-4 crisp, concrete bulleted talking points grounded in saved passages."""
    selected_spans: list[tuple[Any, int, int, str]] = []
    seen_norm: set[str] = set()

    for passage in fact_passages[:4]:
        sent_spans = _iter_anchored_sentence_spans(passage.text)
        if sent_spans:
            st, en, sl = sent_spans[0]
        else:
            st, en, sl = 0, len(passage.text), passage.text
        key = _norm_nfkc(sl).lower()
        if len(_norm_nfkc(sl)) < MIN_SPAN_LEN or key in seen_norm or not _has_verifiable_claim_tokens(sl):
            continue
        seen_norm.add(key)
        selected_spans.append((passage, st, en, sl))
        if len(selected_spans) >= 4:
            break

    if len(selected_spans) < 4:
        for passage in fact_passages:
            for st, en, sl in _iter_anchored_sentence_spans(passage.text)[1:]:
                key = _norm_nfkc(sl).lower()
                if key in seen_norm:
                    continue
                seen_norm.add(key)
                selected_spans.append((passage, st, en, sl))
                if len(selected_spans) >= 4:
                    break
            if len(selected_spans) >= 4:
                break

    claims: list[ClaimUnit] = []
    for idx, (passage, st, en, sl) in enumerate(selected_spans[:4]):
        cite = CitationRef(
            article_id=unit.article_id,
            version_id=unit.version_id,
            passage_id=passage.passage_id,
            start=st,
            end=en,
            quoted_span=sl,
        )
        claims.append(
            ClaimUnit(
                claim_id=f"{base_id}:angle-{idx + 1}",
                claim_text=f"- {sl}",
                claim_type="fact",
                citations=(cite,),
                caveat_block_ids=caveat_block_ids,
                publisher_attribution=publisher,
            )
        )

    if len(claims) < 4:
        for cb in caveat_blocks:
            cp = _passage_for_block(unit, cb.block_id)
            if cp is None or _has_unsafe_unicode(cp.text):
                continue
            if _ACTIVE_VECTOR_RE.search(_norm_nfkc(cp.text)):
                continue
            if not _has_verifiable_claim_tokens(cp.text):
                continue
            claims.append(
                ClaimUnit(
                    claim_id=f"{base_id}:angle-{len(claims) + 1}",
                    claim_text=f"Caveat: {cp.text}",
                    claim_type="interpretation",
                    citations=(_full_cite(unit, cp),),
                    caveat_block_ids=(cb.block_id,),
                    publisher_attribution=publisher,
                )
            )
            break

    if not claims:
        primary = fact_passages[0]
        claims.append(
            ClaimUnit(
                claim_id=f"{base_id}:angle-1",
                claim_text=f"- {primary.text}",
                claim_type="fact",
                citations=(_full_cite(unit, primary),),
                caveat_block_ids=caveat_block_ids,
                publisher_attribution=publisher,
            )
        )
    return tuple(claims[:4])


_TITLE_PUBLISHER_SUFFIX_RE = re.compile(r"\s+[|\-\u2013\u2014]\s+")
_MIN_SUBSTANTIVE_PASSAGE_CHARS = 45
_MIN_SUBSTANTIVE_PASSAGE_WORDS = 6


def _normalize_title_compare(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _norm_nfkc(str(text or "")).lower()).strip()


def _expand_title_compare_keys(raw_title: Any) -> set[str]:
    raw = str(raw_title or "").strip()
    if not raw:
        return set()
    first_seg = _TITLE_PUBLISHER_SUFFIX_RE.split(raw, maxsplit=1)[0]
    all_segs = _TITLE_PUBLISHER_SUFFIX_RE.split(raw)
    without_tail = " ".join(all_segs[:-1]) if len(all_segs) > 1 else first_seg
    return {
        key
        for key in (
            _normalize_title_compare(raw),
            _normalize_title_compare(first_seg),
            _normalize_title_compare(without_tail),
        )
        if key
    }


def _matches_headline_key(passage_text: Any, title_keys: set[str]) -> bool:
    cand = _normalize_title_compare(passage_text)
    if not cand:
        return True
    for t_key in title_keys:
        if cand == t_key:
            return True
        if len(t_key) >= 16 and (cand in t_key or t_key.startswith(cand)):
            return True
        if len(t_key) >= 16 and cand.startswith(t_key) and len(cand) <= len(t_key) + 40:
            return True
    return False


def _filter_non_headline_fact_passages(
    fact_passages: list[Any],
    unit: SourceUnit,
    article_title: Any,
) -> list[Any]:
    """Skip passages that repeat the headline (with or without ' | Publisher') or short breadcrumbs when substantive body passages exist."""
    if len(fact_passages) <= 1:
        return fact_passages
    title_keys: set[str] = set()
    title_keys.update(_expand_title_compare_keys(article_title))
    for block in unit.blocks:
        if getattr(block, "kind", None) == "heading":
            title_keys.update(_expand_title_compare_keys(block.text))

    non_title = (
        [p for p in fact_passages if not _matches_headline_key(p.text, title_keys)]
        if title_keys
        else list(fact_passages)
    )
    candidates = non_title if non_title else list(fact_passages)

    pub_norm = _normalize_title_compare(getattr(unit.publication, "publisher", ""))
    substantive = [
        p
        for p in candidates
        if len(" ".join(str(p.text or "").split())) >= _MIN_SUBSTANTIVE_PASSAGE_CHARS
        and len(str(p.text or "").split()) >= _MIN_SUBSTANTIVE_PASSAGE_WORDS
        and (not pub_norm or _normalize_title_compare(p.text) != pub_norm)
    ]
    return substantive if substantive else candidates


def _build_deterministic_briefing_draft(request: Any) -> BriefingDraft:
    unit: SourceUnit = request.unit
    if any(b.kind == "qualification" and _has_unsafe_unicode(b.text) for b in unit.blocks):
        raise ValueError("unsafe_qualification_unicode")
    all_caveat_blocks = _unit_caveat_blocks(unit)
    caveat_blocks = all_caveat_blocks
    caveat_block_ids = tuple(b.block_id for b in caveat_blocks)
    caveat_texts = tuple(
        _sanitize_plain_display_text(b.text)
        for b in caveat_blocks
        if not _ACTIVE_VECTOR_RE.search(_norm_nfkc(b.text)) and _sanitize_plain_display_text(b.text)
    )
    all_qual_ids = {b.block_id for b in caveat_blocks}

    fact_passages = _select_fact_passages(unit, all_qual_ids)
    if not fact_passages:
        raise ValueError("no_supported_passages")
    fact_passages = _filter_non_headline_fact_passages(
        fact_passages, unit, getattr(request, "article_title", "")
    )

    primary = fact_passages[0]
    primary_cite = _full_cite(unit, primary)
    publisher = unit.publication.publisher
    base_id = f"{unit.article_id}"

    summary_claim = ClaimUnit(
        claim_id=f"{base_id}:summary",
        claim_text=primary.text,
        claim_type="fact",
        citations=(primary_cite,),
        caveat_block_ids=caveat_block_ids,
        publisher_attribution=publisher,
    )

    takeaways: list[BriefingTakeawayDraft] = []
    for idx, passage in enumerate(fact_passages[:MAX_TAKEAWAYS_PER_ARTICLE]):
        cite = _full_cite(unit, passage)
        tk_claim = ClaimUnit(
            claim_id=f"{base_id}:takeaway-{idx + 1}",
            claim_text=passage.text,
            claim_type="fact",
            citations=(cite,),
            caveat_block_ids=caveat_block_ids,
            publisher_attribution=publisher,
        )
        takeaways.append(
            BriefingTakeawayDraft(
                claim=tk_claim,
                attribution_label="publisher_claim",
                caveats=caveat_texts,
            )
        )

    if len(fact_passages) > MAX_TAKEAWAYS_PER_ARTICLE:
        implication_passage = fact_passages[MAX_TAKEAWAYS_PER_ARTICLE]
    elif len(fact_passages) >= 2:
        implication_passage = fact_passages[-1]
    else:
        implication_passage = primary
    implication_cite = _full_cite(unit, implication_passage)
    implication_claim = ClaimUnit(
        claim_id=f"{base_id}:implication",
        claim_text=implication_passage.text,
        claim_type="fact",
        citations=(implication_cite,),
        caveat_block_ids=caveat_block_ids,
        publisher_attribution=publisher,
    )
    implication = PracticalImplicationDraft(
        claim=implication_claim,
        attribution_label="publisher_claim",
        caveats=caveat_texts,
    )

    uncertainty_claims: list[ClaimUnit] = []
    for idx, cb in enumerate(caveat_blocks):
        cp = _passage_for_block(unit, cb.block_id)
        if cp is None or _has_unsafe_unicode(cp.text):
            continue
        if _ACTIVE_VECTOR_RE.search(_norm_nfkc(cp.text)):
            continue
        safe_caveat_text = _sanitize_plain_display_text(cp.text)
        if not safe_caveat_text:
            continue
        uncertainty_claims.append(
            ClaimUnit(
                claim_id=f"{base_id}:caveat-{idx + 1}",
                claim_text=f"Caveat: {safe_caveat_text}",
                claim_type="interpretation",
                citations=(_full_cite(unit, cp),),
                caveat_block_ids=(cb.block_id,),
                publisher_attribution=publisher,
            )
        )

    safe_angle_title = _sanitize_plain_display_text(request.article_title) or "this article"
    talking_point_claims = _build_practice_talking_point_claims(
        unit,
        fact_passages,
        caveat_blocks,
        caveat_block_ids,
        publisher,
        base_id,
    )
    interview_angle = InterviewAngleDraft(
        question=f"How would you evaluate the tradeoffs described in {safe_angle_title}?",
        talking_point_claims=talking_point_claims,
        is_hypothetical=False,
        hypothetical_label="",
    )

    return BriefingDraft(
        summary_claim=summary_claim,
        takeaways=tuple(takeaways),
        practical_implication=implication,
        interview_angle=interview_angle,
        interpretation_claims=(),
        uncertainty_claims=tuple(uncertainty_claims),
    )


def _build_deterministic_narration_draft(request: NarrationEpisodeRequest) -> EpisodeNarrationDraft:
    stories: list[NarrationStoryDraft] = []
    for s_idx, plan in enumerate(request.story_plans):
        src = plan.source_inputs[0]
        unit = src.unit
        if any(b.kind == "qualification" and _has_unsafe_unicode(b.text) for b in unit.blocks):
            raise ValueError("unsafe_qualification_unicode")
        all_caveat_blocks = _unit_caveat_blocks(unit)
        caveat_blocks = all_caveat_blocks
        caveat_block_ids = tuple(b.block_id for b in caveat_blocks)
        caveat_texts = tuple(
            _sanitize_plain_display_text(b.text)
            for b in caveat_blocks
            if not _ACTIVE_VECTOR_RE.search(_norm_nfkc(b.text)) and _sanitize_plain_display_text(b.text)
        )
        all_qual_ids = {b.block_id for b in caveat_blocks}

        fact_passages = _select_fact_passages(unit, all_qual_ids)
        if not fact_passages:
            raise ValueError("no_supported_passages_for_narration")
        fact_passages = _filter_non_headline_fact_passages(
            fact_passages, unit, getattr(src, "article_title", "")
        )

        primary = fact_passages[0]
        cite = _full_cite(unit, primary)
        publisher = unit.publication.publisher
        claim_base = f"{plan.story_id}:{unit.article_id}"

        what_claim = ClaimUnit(
            claim_id=f"{claim_base}:what",
            claim_text=primary.text,
            claim_type="fact",
            citations=(cite,),
            caveat_block_ids=caveat_block_ids,
            publisher_attribution=publisher,
        )
        why_claim = ClaimUnit(
            claim_id=f"{claim_base}:why",
            claim_text=primary.text,
            claim_type="fact",
            citations=(cite,),
            caveat_block_ids=caveat_block_ids,
            publisher_attribution=publisher,
        )
        takeaway_claim = ClaimUnit(
            claim_id=f"{claim_base}:takeaway",
            claim_text=primary.text,
            claim_type="fact",
            citations=(cite,),
            caveat_block_ids=caveat_block_ids,
            publisher_attribution=publisher,
        )
        uncertainty_claims: list[ClaimUnit] = []
        for c_idx, cb in enumerate(caveat_blocks):
            cp = _passage_for_block(unit, cb.block_id)
            if cp is None or _has_unsafe_unicode(cp.text):
                continue
            if _ACTIVE_VECTOR_RE.search(_norm_nfkc(cp.text)):
                continue
            safe_caveat_text = _sanitize_plain_display_text(cp.text)
            if not safe_caveat_text:
                continue
            uncertainty_claims.append(
                ClaimUnit(
                    claim_id=f"{claim_base}:caveat-{c_idx + 1}",
                    claim_text=f"Caveat: {safe_caveat_text}",
                    claim_type="interpretation",
                    citations=(_full_cite(unit, cp),),
                    caveat_block_ids=(cb.block_id,),
                    publisher_attribution=publisher,
                )
            )

        safe_pub = _sanitize_spoken_plain_text(publisher)
        safe_title = _sanitize_spoken_plain_text(src.article_title)
        safe_primary = _sanitize_spoken_plain_text(primary.text)
        spoken_parts = [f"Next, from {safe_pub}: {safe_title}. {safe_primary}"]
        safe_caveats = [_sanitize_spoken_plain_text(ct) for ct in caveat_texts]
        if safe_caveats:
            spoken_parts.append("Note: " + " ".join(safe_caveats))
        spoken_text = _sanitize_spoken_plain_text(" ".join(spoken_parts))

        seg = NarrationSegmentDraft(
            segment_id=f"{plan.story_id}-seg-01",
            speaker_name=request.presenter_name,
            spoken_text=spoken_text,
            transition_mode="opening" if s_idx == 0 else "unrelated_neutral",
            what_happened_claims=(what_claim,),
            why_interesting_claims=(why_claim,),
            key_takeaway_claims=(takeaway_claim,),
            caveats=caveat_texts,
        )
        stories.append(
            NarrationStoryDraft(
                story_id=plan.story_id,
                chapter_title=plan.chapter_title,
                segments=(seg,),
                interpretation_claims=(),
                uncertainty_claims=tuple(uncertainty_claims),
            )
        )
    return EpisodeNarrationDraft(
        presenter_name=request.presenter_name,
        voice_id=request.voice_id,
        stories=tuple(stories),
    )


def _serialize_cue_contract(cue: CueAlignmentContract) -> dict[str, Any]:
    raw = asdict(cue)
    for ch in raw.get("chapters") or []:
        ch["cited_versions"] = [[aid, vid] for aid, vid in (ch.get("cited_versions") or [])]
    return raw


def _serialize_chapters(cue: CueAlignmentContract) -> list[dict[str, Any]]:
    out = []
    for ch in cue.chapters:
        item: dict[str, Any] = {
            "story_id": ch.story_id,
            "primary_domain": ch.primary_domain,
            "domain": ch.primary_domain,
            "title": ch.chapter_title,
            "chapter_title": ch.chapter_title,
            "cited_versions": [[aid, vid] for aid, vid in ch.cited_versions],
            "citations": [asdict(ref) for ref in ch.citations],
            "publisher_urls": list(ch.publisher_urls),
            "measured_start_seconds": ch.measured_start_seconds,
            "seconds": ch.measured_start_seconds,
        }
        if len(ch.cited_versions) == 1:
            item["article_id"], item["version_id"] = ch.cited_versions[0]
        out.append(item)
    return out


async def generate_managed_episode(
    context: Any,
    store: Any,
    request: GenerationRequest,
    *,
    environ: Mapping[str, str] | None = None,
    t57_receipt_override: T57EvaluationReceipt | None = None,
    tts_pin_receipt_override: TTSPinEvaluationReceipt | None = None,
    expected_wheel_sha256_override: str | None = None,
    claim_verifier: Callable[[AtomicVerificationContext], AtomicVerificationResult] | None = None,
    audio_renderer: Callable[[str, str, str], Any] | None = None,
    audio_concatenator: Callable[[list[str], str, float], Any] | None = None,
    audio_decoder: Callable[[bytes], float] | None = None,
    studio_llm_transport: Any = None,
    studio_tts_transport: Any = None,
    presenter_name: str = DEFAULT_PRESENTER_NAME,
    voice_id: str = DEFAULT_VOICE_ID,
) -> GenerationResult:
    """Generate validated TP16 briefings, TP17 single-presenter script, and optional TP21 MP3."""
    env = os.environ if environ is None else environ
    homelab_enabled = is_homelab_general_fetch_enabled(env)
    t57_receipt = t57_receipt_override if t57_receipt_override is not None else load_generation_t57_receipt(env)
    if t57_receipt is None and not homelab_enabled:
        return GenerationResult("failed", reason="t57_receipt_unavailable")
    evidence = EvidenceStore(store)
    selections: list[BriefingSelectionInput] = []
    story_plans: list[NarrationStoryPlan] = []
    for idx, vid in enumerate(request.selected_version_ids):
        try:
            unit = validate_source_unit(evidence.read(vid, environ=env, allow_homelab=homelab_enabled))
        except (EvidenceUnavailable, ValueError, TypeError):
            return GenerationResult("failed", reason="selected_evidence_unavailable")
        domain = _infer_primary_domain(unit)
        title = _derive_article_title(unit)
        selections.append(
            BriefingSelectionInput(
                unit=unit,
                primary_domain=domain,
                article_title=title,
            )
        )
        story_plans.append(
            NarrationStoryPlan(
                story_id=f"story-{idx + 1:02d}",
                primary_domain=domain,
                chapter_title=title,
                source_inputs=(
                    NarrationSourceInput(
                        unit=unit,
                        primary_domain=domain,
                        article_title=title,
                    ),
                ),
            )
        )

    verifier = claim_verifier or default_generation_claim_verifier

    batch = generate_domain_briefings(
        request.episode_id,
        tuple(selections),
        _build_deterministic_briefing_draft,
        verifier,
        generator_id=GENERATOR_ID,
        validator_id=VERIFIER_ID,
        t57_receipt=t57_receipt,
        require_human_frozen_t57=True,
        allow_homelab_unreceipted=homelab_enabled and t57_receipt is None,
    )
    if batch.available_count == 0:
        return GenerationResult("failed", reason="no_briefings_available")

    narration_req = NarrationEpisodeRequest(
        episode_id=request.episode_id,
        presenter_name=presenter_name,
        voice_id=voice_id,
        story_plans=tuple(story_plans),
    )
    script_res = generate_episode_narration(
        narration_req,
        _build_deterministic_narration_draft,
        verifier,
        generator_id=GENERATOR_ID,
        validator_id=VERIFIER_ID,
        t57_receipt=t57_receipt,
        require_human_frozen_t57=True,
        allow_homelab_unreceipted=homelab_enabled and t57_receipt is None,
    )

    main_audio_artifact_id: str | None = None
    audio_reason: str | None = None
    cue_contract_dict: dict[str, Any] | None = None
    chapters_list: list[dict[str, Any]] = []
    studio_voiceover: StudioVoiceoverRenderer | None = None

    if isinstance(script_res, NarrationGenerationFailure):
        audio_reason = sanitize_failure_reason(script_res.failure_reason, fallback="podcast_unavailable")
    else:
        cue_contract_dict = _serialize_cue_contract(script_res.cue_contract)
        chapters_list = _serialize_chapters(script_res.cue_contract)

        expected_sha = (
            expected_wheel_sha256_override
            if expected_wheel_sha256_override is not None
            else env.get(TTS_EXPECTED_WHEEL_SHA256_ENV_VAR, "").strip().lower()
        )
        tts_pin = (
            tts_pin_receipt_override
            if tts_pin_receipt_override is not None
            else load_tts_pin_receipt(env)
        )
        use_homelab_unpinned = homelab_enabled and tts_pin is None
        if not use_homelab_unpinned and (tts_pin is None or not _SHA256_RE.fullmatch(expected_sha or "")):
            audio_reason = "tts_pin_unready"
        else:
            effective_renderer = audio_renderer
            effective_budget = 60.0
            if use_homelab_unpinned and audio_renderer is None and is_studio_voiceover_enabled(env):
                plan_by_story_id = {plan.story_id: plan for plan in story_plans}
                story_by_spoken_text: dict[str, NarrationStoryPlan | None] = {}
                for seg in script_res.segments:
                    plan = plan_by_story_id.get(seg.story_id)
                    if plan is None:
                        continue
                    if seg.spoken_text in story_by_spoken_text:
                        story_by_spoken_text[seg.spoken_text] = None
                    else:
                        story_by_spoken_text[seg.spoken_text] = plan
                store_root = getattr(store, "root", None)
                storage_dir = store_root.parent if isinstance(store_root, Path) else None
                studio_voiceover = StudioVoiceoverRenderer(
                    story_by_spoken_text=story_by_spoken_text,
                    storage_dir=storage_dir,
                    environ=env,
                    allow_env_fallback=False,
                    llm_transport=studio_llm_transport,
                    tts_transport=studio_tts_transport,
                )
                effective_renderer = studio_voiceover.render_segment
                effective_budget = 300.0
            outcome = await render_episode_main_audio(
                script_res,
                tts_pin_receipt=None if use_homelab_unpinned else tts_pin,
                state_store=store,
                version_tag="v1",
                segment_renderer=effective_renderer,
                audio_concatenator=audio_concatenator,
                audio_decoder=audio_decoder,
                expected_pin_package=EXPECTED_TTS_PACKAGE_NAME,
                expected_pin_version=EXPECTED_TTS_PACKAGE_VERSION,
                expected_pin_wheel_sha256=None if use_homelab_unpinned else expected_sha,
                allow_homelab_unpinned=use_homelab_unpinned,
                budget_seconds=effective_budget,
            )
            if outcome.audio_available and outcome.artifact is not None and outcome.cue_contract is not None:
                main_audio_artifact_id = outcome.artifact.artifact_id
                cue_contract_dict = _serialize_cue_contract(outcome.cue_contract)
                chapters_list = _serialize_chapters(outcome.cue_contract)
                audio_reason = None
            else:
                audio_reason = sanitize_failure_reason(
                    outcome.failure_reason or "audio_render_failed",
                    fallback="audio_render_failed",
                )

    domain_count = len({j.primary_domain for j in batch.jobs if j.status == "available"})
    metadata: dict[str, Any] = {
        "title": f"TechPulse Briefing — {context.local_date.isoformat()}",
        "summary": f"{batch.available_count} grounded briefings across {domain_count} domains",
        "date": context.local_date.isoformat(),
        "presenter": presenter_name,
        "briefing_jobs": [asdict(j) for j in batch.jobs],
        "practice_cards": [asdict(c) for c in batch.practice_cards],
        "chapters": chapters_list,
    }
    if cue_contract_dict is not None:
        metadata["cue_contract"] = cue_contract_dict
    if (
        studio_voiceover is not None
        and main_audio_artifact_id is not None
        and studio_voiceover.engines_used
    ):
        metadata["voiceover"] = studio_voiceover.summary()

    return GenerationResult(
        status="ready",
        metadata=metadata,
        main_audio_artifact_id=main_audio_artifact_id,
        reason=audio_reason,
    )


def build_runtime_publication_stages(
    *,
    environ: Mapping[str, str] | None = None,
    t57_receipt_override: T57EvaluationReceipt | None = None,
    tts_pin_receipt_override: TTSPinEvaluationReceipt | None = None,
    expected_wheel_sha256_override: str | None = None,
    claim_verifier: Callable[[AtomicVerificationContext], AtomicVerificationResult] | None = None,
    audio_renderer: Callable[[str, str, str], Any] | None = None,
    audio_concatenator: Callable[[list[str], str, float], Any] | None = None,
    audio_decoder: Callable[[bytes], float] | None = None,
    homelab_fetcher: Callable[..., Any] | None = None,
) -> PublicationStages:
    """Return runtime PublicationStages wired fail-closed to TP12/TP16/TP17/TP21."""

    async def _acquire(ctx, store, diagnostics):
        return await acquire_admitted_sources(
            ctx,
            store,
            diagnostics,
            environ=environ,
            t57_receipt_override=t57_receipt_override,
            homelab_fetcher=homelab_fetcher,
        )

    async def _curate(ctx, store, version_ids):
        return await curate_admitted_sources(ctx, store, version_ids, environ=environ)

    async def _generate(ctx, store, request):
        return await generate_managed_episode(
            ctx,
            store,
            request,
            environ=environ,
            t57_receipt_override=t57_receipt_override,
            tts_pin_receipt_override=tts_pin_receipt_override,
            expected_wheel_sha256_override=expected_wheel_sha256_override,
            claim_verifier=claim_verifier,
            audio_renderer=audio_renderer,
            audio_concatenator=audio_concatenator,
            audio_decoder=audio_decoder,
        )

    return PublicationStages(_acquire, _curate, _generate)
