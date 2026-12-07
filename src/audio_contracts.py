"""TP21 immutable E13 audio contracts, canonical digests, and fail-closed validators.

Implements Design C08 steps 6-8 and E13 contracts:
- Explicit TTS stage outcomes ("not_attempted", "attempted", "call_returned",
  "artifact_validated") and sanitized failure categories.
- Separate TTS pin evaluation receipt (TTSPinEvaluationReceipt) blocking
  unpinned, synthetic, mismatched, or unverified-probe packages.
- Immutable AudioArtifactRecipe, MeasuredSegmentAudio, VersionedMainAudioArtifact,
  MainAudioRenderOutcome, and V2AudioPublicationBinding contracts.
- Serialization and validation helpers for StateStore main_audio persistence and
  story_manifest v2 publication binding.
"""

from dataclasses import asdict, dataclass
import hashlib
import json
import math
import re

from src.generation.narration import (
    _compute_narration_recipe_digest,
    _nonempty_safe_str,
    validate_narration_recipe_compatibility,
)
from src.generation.narration_contracts import (
    CUE_ALIGNMENT_STATUSES,
    NARRATION_SCHEMA_VERSION,
    CueAlignmentContract,
    StoryChapterBinding,
    ValidatedEpisodeScript,
)
from src.generation.support_contracts import CitationRef


AUDIO_CONTRACT_SCHEMA_VERSION = 1
V2_PUBLICATION_BINDING_SCHEMA_VERSION = 2

TTS_STAGE_OUTCOMES = (
    "not_attempted",
    "attempted",
    "call_returned",
    "artifact_validated",
)

AUDIO_FAILURE_CATEGORIES = frozenset({
    "provider_handshake",
    "provider_transport",
    "provider_rejection",
    "timeout_budget",
    "segment_render",
    "decode_concat",
    "recipe_version",
    "tts_pin_unready",
    "persistence",
    "domain_audio_retired",
    "dual_host_retired",
    "seed_replacement_retired",
    "unknown",
})

DEFAULT_APPROVED_TTS_LICENSES = frozenset({
    "LGPL-3.0",
    "LGPL-3.0-only",
    "LGPL-3.0-or-later",
    "MIT",
    "Apache-2.0",
    "BSD-3-Clause",
})

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_EPISODE_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
_VERSION_TAG_RE = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")
_UNPINNED_SPECIFIER_RE = re.compile(r"[<>=~!*,;\s]")
_LEGACY_HOST_RE = re.compile(r"\bhost\s*[ab]\b", re.IGNORECASE)
_MULTI_PRESENTER_RE = re.compile(r"(?:\s&\s|\sand\s|,|/|\+)", re.IGNORECASE)
_SAFE_REASON_RE = re.compile(r"[^A-Za-z0-9_.:/-]+")
_SECRET_PREFIX_RE = re.compile(r"(?:sk[-_]|key_|secret_|bearer\s+|aiza)", re.IGNORECASE)


def canonical_audio_digest(payload: object) -> str:
    """Compute canonical SHA-256 hex digest over JSON-serializable structured data."""
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def is_nonempty_safe_str(value: object) -> bool:
    """Return True iff value is a non-empty str free of script/NUL hazards."""
    return _nonempty_safe_str(value)


def is_sha256_hex(value: object) -> bool:
    """Return True iff value is a lowercase 64-character SHA-256 hex string."""
    return type(value) is str and bool(_SHA256_RE.fullmatch(value))


def is_finite_positive_number(value: object) -> bool:
    """Return True iff value is a finite int/float (non-bool) strictly > 0."""
    return (
        type(value) in (int, float)
        and type(value) is not bool
        and math.isfinite(value)
        and value > 0.0
    )


def is_finite_nonnegative_number(value: object) -> bool:
    """Return True iff value is a finite int/float (non-bool) >= 0."""
    return (
        type(value) in (int, float)
        and type(value) is not bool
        and math.isfinite(value)
        and value >= 0.0
    )


def is_valid_episode_id(value: object) -> bool:
    """Validate bounded episode identifier safe for artifact IDs."""
    return (
        type(value) is str
        and bool(_EPISODE_ID_RE.fullmatch(value))
        and ".." not in value
    )


def is_valid_version_tag(value: object) -> bool:
    """Validate bounded artifact version tag safe for artifact IDs."""
    return (
        type(value) is str
        and bool(_VERSION_TAG_RE.fullmatch(value))
        and ".." not in value
    )


def is_exact_pinned_version(value: object) -> bool:
    """Return True iff value is an exact pinned package version (no range operators)."""
    return (
        is_nonempty_safe_str(value)
        and not _UNPINNED_SPECIFIER_RE.search(value)
        and len(value) <= 64
    )


def is_valid_single_presenter(value: object) -> bool:
    """Return True iff value identifies one non-legacy presenter."""
    if not is_nonempty_safe_str(value):
        return False
    assert isinstance(value, str)
    cleaned = value.strip()
    return not (_LEGACY_HOST_RE.search(cleaned) or _MULTI_PRESENTER_RE.search(cleaned))


def is_valid_single_voice(value: object) -> bool:
    """Return True iff value identifies one non-legacy TTS voice_id."""
    if not is_nonempty_safe_str(value):
        return False
    assert isinstance(value, str)
    cleaned = value.strip()
    return not (_LEGACY_HOST_RE.search(cleaned) or _MULTI_PRESENTER_RE.search(cleaned))


def format_duration_mm_ss(seconds: float) -> str:
    """Format finite non-negative duration in MM:SS."""
    if not is_finite_nonnegative_number(seconds):
        return "00:00"
    whole = int(seconds)
    return f"{whole // 60:02d}:{whole % 60:02d}"


