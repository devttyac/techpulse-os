"""TP13 whole-article eight-domain semantic judgment and exact-valid cache.

Consumes TP12 EligibleCurationInput records and a pluggable local semantic
chunk assessor. Deterministic merging enforces 100% chunk coverage, exact
passage-ID citations, at most one primary domain, explained abstention,
conflict rejection (never majority-voting away conflicting chunks), and
rejection of keyword-mention or feed-category rationale as proof.
"""

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import re
from typing import Callable

from src.curation.domains import domain_ids, domain_policy_digest
from src.curation.eligibility import (
    ELIGIBILITY_SCHEMA_VERSION,
    CaveatReference,
    CoverageChunk,
    CoverageManifest,
    EligibleCurationInput,
)
from src.evidence_contracts import validate_source_unit


SEMANTIC_SCHEMA_VERSION = 1
USEFULNESS_BANDS = frozenset({
    "substantive_actionable",
    "substantive_explanatory",
    "insufficient_substance",
})
ALLOWED_RATIONALE_BASES = frozenset({"whole_article_main_purpose"})
_VALID_DOMAINS = frozenset(domain_ids())
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class SemanticChunkAssessment:
    chunk_id: str
    block_ids: tuple[str, ...]
    proposed_primary_domain: str | None
    secondary_tags: tuple[str, ...]
    usefulness_band: str
    supporting_passage_ids: tuple[str, ...]
    caveat_block_ids: tuple[str, ...]
    rationale_basis: str
    explanation: str
    ambiguous_or_conflicting: bool = False


@dataclass(frozen=True)
class WholeArticleJudgment:
    schema_version: int
    article_id: str
    version_id: str
    status: str  # "assessed" | "abstained" | "deferred"
    primary_domain: str | None
    secondary_tags: tuple[str, ...]
    usefulness_band: str
    supporting_passage_ids: tuple[str, ...]
    caveat_block_ids: tuple[str, ...]
    reason: str
    rationale_basis: str
    covered_chunk_ids: tuple[str, ...]
    semantic_cache_key: str
    from_cache: bool = False


ChunkAssessor = Callable[[EligibleCurationInput, CoverageChunk], SemanticChunkAssessment]


