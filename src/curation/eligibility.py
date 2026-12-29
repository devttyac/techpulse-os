"""TP12 whole-article eight-domain eligibility and complete coverage manifest.

Consumes immutable validated SourceUnits (TP03), a frozen run window and
ZoneRules (TP05), and a validated F03 LocalCandidateBinding. Produces an
eligible curation input with 100% block/caveat coverage and a semantic cache
key separated from window-dependent eligibility (T12), or an explicit
excluded/deferred decision without silent truncation or feed-category shortcuts.
"""

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re

from src.curation.candidate import LocalCandidateBinding, validate_candidate_binding
from src.curation.domains import (
    DOMAIN_POLICY_REVISION,
    EIGHT_DOMAINS,
    DomainDefinition,
    domain_policy_digest,
    validate_discovery_provenance,
)
from src.evidence_contracts import (
    SourceBlock,
    SourceLocator,
    SourceUnit,
    validate_source_unit,
)
from src.run_coordinator import FrozenWindow, ZoneRules, frozen_window


ELIGIBILITY_SCHEMA_VERSION = 1

_SUPPORTED_SOURCE_KINDS = frozenset({
    "publisher_article",
    "technical_documentation",
    "research_paper",
    "repository",
    "discussion",
    "publisher_transcript",
})
_INTACT_STRUCTURED_KINDS = frozenset({"code", "table", "formula"})
_VISUAL_REQUIRED_CHECKS = {
    "research_paper": "visual_meaning",
    "publisher_transcript": "visual_context",
}
_UNRESOLVED_VISUAL_TOKENS = (
    "unresolved_visual",
    "unseen_visual",
    "missing_ocr",
    "ocr_unavailable",
    "visual_unresolved",
    "unseen_essential_visual",
)
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z")
_OFFSETLESS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\Z")
_OFFSET = re.compile(r"(?:Z|[+-]\d{2}:\d{2})\Z")
_BLOCK_METADATA_OVERHEAD_TOKENS = 12


@dataclass(frozen=True)
class DiscoveryProvenance:
    edition: str = ""
    issue_id: str = ""
    source_link: str = ""
    sponsor: bool = False


@dataclass(frozen=True)
class WindowEligibility:
    eligible: bool
    reason: str
    event_type: str
    raw_value: str
    precision: str
    resolved_local_date: date | None
    resolved_utc_instant: datetime | None
    timezone_id: str
    rule_sha256: str
    window_lower_date: date
    window_local_date: date
    window_upper_utc: datetime


@dataclass(frozen=True)
class CaveatReference:
    source_block_id: str
    relation: str
    target_block_id: str
    block_kind: str
    source_locator: SourceLocator


@dataclass(frozen=True)
class CoverageChunk:
    chunk_id: str
    block_ids: tuple[str, ...]
    passage_ids: tuple[str, ...]
    estimated_tokens: int
    intact_structured_block_ids: tuple[str, ...]
    caveat_block_ids: tuple[str, ...]


@dataclass(frozen=True)
class CoverageManifest:
    schema_version: int
    article_id: str
    version_id: str
    total_blocks: int
    covered_block_ids: tuple[str, ...]
    covered_passage_ids: tuple[str, ...]
    chunks: tuple[CoverageChunk, ...]
    caveats: tuple[CaveatReference, ...]
    total_estimated_tokens: int
    effective_body_tokens: int
    all_blocks_covered: bool
    truncated: bool
    intact_structured_blocks_preserved: bool
    manifest_digest: str


@dataclass(frozen=True)
class EligibleCurationInput:
    schema_version: int
    article_id: str
    version_id: str
    source_kind: str
    unit_scope: str
    normalized_sha256: str
    domain_policy_revision: str
    domain_policy_digest: str
    domains: tuple[DomainDefinition, ...]
    no_feed_category_shortcut: bool
    primary_domain: str | None
    candidate_binding_digest: str
    candidate_id: str
    candidate_model_id: str
    candidate_evaluation_status: str
    candidate_production_adopted: bool
    discovery: DiscoveryProvenance
    window_eligibility: WindowEligibility
    coverage_manifest: CoverageManifest
    semantic_cache_key: str
    unit: SourceUnit


@dataclass(frozen=True)
class CurationEligibilityDecision:
    status: str  # "eligible" | "excluded" | "deferred"
    reason: str
    article_id: str
    version_id: str
    detail: str = ""
    window_eligibility: WindowEligibility | None = None
    curation_input: EligibleCurationInput | None = None
    exact_duplicate_of: str = ""