def sanitize_failure_reason(
    reason: object,
    *,
    fallback: str = "audio_processing_failed",
) -> str:
    """Return a bounded, secret-free failure token suitable for diagnostics."""
    if type(reason) is not str or not reason.strip():
        return fallback
    raw = reason.strip()
    if _SECRET_PREFIX_RE.search(raw):
        return fallback
    cleaned = _SAFE_REASON_RE.sub("_", raw).strip("_")
    if not cleaned:
        return fallback
    return cleaned[:128]


def main_audio_artifact_id(episode_id: str, version_tag: str) -> str:
    """Canonical StateStore artifact_id for versioned main audio."""
    if not is_valid_episode_id(episode_id):
        raise ValueError("invalid_episode_id")
    if not is_valid_version_tag(version_tag):
        raise ValueError("invalid_version_tag")
    return f"main-audio:{episode_id}:{version_tag}"


@dataclass(frozen=True)
class TTSPinEvaluationReceipt:
    """Immutable receipt from separate TTS package/pin/probe evaluation (E15 / AC-TP21)."""

    schema_version: int
    evaluation_id: str
    package_name: str
    package_version: str
    wheel_sha256: str
    license_spdx: str
    isolated_probe_passed: bool
    probe_evidence_ref: str
    is_synthetic_fixture: bool
    adoption_eligible: bool
    blocking_reasons: tuple[str, ...]
    receipt_digest: str


@dataclass(frozen=True)
class DecodedAudioVerification:
    """Result of validating decoded complete audio bytes (never word-count or size > 1000)."""

    valid: bool
    byte_length: int
    content_sha256: str
    duration_seconds: float
    failure_category: str | None = None
    failure_reason: str | None = None


@dataclass(frozen=True)
class MeasuredSegmentAudio:
    """Measured decoded properties for one rendered single-presenter segment."""

    segment_index: int
    segment_id: str
    story_id: str
    chapter_title: str
    presenter_name: str
    voice_id: str
    byte_length: int
    content_sha256: str
    measured_duration_seconds: float
    start_offset_seconds: float


@dataclass(frozen=True)
class AudioArtifactRecipe:
    """Immutable E13 recipe binding script, voice, TTS pin, and verified final bytes."""

    schema_version: int
    episode_id: str
    version_tag: str
    script_digest: str
    narration_recipe_digest: str
    bound_unit_versions: tuple[tuple[str, str], ...]
    presenter_name: str
    voice_id: str
    tts_pin_digest: str
    tts_package_name: str
    tts_package_version: str
    tts_wheel_sha256: str
    audio_format: str
    content_sha256: str
    byte_length: int
    measured_duration_seconds: float
    segment_digests: tuple[tuple[str, str, float], ...]
    recipe_digest: str


@dataclass(frozen=True)
class VersionedMainAudioArtifact:
    """Immutable versioned main_audio artifact persisted to StateStore."""

    schema_version: int
    artifact_id: str
    artifact_kind: str
    episode_id: str
    version_tag: str
    content_sha256: str
    byte_length: int
    measured_duration_seconds: float
    duration_display: str
    recipe: AudioArtifactRecipe
    cue_contract: CueAlignmentContract
    cue_contract_digest: str
    artifact_digest: str


@dataclass(frozen=True)
class MainAudioRenderOutcome:
    """Explicit stage outcome preserving script/evidence and existing files on failure."""

    schema_version: int
    episode_id: str
    version_tag: str
    stage_outcome: str
    audio_available: bool
    failure_category: str | None
    failure_reason: str | None
    preserve_script_and_evidence: bool
    existing_artifact_preserved: bool
    artifact: VersionedMainAudioArtifact | None
    cue_contract: CueAlignmentContract | None
    tts_pin_digest: str | None
    segment_count_attempted: int
    segment_count_rendered: int
    segment_results: tuple[MeasuredSegmentAudio, ...] = ()


@dataclass(frozen=True)
class V2AudioPublicationBinding:
    """E03 immutable publication binding linking script, audio recipe, cues, and StateStore."""

    schema_version: int
    episode_id: str
    artifact_id: str
    version_tag: str
    presenter_name: str
    voice_id: str
    script_digest: str
    narration_recipe_digest: str
    audio_recipe_digest: str
    tts_pin_digest: str
    content_sha256: str
    byte_length: int
    measured_duration_seconds: float
    duration_display: str
    cue_status: str
    seeks_enabled: bool
    cue_contract_digest: str
    artifact_digest: str
    bound_unit_versions: tuple[tuple[str, str], ...]
    chapters: tuple[StoryChapterBinding, ...]
    binding_digest: str


def compute_tts_pin_receipt_digest(receipt: TTSPinEvaluationReceipt) -> str:
    """Compute canonical SHA-256 digest for TTSPinEvaluationReceipt."""
    return canonical_audio_digest({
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
    })