def _canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_curation_input(curation_input: EligibleCurationInput) -> EligibleCurationInput:
    if not isinstance(curation_input, EligibleCurationInput):
        raise ValueError("invalid EligibleCurationInput")
    if curation_input.no_feed_category_shortcut is not True:
        raise ValueError("feed-category shortcut is forbidden")
    unit = validate_source_unit(curation_input.unit)
    if (
        type(curation_input.article_id) is not str
        or curation_input.article_id != unit.article_id
        or type(curation_input.version_id) is not str
        or curation_input.version_id != unit.version_id
        or type(curation_input.normalized_sha256) is not str
        or curation_input.normalized_sha256 != unit.normalized_sha256
    ):
        raise ValueError("curation_input identity does not match SourceUnit")
    current_policy_digest = domain_policy_digest()
    if (
        type(curation_input.domain_policy_digest) is not str
        or curation_input.domain_policy_digest != current_policy_digest
    ):
        raise ValueError("stale or invalid domain_policy_digest")
    if (
        type(curation_input.candidate_binding_digest) is not str
        or not _SHA256.fullmatch(curation_input.candidate_binding_digest)
    ):
        raise ValueError("invalid candidate_binding_digest")
    manifest = curation_input.coverage_manifest
    if (
        not isinstance(manifest, CoverageManifest)
        or type(manifest.schema_version) is not int
        or manifest.schema_version != ELIGIBILITY_SCHEMA_VERSION
        or manifest.article_id != unit.article_id
        or manifest.version_id != unit.version_id
        or manifest.all_blocks_covered is not True
        or manifest.truncated is not False
        or type(manifest.chunks) is not tuple
        or not manifest.chunks
        or type(manifest.caveats) is not tuple
        or type(manifest.covered_block_ids) is not tuple
        or type(manifest.covered_passage_ids) is not tuple
        or type(manifest.manifest_digest) is not str
        or not _SHA256.fullmatch(manifest.manifest_digest)
    ):
        raise ValueError("incomplete or invalid coverage manifest")
    expected_blocks = tuple(b.block_id for b in unit.blocks)
    expected_passages = tuple(p.passage_id for p in unit.passages)
    chunk_blocks: list[str] = []
    chunk_passages: list[str] = []
    for chunk in manifest.chunks:
        if (
            not isinstance(chunk, CoverageChunk)
            or type(chunk.chunk_id) is not str
            or not chunk.chunk_id
            or type(chunk.block_ids) is not tuple
            or type(chunk.passage_ids) is not tuple
            or type(chunk.caveat_block_ids) is not tuple
            or any(type(bid) is not str for bid in chunk.block_ids)
            or any(type(pid) is not str for pid in chunk.passage_ids)
            or any(type(cid) is not str for cid in chunk.caveat_block_ids)
        ):
            raise ValueError("invalid coverage chunk")
        chunk_blocks.extend(chunk.block_ids)
        chunk_passages.extend(chunk.passage_ids)
    if (
        tuple(chunk_blocks) != expected_blocks
        or manifest.covered_block_ids != expected_blocks
        or tuple(chunk_passages) != expected_passages
        or manifest.covered_passage_ids != expected_passages
    ):
        raise ValueError("coverage manifest does not cover all SourceUnit blocks and passages")
    for caveat in manifest.caveats:
        if not isinstance(caveat, CaveatReference) or type(caveat.source_block_id) is not str:
            raise ValueError("invalid caveat reference in coverage manifest")
    expected_manifest_digest = _canonical_digest({
        "schema_version": ELIGIBILITY_SCHEMA_VERSION,
        "article_id": unit.article_id,
        "version_id": unit.version_id,
        "covered_block_ids": list(manifest.covered_block_ids),
        "covered_passage_ids": list(manifest.covered_passage_ids),
        "chunks": [asdict(chunk) for chunk in manifest.chunks],
        "caveats": [asdict(caveat) for caveat in manifest.caveats],
        "total_estimated_tokens": manifest.total_estimated_tokens,
        "effective_body_tokens": manifest.effective_body_tokens,
    })
    if manifest.manifest_digest != expected_manifest_digest:
        raise ValueError("coverage manifest digest mismatch")
    expected_cache_key = _canonical_digest({
        "schema_version": ELIGIBILITY_SCHEMA_VERSION,
        "version_id": unit.version_id,
        "normalized_sha256": unit.normalized_sha256,
        "domain_policy_digest": current_policy_digest,
        "candidate_binding_digest": curation_input.candidate_binding_digest,
        "manifest_digest": manifest.manifest_digest,
    })
    if (
        type(curation_input.semantic_cache_key) is not str
        or curation_input.semantic_cache_key != expected_cache_key
    ):
        raise ValueError("forged or stale semantic_cache_key")
    return curation_input