@dataclass(frozen=True)
class CurationBatchResult:
    decisions: tuple[CurationEligibilityDecision, ...]
    eligible_inputs: tuple[EligibleCurationInput, ...]
    excluded_count: int
    deferred_count: int
    exact_duplicate_count: int


def _canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def estimate_block_tokens(block: SourceBlock) -> int:
    """Return a conservative, deterministic token estimate for one intact block."""
    utf8_len = len(block.text.encode("utf-8"))
    word_count = len(block.text.split())
    text_tokens = max(1, word_count, (utf8_len + 3) // 4)
    return text_tokens + _BLOCK_METADATA_OVERHEAD_TOKENS


def _validate_window(
    window: FrozenWindow,
    zone_rules: ZoneRules,
    *,
    window_days: int = 7,
):
    if type(window_days) is not int or not (1 <= window_days <= 30):
        raise ValueError("invalid frozen run window_days")
    if (
        not isinstance(window, FrozenWindow)
        or not isinstance(zone_rules, ZoneRules)
        or type(window.local_date) is not date
        or type(window.lower_date) is not date
        or type(window.lower_utc) is not datetime
        or type(window.upper_utc) is not datetime
        or type(window.timezone_id) is not str
        or type(window.rule_sha256) is not str
        or type(zone_rules.zone_id) is not str
        or type(zone_rules.data) is not bytes
        or type(zone_rules.sha256) is not str
        or window.lower_utc.utcoffset() is None
        or window.upper_utc.utcoffset() is None
        or window.timezone_id != zone_rules.zone_id
        or window.rule_sha256 != zone_rules.sha256
        or window.lower_utc > window.upper_utc
        or window.lower_date != window.local_date - timedelta(days=window_days - 1)
    ):
        raise ValueError("invalid frozen run window or timezone rules")
    zone = zone_rules.zone()
    expected = frozen_window(window.upper_utc, zone_rules, window_days=window_days)
    if window != expected:
        raise ValueError("frozen run window does not match frozen start and timezone rules")
    return zone


def _recompute_window_eligibility(
    unit: SourceUnit,
    window: FrozenWindow,
    zone,
) -> WindowEligibility:
    required_event = (
        "original_media_release"
        if unit.source_kind == "publisher_transcript"
        else "publisher_publication"
    )
    event = next(
        (item for item in unit.publication.events if item.event_type == required_event),
        None,
    )
    if event is None or event.status == "unknown":
        return WindowEligibility(
            False, "unknown_publication_date", required_event, "", "unknown",
            None, None, window.timezone_id, window.rule_sha256,
            window.lower_date, window.local_date, window.upper_utc,
        )
    if event.status == "conflict":
        return WindowEligibility(
            False, "conflicting_publication_date", required_event, "", "unknown",
            None, None, window.timezone_id, window.rule_sha256,
            window.lower_date, window.local_date, window.upper_utc,
        )
    if event.status != "known":
        return WindowEligibility(
            False, "unsupported_publication_date", required_event, event.raw_value,
            event.precision, None, None, window.timezone_id, window.rule_sha256,
            window.lower_date, window.local_date, window.upper_utc,
        )

    raw = event.raw_value
    if event.precision == "day":
        if not _DAY.fullmatch(raw):
            return WindowEligibility(
                False, "unsupported_publication_date", required_event, raw,
                event.precision, None, None, window.timezone_id, window.rule_sha256,
                window.lower_date, window.local_date, window.upper_utc,
            )
        try:
            local_day = date.fromisoformat(raw)
        except ValueError:
            return WindowEligibility(
                False, "unsupported_publication_date", required_event, raw,
                event.precision, None, None, window.timezone_id, window.rule_sha256,
                window.lower_date, window.local_date, window.upper_utc,
            )
        if local_day < window.lower_date:
            reason = "outside_window"
        elif local_day > window.local_date:
            reason = "future_publication"
        else:
            reason = "eligible"
        return WindowEligibility(
            reason == "eligible", reason, required_event, raw, "day",
            local_day, None, window.timezone_id, window.rule_sha256,
            window.lower_date, window.local_date, window.upper_utc,
        )

    if event.precision == "instant":
        parsed_text = ""
        if _INSTANT.fullmatch(raw):
            parsed_text = raw.replace("Z", "+00:00")
        elif _OFFSETLESS.fullmatch(raw):
            if _OFFSET.fullmatch(event.offset):
                suffix = "+00:00" if event.offset == "Z" else event.offset
                parsed_text = f"{raw}{suffix}"
            else:
                return WindowEligibility(
                    False, "offsetless_publication_date", required_event, raw,
                    event.precision, None, None, window.timezone_id, window.rule_sha256,
                    window.lower_date, window.local_date, window.upper_utc,
                )
        else:
            return WindowEligibility(
                False, "unsupported_publication_date", required_event, raw,
                event.precision, None, None, window.timezone_id, window.rule_sha256,
                window.lower_date, window.local_date, window.upper_utc,
            )
        try:
            instant = datetime.fromisoformat(parsed_text)
        except ValueError:
            return WindowEligibility(
                False, "unsupported_publication_date", required_event, raw,
                event.precision, None, None, window.timezone_id, window.rule_sha256,
                window.lower_date, window.local_date, window.upper_utc,
            )
        if instant.utcoffset() is None:
            return WindowEligibility(
                False, "offsetless_publication_date", required_event, raw,
                event.precision, None, None, window.timezone_id, window.rule_sha256,
                window.lower_date, window.local_date, window.upper_utc,
            )
        utc_instant = instant.astimezone(timezone.utc)
        local_day = utc_instant.astimezone(zone).date()
        if local_day > window.local_date or utc_instant > window.upper_utc:
            reason = "future_publication"
        elif local_day < window.lower_date or utc_instant < window.lower_utc:
            reason = "outside_window"
        else:
            reason = "eligible"
        return WindowEligibility(
            reason == "eligible", reason, required_event, raw, "instant",
            local_day, utc_instant, window.timezone_id, window.rule_sha256,
            window.lower_date, window.local_date, window.upper_utc,
        )

    return WindowEligibility(
        False, "unsupported_publication_date", required_event, raw,
        event.precision, None, None, window.timezone_id, window.rule_sha256,
        window.lower_date, window.local_date, window.upper_utc,
    )


def _check_visual_meaning(unit: SourceUnit, visual_limitations: tuple[str, ...]) -> str | None:
    if type(visual_limitations) is not tuple or any(
        type(item) is not str or not item.strip() for item in visual_limitations
    ):
        return "invalid_visual_limitations"
    if visual_limitations:
        return "unseen_essential_visual_meaning"
    required_visual = _VISUAL_REQUIRED_CHECKS.get(unit.source_kind)
    check_map = {check.check_id: check for check in unit.completion.checks}
    if required_visual is not None:
        check = check_map.get(required_visual)
        if check is None or check.status != "passed":
            return "unseen_essential_visual_meaning"
    for check in unit.completion.checks:
        lowered = check.evidence_ref.lower()
        if any(token in lowered for token in _UNRESOLVED_VISUAL_TOKENS):
            return "unseen_essential_visual_meaning"
    return None


def _build_coverage_manifest(
    unit: SourceUnit,
    effective_body_tokens: int,
    *,
    max_chunks_budget: int | None = None,
) -> tuple[CoverageManifest | None, str]:
    passage_by_block = {passage.block_id: passage.passage_id for passage in unit.passages}
    caveats: list[CaveatReference] = []
    caveat_by_target: dict[str, list[str]] = {}
    caveat_source_ids: set[str] = set()

    for block in unit.blocks:
        if block.kind == "qualification" or block.relations:
            caveat_source_ids.add(block.block_id)
        for relation in block.relations:
            caveats.append(
                CaveatReference(
                    source_block_id=block.block_id,
                    relation=relation.relation,
                    target_block_id=relation.target_block_id,
                    block_kind=block.kind,
                    source_locator=block.source_locator,
                )
            )
            caveat_by_target.setdefault(relation.target_block_id, []).append(block.block_id)

    chunks: list[CoverageChunk] = []
    current_blocks: list[SourceBlock] = []
    current_tokens = 0
    total_tokens = 0

    def flush_chunk() -> None:
        nonlocal current_blocks, current_tokens
        if not current_blocks:
            return
        chunk_index = len(chunks) + 1
        b_ids = tuple(b.block_id for b in current_blocks)
        p_ids = tuple(passage_by_block[b.block_id] for b in current_blocks)
        intact_ids = tuple(
            b.block_id for b in current_blocks if b.kind in _INTACT_STRUCTURED_KINDS
        )
        related_caveats: list[str] = []
        for b in current_blocks:
            if b.block_id in caveat_source_ids and b.block_id not in related_caveats:
                related_caveats.append(b.block_id)
            for ref_id in caveat_by_target.get(b.block_id, ()):
                if ref_id not in related_caveats:
                    related_caveats.append(ref_id)
        chunks.append(
            CoverageChunk(
                chunk_id=f"chunk-{chunk_index:04d}",
                block_ids=b_ids,
                passage_ids=p_ids,
                estimated_tokens=current_tokens,
                intact_structured_block_ids=intact_ids,
                caveat_block_ids=tuple(related_caveats),
            )
        )
        current_blocks = []
        current_tokens = 0

    for block in unit.blocks:
        tokens = estimate_block_tokens(block)
        if tokens > effective_body_tokens:
            return None, "block_exceeds_effective_context"
        if current_blocks and current_tokens + tokens > effective_body_tokens:
            flush_chunk()
        current_blocks.append(block)
        current_tokens += tokens
        total_tokens += tokens
    flush_chunk()

    if max_chunks_budget is not None:
        if type(max_chunks_budget) is not int or max_chunks_budget < 1:
            return None, "invalid_chunk_budget"
        if len(chunks) > max_chunks_budget:
            return None, "unfinished_block_coverage_budget"

    covered_blocks = tuple(bid for chunk in chunks for bid in chunk.block_ids)
    covered_passages = tuple(pid for chunk in chunks for pid in chunk.passage_ids)
    expected_blocks = tuple(b.block_id for b in unit.blocks)
    expected_passages = tuple(p.passage_id for p in unit.passages)
    if (
        covered_blocks != expected_blocks
        or len(set(covered_blocks)) != len(expected_blocks)
        or covered_passages != expected_passages
    ):
        return None, "incomplete_block_coverage"

    manifest_core = {
        "schema_version": ELIGIBILITY_SCHEMA_VERSION,
        "article_id": unit.article_id,
        "version_id": unit.version_id,
        "covered_block_ids": list(covered_blocks),
        "covered_passage_ids": list(covered_passages),
        "chunks": [asdict(chunk) for chunk in chunks],
        "caveats": [asdict(caveat) for caveat in caveats],
        "total_estimated_tokens": total_tokens,
        "effective_body_tokens": effective_body_tokens,
    }
    digest = _canonical_digest(manifest_core)
    manifest = CoverageManifest(
        schema_version=ELIGIBILITY_SCHEMA_VERSION,
        article_id=unit.article_id,
        version_id=unit.version_id,
        total_blocks=len(expected_blocks),
        covered_block_ids=covered_blocks,
        covered_passage_ids=covered_passages,
        chunks=tuple(chunks),
        caveats=tuple(caveats),
        total_estimated_tokens=total_tokens,
        effective_body_tokens=effective_body_tokens,
        all_blocks_covered=True,
        truncated=False,
        intact_structured_blocks_preserved=True,
        manifest_digest=digest,
    )
    return manifest, ""


def prepare_curation_input(
    unit: SourceUnit,
    window: FrozenWindow,
    zone_rules: ZoneRules,
    candidate: LocalCandidateBinding,
    *,
    discovery: DiscoveryProvenance | None = None,
    visual_limitations: tuple[str, ...] = (),
    max_chunks_budget: int | None = None,
    window_days: int = 7,
) -> CurationEligibilityDecision:
    """Validate and prepare one admitted SourceUnit for TP13 semantic judgment."""
    raw_article_id = getattr(unit, "article_id", "") if isinstance(unit, SourceUnit) else ""
    raw_version_id = getattr(unit, "version_id", "") if isinstance(unit, SourceUnit) else ""

    # 1. Fail closed on F03 local candidate license/pin/runtime/resource binding.
    try:
        validated_candidate = validate_candidate_binding(candidate)
        candidate_digest = validated_candidate.binding_digest()
    except ValueError as exc:
        return CurationEligibilityDecision(
            status="deferred",
            reason="candidate_binding_invalid",
            article_id=raw_article_id if type(raw_article_id) is str else "",
            version_id=raw_version_id if type(raw_version_id) is str else "",
            detail=str(exc),
        )

    # 2. Fail closed on frozen run window / timezone rules.
    try:
        zone = _validate_window(window, zone_rules, window_days=window_days)
    except ValueError as exc:
        return CurationEligibilityDecision(
            status="excluded",
            reason="invalid_frozen_window",
            article_id=raw_article_id if type(raw_article_id) is str else "",
            version_id=raw_version_id if type(raw_version_id) is str else "",
            detail=str(exc),
        )

    # 3. Fail closed on unknown source kind or incomplete/invalid SourceUnit.
    if not isinstance(unit, SourceUnit):
        return CurationEligibilityDecision(
            status="excluded",
            reason="incomplete_or_invalid_source_unit",
            article_id="",
            version_id="",
            detail="unit is not a SourceUnit",
        )
    if type(unit.source_kind) is not str or unit.source_kind not in _SUPPORTED_SOURCE_KINDS:
        return CurationEligibilityDecision(
            status="excluded",
            reason="unknown_source_kind",
            article_id=unit.article_id if type(unit.article_id) is str else "",
            version_id=unit.version_id if type(unit.version_id) is str else "",
            detail=f"unsupported source_kind: {unit.source_kind!r}",
        )
    try:
        validated_unit = validate_source_unit(unit)
    except ValueError as exc:
        return CurationEligibilityDecision(
            status="excluded",
            reason="incomplete_or_invalid_source_unit",
            article_id=unit.article_id if type(unit.article_id) is str else "",
            version_id=unit.version_id if type(unit.version_id) is str else "",
            detail=str(exc),
        )

    # 4. Validate optional discovery metadata (provenance only, never a domain shortcut).
    if discovery is None:
        normalized_discovery = DiscoveryProvenance()
    elif not isinstance(discovery, DiscoveryProvenance):
        return CurationEligibilityDecision(
            status="excluded",
            reason="invalid_discovery_provenance",
            article_id=validated_unit.article_id,
            version_id=validated_unit.version_id,
            detail="discovery must be DiscoveryProvenance or None",
        )
    else:
        if type(discovery.sponsor) is not bool:
            return CurationEligibilityDecision(
                status="excluded",
                reason="invalid_discovery_provenance",
                article_id=validated_unit.article_id,
                version_id=validated_unit.version_id,
                detail="invalid sponsor flag",
            )
        if discovery.sponsor:
            return CurationEligibilityDecision(
                status="excluded",
                reason="sponsor_placement_excluded",
                article_id=validated_unit.article_id,
                version_id=validated_unit.version_id,
                detail="explicit sponsor placement excluded from curation",
            )
        try:
            if discovery.edition is None or (
                type(discovery.edition) is str and discovery.edition == ""
            ):
                normalized_edition = ""
            else:
                normalized_edition = validate_discovery_provenance(discovery.edition)
        except ValueError as exc:
            return CurationEligibilityDecision(
                status="excluded",
                reason="invalid_discovery_provenance",
                article_id=validated_unit.article_id,
                version_id=validated_unit.version_id,
                detail=str(exc),
            )
        if type(discovery.issue_id) is not str or type(discovery.source_link) is not str:
            return CurationEligibilityDecision(
                status="excluded",
                reason="invalid_discovery_provenance",
                article_id=validated_unit.article_id,
                version_id=validated_unit.version_id,
                detail="invalid discovery issue_id or source_link",
            )
        normalized_discovery = DiscoveryProvenance(
            edition=normalized_edition,
            issue_id=discovery.issue_id.strip(),
            source_link=discovery.source_link.strip(),
            sponsor=False,
        )

    # 5. Reject unresolved visual/OCR/math meaning before text-only semantic assessment.
    visual_error = _check_visual_meaning(validated_unit, visual_limitations)
    if visual_error is not None:
        visual_detail = (
            "invalid visual_limitations input"
            if visual_error == "invalid_visual_limitations"
            else "unseen essential visual, OCR, or math meaning blocks text-only curation"
        )
        return CurationEligibilityDecision(
            status="excluded",
            reason=visual_error,
            article_id=validated_unit.article_id,
            version_id=validated_unit.version_id,
            detail=visual_detail,
        )

    # 6. Always recompute publication-date eligibility for the current frozen run.
    window_check = _recompute_window_eligibility(validated_unit, window, zone)
    if not window_check.eligible:
        return CurationEligibilityDecision(
            status="excluded",
            reason=window_check.reason,
            article_id=validated_unit.article_id,
            version_id=validated_unit.version_id,
            detail=f"publication window check failed: {window_check.reason}",
            window_eligibility=window_check,
        )

    # 7. Build complete block/chunk coverage manifest without truncation.
    manifest, manifest_error = _build_coverage_manifest(
        validated_unit,
        validated_candidate.effective_body_tokens,
        max_chunks_budget=max_chunks_budget,
    )
    if manifest is None:
        return CurationEligibilityDecision(
            status="deferred",
            reason=manifest_error,
            article_id=validated_unit.article_id,
            version_id=validated_unit.version_id,
            detail=f"complete block coverage deferred: {manifest_error}",
            window_eligibility=window_check,
        )

    policy_digest = domain_policy_digest()
    # Semantic cache key is strictly body/policy/candidate bound, independent of
    # frozen run timezone/window so timezone changes recompute eligibility (T12).
    semantic_cache_key = _canonical_digest({
        "schema_version": ELIGIBILITY_SCHEMA_VERSION,
        "version_id": validated_unit.version_id,
        "normalized_sha256": validated_unit.normalized_sha256,
        "domain_policy_digest": policy_digest,
        "candidate_binding_digest": candidate_digest,
        "manifest_digest": manifest.manifest_digest,
    })

    curation_input = EligibleCurationInput(
        schema_version=ELIGIBILITY_SCHEMA_VERSION,
        article_id=validated_unit.article_id,
        version_id=validated_unit.version_id,
        source_kind=validated_unit.source_kind,
        unit_scope=validated_unit.unit_scope,
        normalized_sha256=validated_unit.normalized_sha256,
        domain_policy_revision=DOMAIN_POLICY_REVISION,
        domain_policy_digest=policy_digest,
        domains=EIGHT_DOMAINS,
        no_feed_category_shortcut=True,
        primary_domain=None,
        candidate_binding_digest=candidate_digest,
        candidate_id=validated_candidate.candidate_id,
        candidate_model_id=validated_candidate.model_id,
        candidate_evaluation_status=validated_candidate.evaluation_status,
        candidate_production_adopted=validated_candidate.production_adopted,
        discovery=normalized_discovery,
        window_eligibility=window_check,
        coverage_manifest=manifest,
        semantic_cache_key=semantic_cache_key,
        unit=validated_unit,
    )
    return CurationEligibilityDecision(
        status="eligible",
        reason="eligible",
        article_id=validated_unit.article_id,
        version_id=validated_unit.version_id,
        window_eligibility=window_check,
        curation_input=curation_input,
    )


def evaluate_curation_batch(
    units: tuple[SourceUnit, ...] | list[SourceUnit],
    window: FrozenWindow,
    zone_rules: ZoneRules,
    candidate: LocalCandidateBinding,
    *,
    discoveries: dict[str, DiscoveryProvenance] | None = None,
    visual_limitations_by_article: dict[str, tuple[str, ...]] | None = None,
    max_chunks_budget: int | None = None,
    window_days: int = 7,
) -> CurationBatchResult:
    """Evaluate a run's candidate units, deduplicating exact normalized bodies."""
    discoveries = discoveries or {}
    visual_map = visual_limitations_by_article or {}
    decisions: list[CurationEligibilityDecision] = []
    eligible_inputs: list[EligibleCurationInput] = []
    seen_normalized: dict[str, str] = {}
    excluded = 0
    deferred = 0
    duplicates = 0

    for unit in units:
        article_id = (
            unit.article_id
            if isinstance(unit, SourceUnit) and type(unit.article_id) is str
            else ""
        )
        decision = prepare_curation_input(
            unit,
            window,
            zone_rules,
            candidate,
            discovery=discoveries.get(article_id) if article_id else None,
            visual_limitations=visual_map.get(article_id, ()) if article_id else (),
            max_chunks_budget=max_chunks_budget,
            window_days=window_days,
        )
        if decision.status == "eligible" and decision.curation_input is not None:
            digest = decision.curation_input.normalized_sha256
            if digest in seen_normalized:
                duplicates += 1
                excluded += 1
                decisions.append(
                    CurationEligibilityDecision(
                        status="excluded",
                        reason="exact_duplicate_in_run",
                        article_id=decision.article_id,
                        version_id=decision.version_id,
                        detail=f"exact normalized body duplicate of {seen_normalized[digest]}",
                        window_eligibility=decision.window_eligibility,
                        exact_duplicate_of=seen_normalized[digest],
                    )
                )
            else:
                seen_normalized[digest] = decision.article_id
                eligible_inputs.append(decision.curation_input)
                decisions.append(decision)
        else:
            if decision.status == "deferred":
                deferred += 1
            else:
                excluded += 1
            decisions.append(decision)

    return CurationBatchResult(
        decisions=tuple(decisions),
        eligible_inputs=tuple(eligible_inputs),
        excluded_count=excluded,
        deferred_count=deferred,
        exact_duplicate_count=duplicates,
    )