def validate_tts_pin_receipt(
    receipt: object,
    *,
    expected_package_name: str | None = None,
    expected_package_version: str | None = None,
    expected_wheel_sha256: str | None = None,
) -> tuple[bool, str]:
    """Fail-closed validation of TTSPinEvaluationReceipt before synthesis."""
    try:
        if not isinstance(receipt, TTSPinEvaluationReceipt):
            return False, "tts_pin_unready:missing_receipt"
        if type(receipt.schema_version) is not int or receipt.schema_version != AUDIO_CONTRACT_SCHEMA_VERSION:
            return False, "tts_pin_unready:invalid_schema_version"
        if not is_nonempty_safe_str(receipt.evaluation_id):
            return False, "tts_pin_unready:missing_evaluation_id"
        if not is_nonempty_safe_str(receipt.package_name):
            return False, "tts_pin_unready:missing_package_name"
        if not is_exact_pinned_version(receipt.package_version):
            return False, "tts_pin_unready:unpinned_or_invalid_version"
        if not is_sha256_hex(receipt.wheel_sha256):
            return False, "tts_pin_unready:invalid_wheel_sha256"
        if not is_nonempty_safe_str(receipt.license_spdx):
            return False, "tts_pin_unready:missing_license"
        if type(receipt.isolated_probe_passed) is not bool:
            return False, "tts_pin_unready:invalid_probe_flag"
        if not is_nonempty_safe_str(receipt.probe_evidence_ref):
            return False, "tts_pin_unready:missing_probe_evidence_ref"
        if type(receipt.is_synthetic_fixture) is not bool or type(receipt.adoption_eligible) is not bool:
            return False, "tts_pin_unready:invalid_adoption_flags"
        if type(receipt.blocking_reasons) is not tuple or any(
            not is_nonempty_safe_str(r) for r in receipt.blocking_reasons
        ):
            return False, "tts_pin_unready:invalid_blocking_reasons"
        if not is_sha256_hex(receipt.receipt_digest):
            return False, "tts_pin_unready:invalid_receipt_digest"
        if receipt.receipt_digest != compute_tts_pin_receipt_digest(receipt):
            return False, "tts_pin_unready:receipt_digest_mismatch"

        if receipt.is_synthetic_fixture is not False:
            return False, "tts_pin_unready:synthetic_fixture_not_adoption_eligible"
        if receipt.isolated_probe_passed is not True:
            return False, "tts_pin_unready:isolated_probe_failed"
        if receipt.blocking_reasons:
            return False, "tts_pin_unready:blocking_reasons_present"
        if receipt.adoption_eligible is not True:
            return False, "tts_pin_unready:not_adoption_eligible"

        if expected_package_name is not None:
            if not is_nonempty_safe_str(expected_package_name) or receipt.package_name != expected_package_name:
                return False, "tts_pin_unready:package_name_mismatch"
        if expected_package_version is not None:
            if not is_exact_pinned_version(expected_package_version) or receipt.package_version != expected_package_version:
                return False, "tts_pin_unready:package_version_mismatch"
        if expected_wheel_sha256 is not None:
            if not is_sha256_hex(expected_wheel_sha256) or receipt.wheel_sha256 != expected_wheel_sha256:
                return False, "tts_pin_unready:wheel_sha256_mismatch"

        return True, ""
    except Exception:
        return False, "tts_pin_unready:validation_error"


def _citation_ref_to_dict(ref: CitationRef) -> dict[str, object]:
    return {
        "article_id": ref.article_id,
        "version_id": ref.version_id,
        "passage_id": ref.passage_id,
        "start": ref.start,
        "end": ref.end,
        "quoted_span": ref.quoted_span,
    }


def _citation_ref_from_dict(raw: object) -> CitationRef:
    if type(raw) is not dict or set(raw) != {
        "article_id", "version_id", "passage_id", "start", "end", "quoted_span"
    }:
        raise ValueError("invalid_citation_ref_dict")
    if (
        not is_nonempty_safe_str(raw["article_id"])
        or not is_nonempty_safe_str(raw["version_id"])
        or not is_nonempty_safe_str(raw["passage_id"])
        or type(raw["start"]) is not int
        or type(raw["end"]) is not int
        or raw["start"] < 0
        or raw["end"] <= raw["start"]
        or not is_nonempty_safe_str(raw["quoted_span"])
    ):
        raise ValueError("invalid_citation_ref_fields")
    return CitationRef(
        article_id=raw["article_id"],
        version_id=raw["version_id"],
        passage_id=raw["passage_id"],
        start=raw["start"],
        end=raw["end"],
        quoted_span=raw["quoted_span"],
    )


def _chapter_binding_to_dict(ch: StoryChapterBinding) -> dict[str, object]:
    return {
        "story_id": ch.story_id,
        "primary_domain": ch.primary_domain,
        "chapter_title": ch.chapter_title,
        "segment_range": list(ch.segment_range),
        "cited_versions": [list(pair) for pair in ch.cited_versions],
        "citations": [_citation_ref_to_dict(ref) for ref in ch.citations],
        "publisher_urls": list(ch.publisher_urls),
        "measured_start_seconds": ch.measured_start_seconds,
    }


def _chapter_binding_from_dict(raw: object) -> StoryChapterBinding:
    expected_keys = {
        "story_id", "primary_domain", "chapter_title", "segment_range",
        "cited_versions", "citations", "publisher_urls", "measured_start_seconds",
    }
    if type(raw) is not dict or set(raw) != expected_keys:
        raise ValueError("invalid_chapter_binding_dict")
    if (
        not is_nonempty_safe_str(raw["story_id"])
        or not is_nonempty_safe_str(raw["primary_domain"])
        or not is_nonempty_safe_str(raw["chapter_title"])
    ):
        raise ValueError("invalid_chapter_identity")
    seg_range = raw["segment_range"]
    if (
        type(seg_range) is not list
        or len(seg_range) != 2
        or type(seg_range[0]) is not int
        or type(seg_range[1]) is not int
        or seg_range[0] < 0
        or seg_range[1] <= seg_range[0]
    ):
        raise ValueError("invalid_chapter_segment_range")
    cited = raw["cited_versions"]
    if type(cited) is not list or not cited:
        raise ValueError("invalid_chapter_cited_versions")
    cited_pairs: list[tuple[str, str]] = []
    for pair in cited:
        if (
            type(pair) is not list
            or len(pair) != 2
            or not is_nonempty_safe_str(pair[0])
            or not is_nonempty_safe_str(pair[1])
        ):
            raise ValueError("invalid_chapter_cited_pair")
        cited_pairs.append((pair[0], pair[1]))
    cites_raw = raw["citations"]
    if type(cites_raw) is not list or not cites_raw:
        raise ValueError("invalid_chapter_citations")
    citations = tuple(_citation_ref_from_dict(item) for item in cites_raw)
    urls = raw["publisher_urls"]
    if type(urls) is not list or not urls or any(not is_nonempty_safe_str(u) for u in urls):
        raise ValueError("invalid_chapter_publisher_urls")
    onset = raw["measured_start_seconds"]
    if onset is not None and not is_finite_nonnegative_number(onset):
        raise ValueError("invalid_chapter_measured_start")
    return StoryChapterBinding(
        story_id=raw["story_id"],
        primary_domain=raw["primary_domain"],
        chapter_title=raw["chapter_title"],
        segment_range=(seg_range[0], seg_range[1]),
        cited_versions=tuple(cited_pairs),
        citations=citations,
        publisher_urls=tuple(urls),
        measured_start_seconds=float(onset) if onset is not None else None,
    )