def _validate_chunk_assessment(
    assessment: SemanticChunkAssessment,
    chunk: CoverageChunk,
    valid_block_ids: frozenset[str],
) -> str | None:
    """Return error reason string if invalid, else None."""
    if not isinstance(assessment, SemanticChunkAssessment):
        return "invalid_chunk_assessment"
    if type(assessment.chunk_id) is not str or assessment.chunk_id != chunk.chunk_id:
        return "chunk_id_mismatch"
    if type(assessment.block_ids) is not tuple or assessment.block_ids != chunk.block_ids:
        return "chunk_block_coverage_mismatch"
    if type(assessment.rationale_basis) is not str or assessment.rationale_basis not in ALLOWED_RATIONALE_BASES:
        return "unsupported_rationale_basis"
    if type(assessment.explanation) is not str or not assessment.explanation.strip():
        return "missing_chunk_explanation"
    if type(assessment.ambiguous_or_conflicting) is not bool:
        return "invalid_chunk_assessment"
    if assessment.proposed_primary_domain is not None:
        if (
            type(assessment.proposed_primary_domain) is not str
            or assessment.proposed_primary_domain not in _VALID_DOMAINS
        ):
            return "invalid_primary_domain"
    if type(assessment.usefulness_band) is not str or assessment.usefulness_band not in USEFULNESS_BANDS:
        return "invalid_usefulness_band"
    if type(assessment.secondary_tags) is not tuple or any(
        type(tag) is not str or tag not in _VALID_DOMAINS for tag in assessment.secondary_tags
    ):
        return "invalid_secondary_tags"
    chunk_passages = frozenset(chunk.passage_ids)
    if type(assessment.supporting_passage_ids) is not tuple or any(
        type(pid) is not str or pid not in chunk_passages for pid in assessment.supporting_passage_ids
    ):
        return "invalid_supporting_passage_citation"
    if type(assessment.caveat_block_ids) is not tuple or any(
        type(bid) is not str or bid not in valid_block_ids for bid in assessment.caveat_block_ids
    ):
        return "invalid_caveat_block_reference"
    return None


class SemanticAssessmentCache:
    """Exact-valid cache keyed strictly on body/policy/candidate semantic_cache_key.

    Window/timezone changes do not appear in semantic_cache_key (T12), while
    any body, policy, candidate binding, or coverage manifest change yields a
    new key and misses cleanly.
    """

    def __init__(self) -> None:
        self._entries: dict[str, WholeArticleJudgment] = {}

    def get(self, curation_input: EligibleCurationInput) -> WholeArticleJudgment | None:
        try:
            validated = _validate_curation_input(curation_input)
        except ValueError:
            return None
        cached = self._entries.get(validated.semantic_cache_key)
        if cached is None:
            return None
        expected_chunks = tuple(c.chunk_id for c in validated.coverage_manifest.chunks)
        if (
            cached.schema_version != SEMANTIC_SCHEMA_VERSION
            or cached.article_id != validated.article_id
            or cached.version_id != validated.version_id
            or cached.semantic_cache_key != validated.semantic_cache_key
            or cached.covered_chunk_ids != expected_chunks
            or cached.status not in ("assessed", "abstained")
        ):
            return None
        return replace(cached, from_cache=True)

    def put(self, curation_input: EligibleCurationInput, judgment: WholeArticleJudgment) -> None:
        validated = _validate_curation_input(curation_input)
        if (
            not isinstance(judgment, WholeArticleJudgment)
            or judgment.status not in ("assessed", "abstained")
            or judgment.semantic_cache_key != validated.semantic_cache_key
            or judgment.version_id != validated.version_id
            or judgment.article_id != validated.article_id
        ):
            return
        self._entries[validated.semantic_cache_key] = replace(judgment, from_cache=False)

    def __len__(self) -> int:
        return len(self._entries)