def compute_cue_alignment_digest(cue_contract: CueAlignmentContract) -> str:
    """Compute canonical SHA-256 digest over a CueAlignmentContract."""
    return canonical_audio_digest({
        "schema_version": cue_contract.schema_version,
        "episode_id": cue_contract.episode_id,
        "script_digest": cue_contract.script_digest,
        "recipe_digest": cue_contract.recipe_digest,
        "status": cue_contract.status,
        "seeks_enabled": cue_contract.seeks_enabled,
        "chapters": [_chapter_binding_to_dict(ch) for ch in cue_contract.chapters],
        "measured_total_duration_seconds": cue_contract.measured_total_duration_seconds,
        "timing_source": cue_contract.timing_source,
        "unestablished_reason": cue_contract.unestablished_reason,
    })


def validate_cue_alignment_contract(
    cue_contract: object,
    *,
    expected_episode_id: str | None = None,
    expected_script_digest: str | None = None,
    expected_narration_recipe_digest: str | None = None,
    expected_duration_seconds: float | None = None,
    require_completed_audio_state: bool = False,
) -> tuple[bool, str]:
    """Validate CueAlignmentContract invariants and optional audio/script bindings."""
    try:
        if not isinstance(cue_contract, CueAlignmentContract):
            return False, "invalid_cue_contract_type"
        if type(cue_contract.schema_version) is not int or cue_contract.schema_version != NARRATION_SCHEMA_VERSION:
            return False, "invalid_cue_contract_schema"
        if not is_valid_episode_id(cue_contract.episode_id):
            return False, "invalid_cue_contract_episode_id"
        if not is_sha256_hex(cue_contract.script_digest) or not is_sha256_hex(cue_contract.recipe_digest):
            return False, "invalid_cue_contract_digests"
        if type(cue_contract.status) is not str or cue_contract.status not in CUE_ALIGNMENT_STATUSES:
            return False, "invalid_cue_contract_status"
        if require_completed_audio_state and cue_contract.status == "unmeasured_pending_audio":
            return False, "cue_contract_still_pending_audio"
        if type(cue_contract.seeks_enabled) is not bool:
            return False, "invalid_cue_seeks_enabled_flag"
        if type(cue_contract.chapters) is not tuple or not cue_contract.chapters:
            return False, "missing_cue_chapters"
        if not is_nonempty_safe_str(cue_contract.timing_source):
            return False, "invalid_cue_timing_source"

        if expected_episode_id is not None and cue_contract.episode_id != expected_episode_id:
            return False, "cue_episode_id_mismatch"
        if expected_script_digest is not None and cue_contract.script_digest != expected_script_digest:
            return False, "cue_script_digest_mismatch"
        if (
            expected_narration_recipe_digest is not None
            and cue_contract.recipe_digest != expected_narration_recipe_digest
        ):
            return False, "cue_narration_recipe_digest_mismatch"

        seen_story_ids: set[str] = set()
        for ch in cue_contract.chapters:
            if not isinstance(ch, StoryChapterBinding):
                return False, "invalid_cue_chapter_type"
            if not is_nonempty_safe_str(ch.story_id) or ch.story_id in seen_story_ids:
                return False, "invalid_or_duplicate_cue_story_id"
            seen_story_ids.add(ch.story_id)
            if (
                not is_nonempty_safe_str(ch.primary_domain)
                or not is_nonempty_safe_str(ch.chapter_title)
                or type(ch.segment_range) is not tuple
                or len(ch.segment_range) != 2
                or type(ch.segment_range[0]) is not int
                or type(ch.segment_range[1]) is not int
                or ch.segment_range[0] < 0
                or ch.segment_range[1] <= ch.segment_range[0]
                or type(ch.cited_versions) is not tuple
                or not ch.cited_versions
                or type(ch.citations) is not tuple
                or not ch.citations
                or type(ch.publisher_urls) is not tuple
                or not ch.publisher_urls
            ):
                return False, "invalid_cue_chapter_metadata"

        if cue_contract.status == "measured_aligned":
            if "transcript" in cue_contract.timing_source.lower():
                return False, "source_transcript_cues_forbidden"
            if cue_contract.seeks_enabled is not True:
                return False, "measured_aligned_requires_seeks_enabled"
            if cue_contract.unestablished_reason is not None:
                return False, "measured_aligned_forbids_unestablished_reason"
            if not is_finite_positive_number(cue_contract.measured_total_duration_seconds):
                return False, "measured_aligned_invalid_total_duration"
            total_dur = float(cue_contract.measured_total_duration_seconds)
            if expected_duration_seconds is not None and abs(total_dur - float(expected_duration_seconds)) > 1e-3:
                return False, "cue_total_duration_mismatch"
            prev_onset: float | None = None
            for ch in cue_contract.chapters:
                onset = ch.measured_start_seconds
                if not is_finite_nonnegative_number(onset) or float(onset) >= total_dur:
                    return False, "cue_chapter_invalid_measured_start"
                if prev_onset is not None and float(onset) <= prev_onset:
                    return False, "cue_chapter_non_monotonic_start"
                prev_onset = float(onset)
        elif cue_contract.status == "plain_audio_only":
            if cue_contract.seeks_enabled is not False:
                return False, "plain_audio_only_forbids_seeks"
            if not is_finite_positive_number(cue_contract.measured_total_duration_seconds):
                return False, "plain_audio_only_invalid_total_duration"
            if (
                expected_duration_seconds is not None
                and abs(float(cue_contract.measured_total_duration_seconds) - float(expected_duration_seconds)) > 1e-3
            ):
                return False, "cue_total_duration_mismatch"
            if not is_nonempty_safe_str(cue_contract.unestablished_reason):
                return False, "plain_audio_only_requires_reason"
            if any(ch.measured_start_seconds is not None for ch in cue_contract.chapters):
                return False, "plain_audio_only_forbids_chapter_timestamps"
        else:
            if cue_contract.seeks_enabled is not False or cue_contract.measured_total_duration_seconds is not None:
                return False, "unmeasured_cue_contract_invalid_fields"
            if any(ch.measured_start_seconds is not None for ch in cue_contract.chapters):
                return False, "unmeasured_cue_contract_forbids_timestamps"

        return True, ""
    except Exception:
        return False, "cue_contract_validation_error"


def compute_audio_artifact_recipe_digest(recipe: AudioArtifactRecipe) -> str:
    """Compute canonical SHA-256 digest over AudioArtifactRecipe fields."""
    return canonical_audio_digest({
        "schema_version": recipe.schema_version,
        "episode_id": recipe.episode_id,
        "version_tag": recipe.version_tag,
        "script_digest": recipe.script_digest,
        "narration_recipe_digest": recipe.narration_recipe_digest,
        "bound_unit_versions": [list(pair) for pair in recipe.bound_unit_versions],
        "presenter_name": recipe.presenter_name,
        "voice_id": recipe.voice_id,
        "tts_pin_digest": recipe.tts_pin_digest,
        "tts_package_name": recipe.tts_package_name,
        "tts_package_version": recipe.tts_package_version,
        "tts_wheel_sha256": recipe.tts_wheel_sha256,
        "audio_format": recipe.audio_format,
        "content_sha256": recipe.content_sha256,
        "byte_length": recipe.byte_length,
        "measured_duration_seconds": recipe.measured_duration_seconds,
        "segment_digests": [list(item) for item in recipe.segment_digests],
    })


def validate_audio_artifact_recipe(recipe: object) -> tuple[bool, str]:
    """Verify AudioArtifactRecipe types, single-presenter identity, and canonical digest."""
    try:
        if not isinstance(recipe, AudioArtifactRecipe):
            return False, "invalid_audio_artifact_recipe_type"
        if type(recipe.schema_version) is not int or recipe.schema_version != AUDIO_CONTRACT_SCHEMA_VERSION:
            return False, "invalid_audio_recipe_schema_version"
        if not is_valid_episode_id(recipe.episode_id):
            return False, "invalid_audio_recipe_episode_id"
        if not is_valid_version_tag(recipe.version_tag):
            return False, "invalid_audio_recipe_version_tag"
        if not is_sha256_hex(recipe.script_digest) or not is_sha256_hex(recipe.narration_recipe_digest):
            return False, "invalid_audio_recipe_script_digests"
        if (
            type(recipe.bound_unit_versions) is not tuple
            or not recipe.bound_unit_versions
            or any(
                type(pair) is not tuple
                or len(pair) != 2
                or not is_nonempty_safe_str(pair[0])
                or not is_nonempty_safe_str(pair[1])
                for pair in recipe.bound_unit_versions
            )
            or tuple(sorted(set(recipe.bound_unit_versions))) != recipe.bound_unit_versions
        ):
            return False, "invalid_audio_recipe_bound_unit_versions"
        if not is_valid_single_presenter(recipe.presenter_name):
            return False, "invalid_audio_recipe_presenter"
        if not is_valid_single_voice(recipe.voice_id):
            return False, "invalid_audio_recipe_voice_id"
        if (
            not is_sha256_hex(recipe.tts_pin_digest)
            or not is_nonempty_safe_str(recipe.tts_package_name)
            or not is_exact_pinned_version(recipe.tts_package_version)
            or not is_sha256_hex(recipe.tts_wheel_sha256)
        ):
            return False, "invalid_audio_recipe_tts_pin_fields"
        if recipe.audio_format != "mp3":
            return False, "unsupported_audio_format"
        if not is_sha256_hex(recipe.content_sha256):
            return False, "invalid_audio_recipe_content_sha256"
        if type(recipe.byte_length) is not int or recipe.byte_length <= 0:
            return False, "invalid_audio_recipe_byte_length"
        if not is_finite_positive_number(recipe.measured_duration_seconds):
            return False, "invalid_audio_recipe_duration"
        if type(recipe.segment_digests) is not tuple or not recipe.segment_digests:
            return False, "missing_audio_recipe_segment_digests"
        seen_segs: set[str] = set()
        for item in recipe.segment_digests:
            if (
                type(item) is not tuple
                or len(item) != 3
                or not is_nonempty_safe_str(item[0])
                or item[0] in seen_segs
                or not is_sha256_hex(item[1])
                or not is_finite_positive_number(item[2])
            ):
                return False, "invalid_audio_recipe_segment_entry"
            seen_segs.add(item[0])
        if not is_sha256_hex(recipe.recipe_digest):
            return False, "invalid_audio_recipe_digest"
        if recipe.recipe_digest != compute_audio_artifact_recipe_digest(recipe):
            return False, "audio_recipe_digest_mismatch"
        return True, ""
    except Exception:
        return False, "audio_recipe_validation_error"