def assess_whole_article(
    curation_input: EligibleCurationInput,
    chunk_assessor: ChunkAssessor,
    *,
    cache: SemanticAssessmentCache | None = None,
    max_chunk_calls: int | None = None,
) -> WholeArticleJudgment:
    """Run whole-article semantic judgment across every covered chunk."""
    try:
        validated = _validate_curation_input(curation_input)
    except ValueError as exc:
        art_id = (
            curation_input.article_id
            if isinstance(curation_input, EligibleCurationInput)
            and type(curation_input.article_id) is str
            else ""
        )
        ver_id = (
            curation_input.version_id
            if isinstance(curation_input, EligibleCurationInput)
            and type(curation_input.version_id) is str
            else ""
        )
        return WholeArticleJudgment(
            schema_version=SEMANTIC_SCHEMA_VERSION,
            article_id=art_id,
            version_id=ver_id,
            status="deferred",
            primary_domain=None,
            secondary_tags=(),
            usefulness_band="undetermined",
            supporting_passage_ids=(),
            caveat_block_ids=(),
            reason=f"invalid_curation_input: {exc}",
            rationale_basis="none",
            covered_chunk_ids=(),
            semantic_cache_key="",
            from_cache=False,
        )

    if cache is not None:
        if not isinstance(cache, SemanticAssessmentCache):
            return WholeArticleJudgment(
                schema_version=SEMANTIC_SCHEMA_VERSION,
                article_id=validated.article_id,
                version_id=validated.version_id,
                status="deferred",
                primary_domain=None,
                secondary_tags=(),
                usefulness_band="undetermined",
                supporting_passage_ids=(),
                caveat_block_ids=(),
                reason="invalid_semantic_cache",
                rationale_basis="none",
                covered_chunk_ids=(),
                semantic_cache_key=validated.semantic_cache_key,
                from_cache=False,
            )
        hit = cache.get(validated)
        if hit is not None:
            return hit

    if not callable(chunk_assessor):
        return WholeArticleJudgment(
            schema_version=SEMANTIC_SCHEMA_VERSION,
            article_id=validated.article_id,
            version_id=validated.version_id,
            status="deferred",
            primary_domain=None,
            secondary_tags=(),
            usefulness_band="undetermined",
            supporting_passage_ids=(),
            caveat_block_ids=(),
            reason="missing_chunk_assessor",
            rationale_basis="none",
            covered_chunk_ids=(),
            semantic_cache_key=validated.semantic_cache_key,
            from_cache=False,
        )

    chunks = validated.coverage_manifest.chunks
    if max_chunk_calls is not None:
        if type(max_chunk_calls) is not int or max_chunk_calls < 0:
            return WholeArticleJudgment(
                schema_version=SEMANTIC_SCHEMA_VERSION,
                article_id=validated.article_id,
                version_id=validated.version_id,
                status="deferred",
                primary_domain=None,
                secondary_tags=(),
                usefulness_band="undetermined",
                supporting_passage_ids=(),
                caveat_block_ids=(),
                reason="invalid_chunk_budget",
                rationale_basis="none",
                covered_chunk_ids=(),
                semantic_cache_key=validated.semantic_cache_key,
                from_cache=False,
            )
        if len(chunks) > max_chunk_calls:
            return WholeArticleJudgment(
                schema_version=SEMANTIC_SCHEMA_VERSION,
                article_id=validated.article_id,
                version_id=validated.version_id,
                status="deferred",
                primary_domain=None,
                secondary_tags=(),
                usefulness_band="undetermined",
                supporting_passage_ids=(),
                caveat_block_ids=(),
                reason="chunk_assessment_budget_exceeded",
                rationale_basis="none",
                covered_chunk_ids=(),
                semantic_cache_key=validated.semantic_cache_key,
                from_cache=False,
            )

    valid_block_ids = frozenset(validated.coverage_manifest.covered_block_ids)
    manifest_caveat_ids = tuple(
        dict.fromkeys(
            [c.source_block_id for c in validated.coverage_manifest.caveats]
            + [bid for chunk in chunks for bid in chunk.caveat_block_ids]
        )
    )
    chunk_results: list[SemanticChunkAssessment] = []
    covered_chunks: list[str] = []

    for chunk in chunks:
        try:
            result = chunk_assessor(validated, chunk)
        except Exception:
            return WholeArticleJudgment(
                schema_version=SEMANTIC_SCHEMA_VERSION,
                article_id=validated.article_id,
                version_id=validated.version_id,
                status="deferred",
                primary_domain=None,
                secondary_tags=(),
                usefulness_band="undetermined",
                supporting_passage_ids=(),
                caveat_block_ids=manifest_caveat_ids,
                reason="chunk_assessment_failed",
                rationale_basis="none",
                covered_chunk_ids=tuple(covered_chunks),
                semantic_cache_key=validated.semantic_cache_key,
                from_cache=False,
            )
        err = _validate_chunk_assessment(result, chunk, valid_block_ids)
        if err is not None:
            status = "abstained" if err == "unsupported_rationale_basis" else "deferred"
            return WholeArticleJudgment(
                schema_version=SEMANTIC_SCHEMA_VERSION,
                article_id=validated.article_id,
                version_id=validated.version_id,
                status=status,
                primary_domain=None,
                secondary_tags=(),
                usefulness_band="undetermined",
                supporting_passage_ids=(),
                caveat_block_ids=manifest_caveat_ids,
                reason=err,
                rationale_basis="none",
                covered_chunk_ids=tuple(covered_chunks),
                semantic_cache_key=validated.semantic_cache_key,
                from_cache=False,
            )
        chunk_results.append(result)
        covered_chunks.append(chunk.chunk_id)

    all_passages = tuple(
        dict.fromkeys(pid for res in chunk_results for pid in res.supporting_passage_ids)
    )
    all_caveats = tuple(
        dict.fromkeys(
            list(manifest_caveat_ids)
            + [bid for res in chunk_results for bid in res.caveat_block_ids]
        )
    )
    all_tags = tuple(
        dict.fromkeys(tag for res in chunk_results for tag in res.secondary_tags)
    )

    def _finish(
        *,
        status: str,
        primary: str | None,
        tags: tuple[str, ...],
        band: str,
        reason: str,
    ) -> WholeArticleJudgment:
        judgment = WholeArticleJudgment(
            schema_version=SEMANTIC_SCHEMA_VERSION,
            article_id=validated.article_id,
            version_id=validated.version_id,
            status=status,
            primary_domain=primary,
            secondary_tags=tags,
            usefulness_band=band,
            supporting_passage_ids=all_passages,
            caveat_block_ids=all_caveats,
            reason=reason,
            rationale_basis="whole_article_main_purpose",
            covered_chunk_ids=tuple(covered_chunks),
            semantic_cache_key=validated.semantic_cache_key,
            from_cache=False,
        )
        if cache is not None:
            cache.put(validated, judgment)
        return judgment

    # Deterministic merger: never majority-vote conflicting chunk judgments away.
    if any(res.ambiguous_or_conflicting for res in chunk_results):
        return _finish(
            status="abstained",
            primary=None,
            tags=(),
            band="undetermined",
            reason="ambiguous_or_conflicting_chunk_evidence",
        )

    distinct_primaries = tuple(
        dict.fromkeys(
            res.proposed_primary_domain
            for res in chunk_results
            if res.proposed_primary_domain is not None
        )
    )
    if len(distinct_primaries) > 1:
        return _finish(
            status="abstained",
            primary=None,
            tags=(),
            band="undetermined",
            reason="conflicting_chunk_primary_domains",
        )

    bands = {res.usefulness_band for res in chunk_results}
    if bands == {"insufficient_substance"}:
        return _finish(
            status="abstained",
            primary=None,
            tags=(),
            band="insufficient_substance",
            reason="insufficient_substance",
        )

    if len(distinct_primaries) == 0:
        resolved_band = (
            "substantive_actionable"
            if "substantive_actionable" in bands
            else "substantive_explanatory"
        )
        return _finish(
            status="abstained",
            primary=None,
            tags=(),
            band=resolved_band,
            reason="no_confident_primary_domain",
        )

    if not all_passages:
        return _finish(
            status="abstained",
            primary=None,
            tags=(),
            band="undetermined",
            reason="missing_supporting_passages",
        )

    primary = distinct_primaries[0]
    filtered_tags = tuple(tag for tag in all_tags if tag != primary)
    resolved_band = (
        "substantive_actionable"
        if "substantive_actionable" in bands
        else "substantive_explanatory"
    )
    combined_reason = "; ".join(
        dict.fromkeys(res.explanation.strip() for res in chunk_results)
    )
    return _finish(
        status="assessed",
        primary=primary,
        tags=filtered_tags,
        band=resolved_band,
        reason=combined_reason,
    )