def compute_versioned_main_audio_digest(artifact: VersionedMainAudioArtifact) -> str:
    """Compute canonical SHA-256 digest over VersionedMainAudioArtifact."""
    return canonical_audio_digest({
        "schema_version": artifact.schema_version,
        "artifact_id": artifact.artifact_id,
        "artifact_kind": artifact.artifact_kind,
        "episode_id": artifact.episode_id,
        "version_tag": artifact.version_tag,
        "content_sha256": artifact.content_sha256,
        "byte_length": artifact.byte_length,
        "measured_duration_seconds": artifact.measured_duration_seconds,
        "duration_display": artifact.duration_display,
        "recipe_digest": artifact.recipe.recipe_digest,
        "cue_contract_digest": artifact.cue_contract_digest,
    })


def validate_versioned_main_audio_artifact(
    artifact: object,
    *,
    audio_bytes: bytes | None = None,
) -> tuple[bool, str]:
    """Validate VersionedMainAudioArtifact, recipe, cue contract, and optional raw bytes."""
    try:
        if not isinstance(artifact, VersionedMainAudioArtifact):
            return False, "invalid_main_audio_artifact_type"
        if type(artifact.schema_version) is not int or artifact.schema_version != AUDIO_CONTRACT_SCHEMA_VERSION:
            return False, "invalid_main_audio_schema_version"
        if artifact.artifact_kind != "main_audio":
            return False, "invalid_main_audio_artifact_kind"
        if not is_valid_episode_id(artifact.episode_id) or not is_valid_version_tag(artifact.version_tag):
            return False, "invalid_main_audio_identity"
        expected_id = main_audio_artifact_id(artifact.episode_id, artifact.version_tag)
        if artifact.artifact_id != expected_id:
            return False, "main_audio_artifact_id_mismatch"
        if not is_sha256_hex(artifact.content_sha256):
            return False, "invalid_main_audio_content_sha256"
        if type(artifact.byte_length) is not int or artifact.byte_length <= 0:
            return False, "invalid_main_audio_byte_length"
        if not is_finite_positive_number(artifact.measured_duration_seconds):
            return False, "invalid_main_audio_duration"
        if artifact.duration_display != format_duration_mm_ss(float(artifact.measured_duration_seconds)):
            return False, "main_audio_duration_display_mismatch"

        recipe_ok, recipe_err = validate_audio_artifact_recipe(artifact.recipe)
        if not recipe_ok:
            return False, recipe_err
        if (
            artifact.recipe.episode_id != artifact.episode_id
            or artifact.recipe.version_tag != artifact.version_tag
            or artifact.recipe.content_sha256 != artifact.content_sha256
            or artifact.recipe.byte_length != artifact.byte_length
            or abs(float(artifact.recipe.measured_duration_seconds) - float(artifact.measured_duration_seconds)) > 1e-6
        ):
            return False, "main_audio_recipe_cross_binding_mismatch"

        cue_ok, cue_err = validate_cue_alignment_contract(
            artifact.cue_contract,
            expected_episode_id=artifact.episode_id,
            expected_script_digest=artifact.recipe.script_digest,
            expected_narration_recipe_digest=artifact.recipe.narration_recipe_digest,
            expected_duration_seconds=float(artifact.measured_duration_seconds),
            require_completed_audio_state=True,
        )
        if not cue_ok:
            return False, cue_err
        if (
            not is_sha256_hex(artifact.cue_contract_digest)
            or artifact.cue_contract_digest != compute_cue_alignment_digest(artifact.cue_contract)
        ):
            return False, "main_audio_cue_contract_digest_mismatch"

        if (
            not is_sha256_hex(artifact.artifact_digest)
            or artifact.artifact_digest != compute_versioned_main_audio_digest(artifact)
        ):
            return False, "main_audio_artifact_digest_mismatch"

        if audio_bytes is not None:
            if type(audio_bytes) is not bytes:
                return False, "invalid_audio_bytes_type"
            if len(audio_bytes) != artifact.byte_length:
                return False, "main_audio_bytes_length_mismatch"
            if hashlib.sha256(audio_bytes).hexdigest() != artifact.content_sha256:
                return False, "main_audio_bytes_sha256_mismatch"

        return True, ""
    except Exception:
        return False, "main_audio_artifact_validation_error"


def audio_artifact_recipe_to_dict(recipe: AudioArtifactRecipe) -> dict[str, object]:
    """Serialize AudioArtifactRecipe to a JSON-safe dictionary."""
    ok, err = validate_audio_artifact_recipe(recipe)
    if not ok:
        raise ValueError(err)
    return {
        "schema_version": recipe.schema_version,
        "episode_id": recipe.episode_id,
        "version_tag": recipe.version_tag,
        "script_digest": recipe.script_digest,
        "narration_recipe_digest": recipe.narration_recipe_digest,
        "bound_unit_versions": [list(pair) for pair in recipe.bound_unit_versions],
        "presenter_name": recipe.presenter_name,
        "voice_id": recipe.voice_id,
        "tts_pin_digest": recipe.tts_pin_digest,
        "tts_package_name": recipe.tts_package_name,
        "tts_package_version": recipe.tts_package_version,
        "tts_wheel_sha256": recipe.tts_wheel_sha256,
        "audio_format": recipe.audio_format,
        "content_sha256": recipe.content_sha256,
        "byte_length": recipe.byte_length,
        "measured_duration_seconds": recipe.measured_duration_seconds,
        "segment_digests": [list(item) for item in recipe.segment_digests],
        "recipe_digest": recipe.recipe_digest,
    }


def audio_artifact_recipe_from_dict(payload: object) -> AudioArtifactRecipe:
    """Deserialize and validate AudioArtifactRecipe from a JSON dictionary."""
    expected_keys = set(AudioArtifactRecipe.__dataclass_fields__)
    if type(payload) is not dict or set(payload) != expected_keys:
        raise ValueError("invalid_audio_recipe_payload_keys")
    raw_bound = payload["bound_unit_versions"]
    if type(raw_bound) is not list or not raw_bound:
        raise ValueError("invalid_audio_recipe_bound_unit_versions")
    bound_pairs: list[tuple[str, str]] = []
    for pair in raw_bound:
        if type(pair) is not list or len(pair) != 2 or type(pair[0]) is not str or type(pair[1]) is not str:
            raise ValueError("invalid_audio_recipe_bound_pair")
        bound_pairs.append((pair[0], pair[1]))
    raw_segs = payload["segment_digests"]
    if type(raw_segs) is not list or not raw_segs:
        raise ValueError("invalid_audio_recipe_segment_digests")
    seg_tuples: list[tuple[str, str, float]] = []
    for item in raw_segs:
        if (
            type(item) is not list
            or len(item) != 3
            or type(item[0]) is not str
            or type(item[1]) is not str
            or not is_finite_positive_number(item[2])
        ):
            raise ValueError("invalid_audio_recipe_segment_entry")
        seg_tuples.append((item[0], item[1], float(item[2])))
    if not is_finite_positive_number(payload["measured_duration_seconds"]):
        raise ValueError("invalid_audio_recipe_duration")
    recipe = AudioArtifactRecipe(
        schema_version=payload["schema_version"],
        episode_id=payload["episode_id"],
        version_tag=payload["version_tag"],
        script_digest=payload["script_digest"],
        narration_recipe_digest=payload["narration_recipe_digest"],
        bound_unit_versions=tuple(bound_pairs),
        presenter_name=payload["presenter_name"],
        voice_id=payload["voice_id"],
        tts_pin_digest=payload["tts_pin_digest"],
        tts_package_name=payload["tts_package_name"],
        tts_package_version=payload["tts_package_version"],
        tts_wheel_sha256=payload["tts_wheel_sha256"],
        audio_format=payload["audio_format"],
        content_sha256=payload["content_sha256"],
        byte_length=payload["byte_length"],
        measured_duration_seconds=float(payload["measured_duration_seconds"]),
        segment_digests=tuple(seg_tuples),
        recipe_digest=payload["recipe_digest"],
    )
    ok, err = validate_audio_artifact_recipe(recipe)
    if not ok:
        raise ValueError(err)
    return recipe


def cue_alignment_contract_to_dict(cue: CueAlignmentContract) -> dict[str, object]:
    """Serialize CueAlignmentContract to a JSON-safe dictionary."""
    ok, err = validate_cue_alignment_contract(cue)
    if not ok:
        raise ValueError(err)
    return {
        "schema_version": cue.schema_version,
        "episode_id": cue.episode_id,
        "script_digest": cue.script_digest,
        "recipe_digest": cue.recipe_digest,
        "status": cue.status,
        "seeks_enabled": cue.seeks_enabled,
        "chapters": [_chapter_binding_to_dict(ch) for ch in cue.chapters],
        "measured_total_duration_seconds": cue.measured_total_duration_seconds,
        "timing_source": cue.timing_source,
        "unestablished_reason": cue.unestablished_reason,
    }


def cue_alignment_contract_from_dict(payload: object) -> CueAlignmentContract:
    """Deserialize and validate CueAlignmentContract from a JSON dictionary."""
    expected_keys = set(CueAlignmentContract.__dataclass_fields__)
    if type(payload) is not dict or set(payload) != expected_keys:
        raise ValueError("invalid_cue_contract_payload_keys")
    raw_chapters = payload["chapters"]
    if type(raw_chapters) is not list or not raw_chapters:
        raise ValueError("invalid_cue_contract_chapters")
    chapters = tuple(_chapter_binding_from_dict(ch) for ch in raw_chapters)
    dur = payload["measured_total_duration_seconds"]
    if dur is not None and not is_finite_positive_number(dur):
        raise ValueError("invalid_cue_contract_duration")
    cue = CueAlignmentContract(
        schema_version=payload["schema_version"],
        episode_id=payload["episode_id"],
        script_digest=payload["script_digest"],
        recipe_digest=payload["recipe_digest"],
        status=payload["status"],
        seeks_enabled=payload["seeks_enabled"],
        chapters=chapters,
        measured_total_duration_seconds=float(dur) if dur is not None else None,
        timing_source=payload["timing_source"],
        unestablished_reason=payload["unestablished_reason"],
    )
    ok, err = validate_cue_alignment_contract(cue)
    if not ok:
        raise ValueError(err)
    return cue


def main_audio_metadata_to_dict(artifact: VersionedMainAudioArtifact) -> dict[str, object]:
    """Serialize VersionedMainAudioArtifact metadata for immutable StateStore storage."""
    ok, err = validate_versioned_main_audio_artifact(artifact)
    if not ok:
        raise ValueError(err)
    return {
        "schema_version": artifact.schema_version,
        "artifact_id": artifact.artifact_id,
        "artifact_kind": artifact.artifact_kind,
        "episode_id": artifact.episode_id,
        "version_tag": artifact.version_tag,
        "content_sha256": artifact.content_sha256,
        "byte_length": artifact.byte_length,
        "measured_duration_seconds": artifact.measured_duration_seconds,
        "duration_display": artifact.duration_display,
        "audio_recipe": audio_artifact_recipe_to_dict(artifact.recipe),
        "cue_contract": cue_alignment_contract_to_dict(artifact.cue_contract),
        "cue_contract_digest": artifact.cue_contract_digest,
        "artifact_digest": artifact.artifact_digest,
    }


def validate_main_audio_store_metadata(
    metadata: object,
    *,
    expected_episode_id: str,
    expected_artifact_id: str,
    audio_bytes: bytes,
) -> tuple[bool, str, VersionedMainAudioArtifact | None]:
    """Reconstruct and verify VersionedMainAudioArtifact from StateStore metadata + bytes."""
    try:
        expected_keys = {
            "schema_version", "artifact_id", "artifact_kind", "episode_id",
            "version_tag", "content_sha256", "byte_length",
            "measured_duration_seconds", "duration_display",
            "audio_recipe", "cue_contract", "cue_contract_digest", "artifact_digest",
        }
        if type(metadata) is not dict or set(metadata) != expected_keys:
            return False, "invalid_main_audio_store_metadata_keys", None
        if metadata["artifact_id"] != expected_artifact_id or metadata["episode_id"] != expected_episode_id:
            return False, "main_audio_store_identity_mismatch", None
        if not is_finite_positive_number(metadata["measured_duration_seconds"]):
            return False, "invalid_main_audio_store_duration", None
        recipe = audio_artifact_recipe_from_dict(metadata["audio_recipe"])
        cue = cue_alignment_contract_from_dict(metadata["cue_contract"])
        artifact = VersionedMainAudioArtifact(
            schema_version=metadata["schema_version"],
            artifact_id=metadata["artifact_id"],
            artifact_kind=metadata["artifact_kind"],
            episode_id=metadata["episode_id"],
            version_tag=metadata["version_tag"],
            content_sha256=metadata["content_sha256"],
            byte_length=metadata["byte_length"],
            measured_duration_seconds=float(metadata["measured_duration_seconds"]),
            duration_display=metadata["duration_display"],
            recipe=recipe,
            cue_contract=cue,
            cue_contract_digest=metadata["cue_contract_digest"],
            artifact_digest=metadata["artifact_digest"],
        )
        ok, err = validate_versioned_main_audio_artifact(artifact, audio_bytes=audio_bytes)
        if not ok:
            return False, err, None
        return True, "", artifact
    except Exception as exc:
        return False, sanitize_failure_reason(str(exc), fallback="invalid_main_audio_store_metadata"), None


def compute_v2_publication_binding_digest(binding: V2AudioPublicationBinding) -> str:
    """Compute canonical SHA-256 digest over V2AudioPublicationBinding."""
    return canonical_audio_digest({
        "schema_version": binding.schema_version,
        "episode_id": binding.episode_id,
        "artifact_id": binding.artifact_id,
        "version_tag": binding.version_tag,
        "presenter_name": binding.presenter_name,
        "voice_id": binding.voice_id,
        "script_digest": binding.script_digest,
        "narration_recipe_digest": binding.narration_recipe_digest,
        "audio_recipe_digest": binding.audio_recipe_digest,
        "tts_pin_digest": binding.tts_pin_digest,
        "content_sha256": binding.content_sha256,
        "byte_length": binding.byte_length,
        "measured_duration_seconds": binding.measured_duration_seconds,
        "duration_display": binding.duration_display,
        "cue_status": binding.cue_status,
        "seeks_enabled": binding.seeks_enabled,
        "cue_contract_digest": binding.cue_contract_digest,
        "artifact_digest": binding.artifact_digest,
        "bound_unit_versions": [list(pair) for pair in binding.bound_unit_versions],
        "chapters": [_chapter_binding_to_dict(ch) for ch in binding.chapters],
    })


def verify_script_matches_artifact(
    script: ValidatedEpisodeScript,
    artifact: VersionedMainAudioArtifact,
) -> tuple[bool, str]:
    """Verify exact cross-binding between TP17 ValidatedEpisodeScript and TP21 artifact."""
    ok, err = validate_narration_recipe_compatibility(script)
    if not ok:
        return False, err
    if not is_valid_single_presenter(script.presenter_name) or not is_valid_single_voice(script.voice_id):
        return False, "invalid_single_presenter_or_voice"
    if artifact.episode_id != script.episode_id:
        return False, "episode_id_mismatch"
    if artifact.recipe.script_digest != script.script_digest:
        return False, "script_digest_mismatch"
    if artifact.recipe.narration_recipe_digest != script.recipe.recipe_digest:
        return False, "narration_recipe_digest_mismatch"
    if artifact.recipe.bound_unit_versions != script.recipe.bound_unit_versions:
        return False, "bound_unit_versions_mismatch"
    if artifact.recipe.presenter_name != script.presenter_name:
        return False, "presenter_name_mismatch"
    if artifact.recipe.voice_id != script.voice_id:
        return False, "voice_id_mismatch"
    if len(artifact.recipe.segment_digests) != len(script.segments):
        return False, "segment_count_mismatch"
    for seg, seg_digest_row in zip(script.segments, artifact.recipe.segment_digests):
        if seg.segment_id != seg_digest_row[0]:
            return False, "segment_id_order_mismatch"
    if len(artifact.cue_contract.chapters) != len(script.chapters):
        return False, "chapter_count_mismatch"
    for ref_ch, cue_ch in zip(script.chapters, artifact.cue_contract.chapters):
        if (
            ref_ch.story_id != cue_ch.story_id
            or ref_ch.primary_domain != cue_ch.primary_domain
            or ref_ch.chapter_title != cue_ch.chapter_title
            or ref_ch.segment_range != cue_ch.segment_range
            or ref_ch.cited_versions != cue_ch.cited_versions
            or ref_ch.publisher_urls != cue_ch.publisher_urls
        ):
            return False, "chapter_binding_mismatch"
    return True, ""
