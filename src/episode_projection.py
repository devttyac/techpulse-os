"""TP42 managed episode projection, strict cross-consumer joins, and chat read view.

Projects committed StateStore (schema_v6) episodes for:
- GET /api/episodes (lightweight summaries of active non-retired episodes)
- GET /api/episodes/{episode_id} (full SourceUnit/briefing/practice/chapter/audio/lifecycle view)
- GET /api/episodes/{episode_id}/chat (read-only non-secret chat attempts and ordered events)

Enforces identical (episode_id, article_id, version_id, passage_id) joins across
selection, briefings, practice cards, chapters, main audio, chat, and ZIP export,
and fails closed on corrupt or missing SourceUnit evidence without ep-142 fallback.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from urllib.parse import urlparse
import uuid

from src.audio_contracts import (
    format_duration_mm_ss,
    is_valid_single_presenter,
    validate_main_audio_store_metadata,
)
from src.chat.events import read_chat_conversation
from src.content_availability import DOMAIN_ORDER
from src.evidence_contracts import Passage, SourceUnit, validate_source_unit
from src.evidence_store import EvidenceStore, EvidenceUnavailable
from src.generation.briefing import (
    _job_id,
    build_practice_cards,
    reject_legacy_briefing_payload,
)
from src.generation.briefing_contracts import (
    ALLOWED_PRIMARY_DOMAINS,
    ArticleBriefing,
    BriefingEvidenceRecipe,
    BriefingJobResult,
    BriefingTakeaway,
    InterviewAngle,
    PracticalImplication,
    PracticeCard,
)
from src.generation.narration_contracts import CUE_ALIGNMENT_STATUSES
from src.generation.support_contracts import (
    AnswerExplanation,
    AtomicVerificationResult,
    CitationRef,
    ClaimUnit,
    ContextGroupAccounting,
    ValidatedSupportMap,
)
from src.publication_pipeline import EPISODE_SCHEMA
from src.state_store import StateStore, StoreIntegrityError
from src.tts_engine import verify_decoded_audio_bytes


_EPISODE_ID_RE = re.compile(r"ep-([0-9]+)\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_UNIT_PREFIX = "source-unit:"
_FORBIDDEN_BRIEFING_DICT_KEYS = frozenset({
    "domain_audio",
    "listen_url",
    "listen_control",
    "narration_script",
    "audio_url",
    "domain_narration",
    "flashcards",
})
_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{20,}"
    r"|(?<![A-Za-z0-9])sk-[0-9A-Za-z_-]{16,}"
    r"|(?<![A-Za-z0-9])Bearer\s+[A-Za-z0-9._~+/=-]{16,}"
)


class EpisodeProjectionError(Exception):
    """Fail-closed error raised when a managed episode or join check fails."""

    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail


def safe_url(value: Any) -> str:
    """Return value only if it is an absolute http(s) URL; otherwise an empty string.

    Blocks javascript:, data:, file: and credential-bearing URLs. Callers must
    still escape when interpolating into HTML.
    """
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if not candidate:
        return ""
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return ""
    try:
        if (
            parsed.scheme.lower() in ("http", "https")
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in candidate)
            and "\\" not in candidate
            and (parsed.port is None or 0 < parsed.port <= 65535)
        ):
            return candidate
    except ValueError:
        return ""
    return ""


def _scrub_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return _SECRET_RE.sub("[redacted]", value)


def _format_locator_summary(locator: Any) -> str:
    kind = getattr(locator, "kind", "")
    details = getattr(locator, "details", {}) or {}
    if kind == "html":
        return str(details.get("selector", "html"))
    if kind == "document":
        return str(details.get("section", "document"))
    if kind == "pdf":
        return f"page {details.get('page', '?')}, {details.get('region', '')}".strip(", ")
    if kind == "repository":
        commit = str(details.get("commit", ""))[:12]
        path = details.get("path", "")
        return f"{path}:{details.get('start_line', '?')}-{details.get('end_line', '?')} @ {commit}"
    if kind == "discussion":
        member = details.get("member_id", "")
        parent = details.get("parent_id")
        return f"member {member}" + (f" (parent {parent})" if parent else "")
    if kind == "transcript":
        speaker = details.get("speaker", "")
        start = details.get("cue_start", "")
        end = details.get("cue_end", "")
        span = f"{start}-{end}" if start or end else ""
        return " ".join(part for part in (speaker, span) if part) or "transcript"
    return str(kind or "unknown")


def _episode_number(episode_id: str, metadata: dict[str, Any]) -> int:
    match = _EPISODE_ID_RE.fullmatch(episode_id)
    if not match:
        raise EpisodeProjectionError(404, "unknown_episode", "Episode not found")
    parsed_num = int(match.group(1))
    meta_num = metadata.get("episode_number")
    if meta_num is not None:
        if type(meta_num) is not int or meta_num != parsed_num:
            raise EpisodeProjectionError(409, "episode_number_mismatch", "Managed episode number mismatch")
    return parsed_num


def _open_store(state_root: str | Path) -> StateStore:
    try:
        return StateStore.open(state_root)
    except sqlite3.Error as exc:
        raise EpisodeProjectionError(
            503, "store_busy", "Managed episode store temporarily unavailable"
        ) from exc
    except (StoreIntegrityError, OSError) as exc:
        raise EpisodeProjectionError(
            409, "store_unavailable", "Managed episode store is unavailable or corrupt"
        ) from exc


def _load_validated_units(
    store: StateStore,
    episode_id: str,
    record: dict[str, Any],
    *,
    acquire_leases: bool = True,
    environ: Any = None,
) -> tuple[
    list[SourceUnit],
    dict[tuple[str, str], SourceUnit],
    dict[tuple[str, str, str], Passage],
]:
    metadata = record["metadata"]
    artifacts = record["artifacts"]
    if "id" in metadata and metadata["id"] != episode_id:
        raise EpisodeProjectionError(409, "episode_id_mismatch", "Managed episode identity mismatch")

    unit_artifact_ids = [aid for aid in artifacts if isinstance(aid, str) and aid.startswith(_UNIT_PREFIX)]
    declared_versions = metadata.get("article_version_ids")
    if declared_versions is not None:
        if (
            not isinstance(declared_versions, list)
            or any(type(v) is not str or not _SHA256_RE.fullmatch(v) for v in declared_versions)
            or len(set(declared_versions)) != len(declared_versions)
        ):
            raise EpisodeProjectionError(409, "invalid_article_versions", "Invalid article version bindings")
        artifact_versions = [aid[len(_UNIT_PREFIX):] for aid in unit_artifact_ids]
        if declared_versions != artifact_versions:
            raise EpisodeProjectionError(
                409,
                "article_version_join_mismatch",
                "Episode article_version_ids do not match bound source-unit artifacts",
            )

    if metadata.get("schema") == EPISODE_SCHEMA and not unit_artifact_ids:
        raise EpisodeProjectionError(
            409, "missing_source_units", "Managed episode has no bound saved full articles"
        )

    leases: list[str] = []
    units: list[SourceUnit] = []
    units_by_key: dict[tuple[str, str], SourceUnit] = {}
    seen_articles: dict[str, str] = {}
    passages_by_key: dict[tuple[str, str, str], Passage] = {}
    evidence = EvidenceStore(store)

    try:
        for aid in unit_artifact_ids:
            version_id = aid[len(_UNIT_PREFIX):]
            if not _SHA256_RE.fullmatch(version_id):
                raise EpisodeProjectionError(409, "invalid_source_unit_id", "Invalid source unit identifier")
            if acquire_leases:
                lease_id = "project-" + uuid.uuid4().hex
                try:
                    store.acquire_lifecycle_lease(lease_id, aid)
                except (StoreIntegrityError, ValueError, OSError, sqlite3.Error) as exc:
                    raise EpisodeProjectionError(
                        409, "source_unit_unavailable", "Saved source unit cannot be leased"
                    ) from exc
                leases.append(lease_id)
            try:
                unit = evidence.read(version_id, environ=environ)
                validated = validate_source_unit(unit)
            except (EvidenceUnavailable, StoreIntegrityError, ValueError, TypeError, AttributeError) as exc:
                raise EpisodeProjectionError(
                    409, "source_unit_corrupt", "Saved full article is missing or failed integrity check"
                ) from exc
            if validated.completion.confirmed_complete is not True or validated.version_id != version_id:
                raise EpisodeProjectionError(
                    409, "source_unit_incomplete", "Saved full article is incomplete or mismatched"
                )
            prev_ver = seen_articles.get(validated.article_id)
            if prev_ver is not None and prev_ver != validated.version_id:
                raise EpisodeProjectionError(
                    409, "conflicting_article_versions", "Conflicting saved versions for the same article"
                )
            seen_articles[validated.article_id] = validated.version_id
            units.append(validated)
            units_by_key[(validated.article_id, validated.version_id)] = validated
            for passage in validated.passages:
                passages_by_key[(validated.article_id, validated.version_id, passage.passage_id)] = passage
    finally:
        for lease_id in leases:
            try:
                store.release_lifecycle_lease(lease_id)
            except (StoreIntegrityError, sqlite3.Error, OSError):
                pass

    return units, units_by_key, passages_by_key


def _project_source_unit(unit: SourceUnit) -> dict[str, Any]:
    block_by_id = {b.block_id: b for b in unit.blocks}
    block_index = {b.block_id: idx for idx, b in enumerate(unit.blocks)}

    def _block_summary(b: Any) -> dict[str, Any]:
        return {
            "block_id": b.block_id,
            "kind": b.kind,
            "text": b.text,
            "source_locator": {
                "kind": b.source_locator.kind,
                "details": deepcopy(b.source_locator.details),
            },
        }

    whole_qualifications = [b for b in unit.blocks if b.kind == "qualification"]
    blocks_out = []
    for block in unit.blocks:
        blocks_out.append({
            "block_id": block.block_id,
            "kind": block.kind,
            "text": block.text,
            "source_locator": {
                "kind": block.source_locator.kind,
                "details": deepcopy(block.source_locator.details),
            },
            "relations": [
                {"relation": rel.relation, "target_block_id": rel.target_block_id}
                for rel in block.relations
            ],
        })

    passages_out = []
    for passage in unit.passages:
        idx = block_index.get(passage.block_id, -1)
        block = block_by_id.get(passage.block_id)
        adjacent = []
        if idx > 0:
            adjacent.append(_block_summary(unit.blocks[idx - 1]))
        if 0 <= idx < len(unit.blocks) - 1:
            adjacent.append(_block_summary(unit.blocks[idx + 1]))
        qualifying = []
        seen_q: set[str] = set()
        for q_block in whole_qualifications:
            if any(rel.relation == "qualifies" and rel.target_block_id == passage.block_id for rel in q_block.relations):
                seen_q.add(q_block.block_id)
                qualifying.append(_block_summary(q_block))
        for q_block in whole_qualifications:
            if q_block.block_id not in seen_q:
                qualifying.append(_block_summary(q_block))

        passages_out.append({
            "passage_id": passage.passage_id,
            "article_id": unit.article_id,
            "version_id": passage.version_id,
            "block_id": passage.block_id,
            "block_kind": block.kind if block is not None else "",
            "start": passage.start,
            "end": passage.end,
            "text": passage.text,
            "source_locator": {
                "kind": passage.source_locator.kind,
                "details": deepcopy(passage.source_locator.details),
            },
            "locator_summary": _format_locator_summary(passage.source_locator),
            "adjacent_blocks": adjacent,
            "qualifying_blocks": qualifying,
        })

    title = next((b.text.strip() for b in unit.blocks if b.kind == "heading" and b.text.strip()), unit.article_id)
    return {
        "schema_version": unit.schema_version,
        "article_id": unit.article_id,
        "version_id": unit.version_id,
        "title": title,
        "source_kind": unit.source_kind,
        "unit_scope": unit.unit_scope,
        "normalized_sha256": unit.normalized_sha256,
        "publication": {
            "publisher": unit.publication.publisher,
            "source_url": safe_url(unit.publication.source_url),
            "events": [
                {
                    "event_type": ev.event_type,
                    "status": ev.status,
                    "raw_value": ev.raw_value,
                    "source_location": ev.source_location,
                    "precision": ev.precision,
                    "offset": ev.offset,
                    "owner": ev.owner,
                    "conflicting_values": list(ev.conflicting_values),
                    "explanation": ev.explanation,
                }
                for ev in unit.publication.events
            ],
        },
        "blocks": blocks_out,
        "passages": passages_out,
    }


def _reconstruct_citation_ref(
    raw: Any,
    passages_by_key: dict[tuple[str, str, str], Passage],
    *,
    expected_article_id: str | None = None,
    expected_version_id: str | None = None,
) -> CitationRef:
    if not isinstance(raw, dict):
        raise EpisodeProjectionError(409, "invalid_citation", "Citation must be an object")
    try:
        ref = CitationRef(
            article_id=raw["article_id"],
            version_id=raw["version_id"],
            passage_id=raw["passage_id"],
            start=raw["start"],
            end=raw["end"],
            quoted_span=raw["quoted_span"],
        )
    except (KeyError, TypeError) as exc:
        raise EpisodeProjectionError(409, "invalid_citation", "Citation fields missing") from exc
    if (
        type(ref.article_id) is not str
        or type(ref.version_id) is not str
        or type(ref.passage_id) is not str
        or type(ref.start) is not int
        or type(ref.end) is not int
        or type(ref.quoted_span) is not str
    ):
        raise EpisodeProjectionError(409, "invalid_citation", "Citation field types invalid")
    if expected_article_id is not None and ref.article_id != expected_article_id:
        raise EpisodeProjectionError(409, "citation_article_mismatch", "Citation article_id mismatch")
    if expected_version_id is not None and ref.version_id != expected_version_id:
        raise EpisodeProjectionError(409, "citation_version_mismatch", "Citation version_id mismatch")
    passage = passages_by_key.get((ref.article_id, ref.version_id, ref.passage_id))
    if passage is None:
        raise EpisodeProjectionError(
            409, "citation_passage_mismatch", "Citation references non-member or missing passage"
        )
    if ref.start < 0 or ref.end <= ref.start or ref.end > len(passage.text):
        raise EpisodeProjectionError(409, "citation_span_bounds", "Citation span out of bounds")
    if passage.text[ref.start:ref.end] != ref.quoted_span:
        raise EpisodeProjectionError(409, "citation_span_mismatch", "Citation quoted span mismatch")
    return ref


def _reconstruct_claim_unit(
    raw: Any,
    passages_by_key: dict[tuple[str, str, str], Passage],
    *,
    expected_article_id: str | None = None,
    expected_version_id: str | None = None,
) -> ClaimUnit:
    if not isinstance(raw, dict):
        raise EpisodeProjectionError(409, "invalid_claim", "Claim must be an object")
    cites = tuple(
        _reconstruct_citation_ref(
            c,
            passages_by_key,
            expected_article_id=expected_article_id,
            expected_version_id=expected_version_id,
        )
        for c in (raw.get("citations") or [])
    )
    return ClaimUnit(
        claim_id=raw["claim_id"],
        claim_text=raw["claim_text"],
        claim_type=raw["claim_type"],
        citations=cites,
        caveat_block_ids=tuple(raw.get("caveat_block_ids") or ()),
        publisher_attribution=raw["publisher_attribution"],
        cross_article_relation=bool(raw.get("cross_article_relation", False)),
        target_article_ids=tuple(raw.get("target_article_ids") or ()),
    )


def _reconstruct_support_map(
    raw: Any,
    passages_by_key: dict[tuple[str, str, str], Passage],
    *,
    expected_article_id: str,
    expected_version_id: str,
) -> ValidatedSupportMap:
    if not isinstance(raw, dict):
        raise EpisodeProjectionError(409, "invalid_support_map", "Briefing support_map must be an object")
    exp_raw = raw.get("explanation")
    explanation = None
    if isinstance(exp_raw, dict):
        explanation = AnswerExplanation(
            evidence_support=tuple(exp_raw.get("evidence_support") or ()),
            interpretation=exp_raw.get("interpretation", ""),
            uncertainty=exp_raw.get("uncertainty", ""),
            derived_from_thought_summary=bool(exp_raw.get("derived_from_thought_summary", False)),
        )
    bound_pairs = tuple(
        tuple(pair) for pair in (raw.get("bound_unit_versions") or ())
        if isinstance(pair, (list, tuple)) and len(pair) == 2
    )
    claims = tuple(
        _reconstruct_claim_unit(
            c,
            passages_by_key,
            expected_article_id=expected_article_id,
            expected_version_id=expected_version_id,
        )
        for c in (raw.get("claims") or ())
    )
    verdicts = tuple(
        AtomicVerificationResult(
            claim_id=v["claim_id"],
            verdict=v["verdict"],
            exact_evidence_spans=tuple(v.get("exact_evidence_spans") or ()),
            missing_assumptions=tuple(v.get("missing_assumptions") or ()),
            lost_qualifications=tuple(v.get("lost_qualifications") or ()),
            attribution_conflict=bool(v.get("attribution_conflict", False)),
            numeric_unit_mismatch=bool(v.get("numeric_unit_mismatch", False)),
            reason=v.get("reason", ""),
        )
        for v in (raw.get("verdicts") or ())
    )
    groups = tuple(
        ContextGroupAccounting(
            claim_id=g["claim_id"],
            group_ids=tuple(g.get("group_ids") or ()),
            verified_group_ids=tuple(g.get("verified_group_ids") or ()),
            required_caveat_block_ids=tuple(g.get("required_caveat_block_ids") or ()),
            covered_caveat_block_ids=tuple(g.get("covered_caveat_block_ids") or ()),
            all_groups_verified=bool(g.get("all_groups_verified", False)),
            all_caveats_covered=bool(g.get("all_caveats_covered", False)),
            aggregate_resolved=bool(g.get("aggregate_resolved", False)),
        )
        for g in (raw.get("group_accounting") or ())
    )
    return ValidatedSupportMap(
        schema_version=raw["schema_version"],
        valid=raw["valid"],
        withheld=raw["withheld"],
        bound_unit_versions=bound_pairs,
        claims=claims,
        verdicts=verdicts,
        explanation=explanation,
        failure_reasons=tuple(raw.get("failure_reasons") or ()),
        support_map_digest=raw["support_map_digest"],
        group_accounting=groups,
    )


def _reconstruct_briefing_job(
    raw: Any,
    episode_id: str,
    units_by_key: dict[tuple[str, str], SourceUnit],
    passages_by_key: dict[tuple[str, str, str], Passage],
) -> BriefingJobResult:
    if not isinstance(raw, dict):
        raise EpisodeProjectionError(409, "invalid_briefing_job", "Briefing job must be an object")
    if set(raw) & _FORBIDDEN_BRIEFING_DICT_KEYS or raw.get("content_basis") in ("rss_summaries", "rss_excerpts", "generic_card"):
        raise EpisodeProjectionError(409, "legacy_briefing_rejected", "Legacy briefing or domain audio field rejected")
    try:
        job_ep = raw["episode_id"]
        article_id = raw["article_id"]
        version_id = raw["version_id"]
        primary_domain = raw["primary_domain"]
        status = raw["status"]
        job_id = raw["job_id"]
        attempt_number = raw["attempt_number"]
        article_title = raw["article_title"]
        publisher_url = raw["publisher_url"]
        manual_retry_allowed = raw["manual_retry_allowed"]
        failure_reason = raw.get("failure_reason")
        recipe_digest = raw.get("recipe_digest")
    except KeyError as exc:
        raise EpisodeProjectionError(409, "invalid_briefing_job", "Briefing job fields missing") from exc

    if job_ep != episode_id:
        raise EpisodeProjectionError(409, "briefing_episode_mismatch", "Briefing job episode_id mismatch")
    unit = units_by_key.get((article_id, version_id))
    if unit is None:
        raise EpisodeProjectionError(409, "briefing_unit_mismatch", "Briefing references unknown article or version")
    if primary_domain not in ALLOWED_PRIMARY_DOMAINS:
        raise EpisodeProjectionError(409, "invalid_briefing_domain", "Invalid briefing primary domain")
    if status not in ("available", "briefing_unavailable"):
        raise EpisodeProjectionError(409, "invalid_briefing_status", "Invalid briefing job status")
    if job_id != _job_id(episode_id, article_id, version_id):
        raise EpisodeProjectionError(409, "briefing_job_id_mismatch", "Briefing job_id mismatch")
    if (
        type(attempt_number) is not int
        or attempt_number < (1 if status == "available" else 0)
        or type(manual_retry_allowed) is not bool
    ):
        raise EpisodeProjectionError(409, "invalid_briefing_job", "Invalid briefing attempt metadata")

    briefing_obj: ArticleBriefing | None = None
    b_raw = raw.get("briefing")
    if status == "available":
        if not isinstance(b_raw, dict):
            raise EpisodeProjectionError(409, "missing_briefing_payload", "Available briefing job lacks briefing payload")
        if set(b_raw) & _FORBIDDEN_BRIEFING_DICT_KEYS:
            raise EpisodeProjectionError(409, "legacy_briefing_rejected", "Forbidden audio/legacy key in briefing")
        try:
            takeaways = tuple(
                BriefingTakeaway(
                    claim_id=t["claim_id"],
                    text=t["text"],
                    attribution_label=t["attribution_label"],
                    citations=tuple(
                        _reconstruct_citation_ref(
                            c, passages_by_key, expected_article_id=article_id, expected_version_id=version_id
                        )
                        for c in t["citations"]
                    ),
                    caveat_block_ids=tuple(t.get("caveat_block_ids") or ()),
                    caveats=tuple(t.get("caveats") or ()),
                )
                for t in b_raw["takeaways"]
            )
            pi_raw = b_raw["practical_implication"]
            practical_implication = PracticalImplication(
                claim_id=pi_raw["claim_id"],
                text=pi_raw["text"],
                attribution_label=pi_raw["attribution_label"],
                citations=tuple(
                    _reconstruct_citation_ref(
                        c, passages_by_key, expected_article_id=article_id, expected_version_id=version_id
                    )
                    for c in pi_raw["citations"]
                ),
                caveat_block_ids=tuple(pi_raw.get("caveat_block_ids") or ()),
                caveats=tuple(pi_raw.get("caveats") or ()),
            )
            ang_raw = b_raw.get("interview_angle")
            interview_angle = None
            if ang_raw is not None:
                interview_angle = InterviewAngle(
                    question=ang_raw["question"],
                    talking_points=tuple(ang_raw["talking_points"]),
                    claim_ids=tuple(ang_raw["claim_ids"]),
                    citations=tuple(
                        _reconstruct_citation_ref(
                            c, passages_by_key, expected_article_id=article_id, expected_version_id=version_id
                        )
                        for c in ang_raw["citations"]
                    ),
                    publisher_url=ang_raw["publisher_url"],
                    article_id=ang_raw["article_id"],
                    version_id=ang_raw["version_id"],
                    is_hypothetical=ang_raw["is_hypothetical"],
                    hypothetical_label=ang_raw["hypothetical_label"],
                    angle_digest=ang_raw["angle_digest"],
                )
            rec_raw = b_raw["recipe"]
            passage_ids = tuple(rec_raw["passage_ids"])
            for pid in passage_ids:
                if (article_id, version_id, pid) not in passages_by_key:
                    raise EpisodeProjectionError(
                        409, "briefing_recipe_passage_mismatch", "Briefing recipe cites non-member passage"
                    )
            recipe = BriefingEvidenceRecipe(
                schema_version=rec_raw["schema_version"],
                episode_id=rec_raw["episode_id"],
                article_id=rec_raw["article_id"],
                version_id=rec_raw["version_id"],
                source_kind=rec_raw["source_kind"],
                unit_scope=rec_raw["unit_scope"],
                primary_domain=rec_raw["primary_domain"],
                publisher_name=rec_raw["publisher_name"],
                publisher_url=rec_raw["publisher_url"],
                generator_id=rec_raw["generator_id"],
                validator_id=rec_raw["validator_id"],
                t57_receipt_digest=rec_raw["t57_receipt_digest"],
                support_map_digest=rec_raw["support_map_digest"],
                passage_ids=passage_ids,
                recipe_digest=rec_raw["recipe_digest"],
            )
            support_map = _reconstruct_support_map(
                b_raw["support_map"],
                passages_by_key,
                expected_article_id=article_id,
                expected_version_id=version_id,
            )
            briefing_obj = ArticleBriefing(
                episode_id=b_raw["episode_id"],
                article_id=b_raw["article_id"],
                version_id=b_raw["version_id"],
                primary_domain=b_raw["primary_domain"],
                article_title=b_raw["article_title"],
                publisher_name=b_raw["publisher_name"],
                publisher_url=b_raw["publisher_url"],
                source_kind=b_raw["source_kind"],
                unit_scope=b_raw["unit_scope"],
                summary=b_raw["summary"],
                summary_claim_id=b_raw["summary_claim_id"],
                takeaways=takeaways,
                practical_implication=practical_implication,
                interview_angle=interview_angle,
                recipe=recipe,
                support_map=support_map,
            )
        except EpisodeProjectionError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise EpisodeProjectionError(409, "invalid_briefing_structure", "Briefing payload is malformed") from exc

        if (
            briefing_obj.source_kind != unit.source_kind
            or briefing_obj.unit_scope != unit.unit_scope
            or briefing_obj.publisher_name != unit.publication.publisher
            or briefing_obj.publisher_url != unit.publication.source_url
            or not safe_url(briefing_obj.publisher_url)
        ):
            raise EpisodeProjectionError(409, "briefing_unit_provenance_mismatch", "Briefing provenance differs from SourceUnit")
    elif b_raw is not None:
        raise EpisodeProjectionError(409, "unavailable_job_has_briefing", "Unavailable briefing job cannot embed briefing")
    elif safe_url(publisher_url) != safe_url(unit.publication.source_url):
        raise EpisodeProjectionError(409, "briefing_url_mismatch", "Unavailable briefing URL differs from SourceUnit")

    job = BriefingJobResult(
        job_id=job_id,
        attempt_number=attempt_number,
        episode_id=episode_id,
        article_id=article_id,
        version_id=version_id,
        primary_domain=primary_domain,
        status=status,
        article_title=article_title,
        publisher_url=publisher_url,
        briefing=briefing_obj,
        failure_reason=failure_reason,
        manual_retry_allowed=manual_retry_allowed,
        recipe_digest=recipe_digest,
    )
    if status == "available":
        ok, err = reject_legacy_briefing_payload(job)
        if not ok:
            raise EpisodeProjectionError(409, "briefing_validation_failed", f"Briefing validation failed: {err}")
    return job


def _serialize_briefing_job(job: BriefingJobResult) -> dict[str, Any]:
    data = asdict(job)
    data["publisher_url"] = safe_url(job.publisher_url)
    if data.get("briefing") is not None:
        data["briefing"]["publisher_url"] = safe_url(data["briefing"].get("publisher_url"))
        if data["briefing"].get("interview_angle") is not None:
            data["briefing"]["interview_angle"]["publisher_url"] = safe_url(
                data["briefing"]["interview_angle"].get("publisher_url")
            )
        if data["briefing"].get("recipe") is not None:
            data["briefing"]["recipe"]["publisher_url"] = safe_url(
                data["briefing"]["recipe"].get("publisher_url")
            )
    return data


def _serialize_practice_card(card: PracticeCard) -> dict[str, Any]:
    data = asdict(card)
    data["publisher_url"] = safe_url(card.publisher_url)
    bullets = [
        pt if isinstance(pt, str) and pt.lstrip().startswith("- ") else f"- {pt}"
        for pt in card.back_talking_points
        if isinstance(pt, str) and pt.strip()
    ]
    data["answer"] = "\n".join(bullets)
    return data


def _extract_briefings_and_practice(
    store: StateStore,
    episode_id: str,
    record: dict[str, Any],
    units_by_key: dict[tuple[str, str], SourceUnit],
    passages_by_key: dict[tuple[str, str, str], Passage],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    metadata = record["metadata"]
    if set(metadata) & {"domain_audio", "flashcards", "takeaways"} and metadata.get("schema") == EPISODE_SCHEMA:
        raise EpisodeProjectionError(409, "legacy_fields_in_managed_episode", "Legacy briefing/audio keys forbidden")

    raw_jobs: list[Any] = []
    explicit_cards = metadata.get("practice_cards")
    batch = metadata.get("briefing_batch")
    if batch is None:
        for aid in record["artifacts"]:
            if isinstance(aid, str) and (aid.startswith("briefing-batch:") or aid.startswith("briefings:")):
                stored = store.read_artifact(aid)
                if stored is None:
                    raise EpisodeProjectionError(409, "briefing_artifact_missing", "Bound briefing artifact missing")
                try:
                    batch = json.loads(stored[0].decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise EpisodeProjectionError(409, "briefing_artifact_corrupt", "Bound briefing artifact unreadable") from exc
                break

    if batch is not None:
        if not isinstance(batch, dict) or not isinstance(batch.get("jobs"), list):
            raise EpisodeProjectionError(409, "invalid_briefing_batch", "Invalid briefing_batch structure")
        raw_jobs = batch["jobs"]
        if explicit_cards is None and "practice_cards" in batch:
            explicit_cards = batch["practice_cards"]
    elif "briefing_jobs" in metadata:
        if not isinstance(metadata["briefing_jobs"], list):
            raise EpisodeProjectionError(409, "invalid_briefing_jobs", "briefing_jobs must be a list")
        raw_jobs = metadata["briefing_jobs"]
    elif "briefings" in metadata:
        b = metadata["briefings"]
        if isinstance(b, list):
            raw_jobs = b
        elif isinstance(b, dict):
            for dom in DOMAIN_ORDER:
                items = b.get(dom, [])
                if not isinstance(items, list):
                    raise EpisodeProjectionError(409, "invalid_briefings", "briefings domain entry must be a list")
                raw_jobs.extend(items)
        else:
            raise EpisodeProjectionError(409, "invalid_briefings", "briefings must be a list or domain map")

    validated_jobs: list[BriefingJobResult] = []
    seen_job_keys: set[tuple[str, str]] = set()
    for raw_job in raw_jobs:
        job = _reconstruct_briefing_job(raw_job, episode_id, units_by_key, passages_by_key)
        key = (job.article_id, job.version_id)
        if key in seen_job_keys:
            raise EpisodeProjectionError(409, "duplicate_briefing_job", "Duplicate briefing job for article version")
        seen_job_keys.add(key)
        validated_jobs.append(job)

    projected_cards = build_practice_cards(tuple(validated_jobs))
    if explicit_cards is not None:
        if not isinstance(explicit_cards, list):
            raise EpisodeProjectionError(409, "invalid_practice_cards", "practice_cards must be a list")
        expected_by_id = {c.card_id: c for c in projected_cards}
        if len(explicit_cards) != len(projected_cards):
            raise EpisodeProjectionError(409, "practice_card_mismatch", "Practice cards do not match validated angles")
        for raw_card in explicit_cards:
            if not isinstance(raw_card, dict):
                raise EpisodeProjectionError(409, "invalid_practice_card", "Practice card must be an object")
            cid = raw_card.get("card_id")
            expected = expected_by_id.get(cid)
            if expected is None:
                raise EpisodeProjectionError(409, "practice_card_unbacked", "Practice card has no validated InterviewAngle")
            if raw_card.get("episode_id") != episode_id:
                raise EpisodeProjectionError(409, "practice_card_episode_mismatch", "Practice card episode_id mismatch")
            if (raw_card.get("article_id"), raw_card.get("version_id")) != (expected.article_id, expected.version_id):
                raise EpisodeProjectionError(409, "practice_card_unit_mismatch", "Practice card article/version mismatch")
            if raw_card.get("source_angle_digest") != expected.source_angle_digest:
                raise EpisodeProjectionError(409, "practice_card_digest_mismatch", "Practice card digest mismatch")
            raw_cites = raw_card.get("citations") or []
            if len(raw_cites) != len(expected.citations):
                raise EpisodeProjectionError(409, "practice_card_citation_mismatch", "Practice card citation count mismatch")
            for rc in raw_cites:
                _reconstruct_citation_ref(
                    rc, passages_by_key, expected_article_id=expected.article_id, expected_version_id=expected.version_id
                )

    serialized_jobs = [_serialize_briefing_job(j) for j in validated_jobs]
    by_domain: dict[str, list[dict[str, Any]]] = {d: [] for d in DOMAIN_ORDER}
    for job_dict in serialized_jobs:
        by_domain[job_dict["primary_domain"]].append(job_dict)

    return serialized_jobs, by_domain, [_serialize_practice_card(c) for c in projected_cards]


def _validate_metadata_chapters(
    raw_chapters: Any,
    units_by_key: dict[tuple[str, str], SourceUnit],
    passages_by_key: dict[tuple[str, str, str], Passage],
    *,
    seeks_enabled: bool,
) -> list[dict[str, Any]]:
    if raw_chapters is None:
        return []
    if not isinstance(raw_chapters, list):
        raise EpisodeProjectionError(409, "invalid_chapters", "Chapters must be a list")
    out: list[dict[str, Any]] = []
    for ch in raw_chapters:
        if not isinstance(ch, dict):
            raise EpisodeProjectionError(409, "invalid_chapter", "Chapter must be an object")
        cited_pairs = []
        for pair in ch.get("cited_versions") or []:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise EpisodeProjectionError(409, "invalid_chapter_cited_versions", "Invalid chapter cited_versions")
            aid, vid = pair[0], pair[1]
            if units_by_key and (aid, vid) not in units_by_key:
                raise EpisodeProjectionError(409, "chapter_unit_mismatch", "Chapter cites non-member article/version")
            cited_pairs.append([aid, vid])
        citations_out = []
        for raw_cite in ch.get("citations") or []:
            ref = _reconstruct_citation_ref(raw_cite, passages_by_key) if passages_by_key else None
            if ref is not None:
                citations_out.append(asdict(ref))
            elif isinstance(raw_cite, dict):
                citations_out.append(deepcopy(raw_cite))
        urls = [safe_url(u) for u in (ch.get("publisher_urls") or [])]
        if ch.get("source_url"):
            urls = urls or [safe_url(ch["source_url"])]
        onset = ch.get("measured_start_seconds")
        if onset is None and "seconds" in ch:
            onset = ch.get("seconds")
        seconds = float(onset) if (seeks_enabled and onset is not None) else None
        time_label = format_duration_mm_ss(seconds) if seconds is not None else None
        domain = ch.get("primary_domain") or ch.get("domain") or ""
        title = ch.get("chapter_title") or ch.get("title") or ""
        out.append({
            "story_id": ch.get("story_id", ""),
            "primary_domain": domain,
            "domain": domain,
            "title": title,
            "chapter_title": title,
            "cited_versions": cited_pairs,
            "citations": citations_out,
            "publisher_urls": [u for u in urls if u],
            "seconds": seconds,
            "time": time_label,
            "measured_start_seconds": seconds,
        })
    return out


def _project_audio_and_chapters(
    store: StateStore,
    episode_id: str,
    record: dict[str, Any],
    units_by_key: dict[tuple[str, str], SourceUnit],
    passages_by_key: dict[tuple[str, str, str], Passage],
    *,
    retired: bool,
) -> dict[str, Any]:
    metadata = record["metadata"]
    if metadata.get("schema") == EPISODE_SCHEMA and "hosts" in metadata:
        if isinstance(metadata["hosts"], str) and not is_valid_single_presenter(metadata["hosts"]):
            raise EpisodeProjectionError(
                409, "legacy_hosts_in_managed_episode", "Dual-host Host A/B metadata forbidden in managed episode"
            )

    raw_presenter = metadata.get("presenter") or metadata.get("presenter_name")
    presenter: str | None = None
    if raw_presenter is not None:
        if not is_valid_single_presenter(raw_presenter):
            raise EpisodeProjectionError(409, "invalid_presenter", "Managed episode presenter identity invalid")
        presenter = str(raw_presenter).strip()

    audio_meta = metadata.get("audio")
    audio_url = ""
    audio_reason = "Audio unavailable"
    if retired:
        audio_reason = "Episode media retired"
    elif isinstance(audio_meta, dict):
        audio_reason = audio_meta.get("reason") or ("Audio unavailable" if audio_meta.get("status") != "available" else "Retained audio unavailable")

    artifact = None
    if (
        not retired
        and isinstance(audio_meta, dict)
        and audio_meta.get("status") == "available"
        and isinstance(audio_meta.get("artifact_id"), str)
        and audio_meta["artifact_id"].startswith(f"main-audio:{episode_id}:")
        and audio_meta["artifact_id"] in record["artifacts"]
    ):
        artifact_id = audio_meta["artifact_id"]
        lease_id = "proj-audio-" + uuid.uuid4().hex
        leased = False
        try:
            store.acquire_lifecycle_lease(lease_id, artifact_id)
            leased = True
            stored = store.read_artifact(artifact_id)
            if stored is not None:
                body, store_meta = stored
                ok, _reason, verified_artifact = validate_main_audio_store_metadata(
                    store_meta,
                    expected_episode_id=episode_id,
                    expected_artifact_id=artifact_id,
                    audio_bytes=body,
                )
                row = store._db.execute(
                    "SELECT kind FROM artifacts WHERE artifact_id = ?", (artifact_id,)
                ).fetchone()
                if (
                    ok
                    and verified_artifact is not None
                    and row is not None
                    and row[0] == "main_audio"
                    and verify_decoded_audio_bytes(
                        body,
                        expected_sha256=verified_artifact.content_sha256,
                        expected_byte_length=verified_artifact.byte_length,
                    ).valid
                ):
                    artifact = verified_artifact
        except sqlite3.Error as exc:
            raise EpisodeProjectionError(
                503, "store_busy", "Audio verification temporarily unavailable"
            ) from exc
        except (StoreIntegrityError, ValueError, OSError):
            artifact = None
        finally:
            if leased:
                try:
                    store.release_lifecycle_lease(lease_id)
                except (StoreIntegrityError, sqlite3.Error, OSError):
                    pass

    if artifact is not None:
        if units_by_key:
            for aid, vid in artifact.recipe.bound_unit_versions:
                if (aid, vid) not in units_by_key:
                    raise EpisodeProjectionError(
                        409, "audio_unit_join_mismatch", "Audio recipe binds non-member article or version"
                    )
            for ch in artifact.cue_contract.chapters:
                for aid, vid in ch.cited_versions:
                    if (aid, vid) not in units_by_key:
                        raise EpisodeProjectionError(
                            409, "chapter_unit_join_mismatch", "Chapter binds non-member article or version"
                        )
                for ref in ch.citations:
                    _reconstruct_citation_ref(asdict(ref), passages_by_key)

        meta_cue = metadata.get("cue_contract")
        if isinstance(meta_cue, dict) and meta_cue.get("script_digest"):
            if meta_cue["script_digest"] != artifact.recipe.script_digest:
                raise EpisodeProjectionError(
                    409, "audio_script_digest_mismatch", "Metadata cue_contract contradicts committed audio"
                )

        cue = artifact.cue_contract
        cue_status = cue.status
        seeks_enabled = bool(cue.seeks_enabled and cue_status == "measured_aligned")
        chapters = []
        for ch in cue.chapters:
            onset = ch.measured_start_seconds if seeks_enabled else None
            chapters.append({
                "story_id": ch.story_id,
                "primary_domain": ch.primary_domain,
                "domain": ch.primary_domain,
                "title": ch.chapter_title,
                "chapter_title": ch.chapter_title,
                "cited_versions": [[aid, vid] for aid, vid in ch.cited_versions],
                "citations": [asdict(ref) for ref in ch.citations],
                "publisher_urls": [u for u in (safe_url(url) for url in ch.publisher_urls) if u],
                "seconds": onset,
                "time": format_duration_mm_ss(onset) if onset is not None else None,
                "measured_start_seconds": onset,
            })
        version_tag = artifact.version_tag
        custom_audio_url = (
            audio_meta.get("audio_url")
            if isinstance(audio_meta, dict) and isinstance(audio_meta.get("audio_url"), str)
            else ""
        )
        if custom_audio_url and re.fullmatch(
            rf"/audio/{re.escape(episode_id)}\.mp3(?:\?v=v[0-9]+)?", custom_audio_url
        ):
            resolved_audio_url = custom_audio_url
        elif version_tag and version_tag != "v1":
            resolved_audio_url = f"/audio/{episode_id}.mp3?v={version_tag}"
        else:
            resolved_audio_url = f"/audio/{episode_id}.mp3"
        return {
            "audio_url": resolved_audio_url,
            "audio_availability": {
                "podcast": {"status": "available", "reason": None, "artifact_id": artifact.artifact_id}
            },
            "duration": artifact.duration_display,
            "total_seconds": round(float(artifact.measured_duration_seconds), 3),
            "cue_alignment_status": cue_status,
            "seeks_enabled": seeks_enabled,
            "chapters": chapters,
            "presenter": artifact.recipe.presenter_name,
            "version_tag": version_tag,
        }

    # No verified audio artifact; preserve script/chapter citations without invented seeks.
    raw_cue = metadata.get("cue_contract")
    if isinstance(raw_cue, dict):
        raw_status = raw_cue.get("status", "unmeasured_pending_audio")
        cue_status = raw_status if raw_status in CUE_ALIGNMENT_STATUSES else "unmeasured_pending_audio"
        raw_ch = raw_cue.get("chapters")
        if raw_ch is None:
            raw_ch = metadata.get("chapters")
        chapters = _validate_metadata_chapters(
            raw_ch, units_by_key, passages_by_key, seeks_enabled=False
        )
    elif "chapters" in metadata:
        cue_status = "unmeasured_pending_audio"
        chapters = _validate_metadata_chapters(
            metadata.get("chapters"), units_by_key, passages_by_key, seeks_enabled=False
        )
    else:
        cue_status = "unavailable"
        chapters = []

    return {
        "audio_url": "",
        "audio_availability": {"podcast": {"status": "unavailable", "reason": audio_reason}},
        "duration": "",
        "total_seconds": 0,
        "cue_alignment_status": cue_status,
        "seeks_enabled": False,
        "chapters": chapters,
        "presenter": presenter,
        "version_tag": None,
    }


def _read_lifecycle_and_audit(
    store: StateStore, episode_id: str, metadata: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    retired = False
    tombstones: list[dict[str, Any]] = []
    if store.schema_version() >= 4:
        retired = (
            store._db.execute(
                "SELECT 1 FROM lifecycle_episode_status WHERE episode_id = ? AND status = 'retired'",
                (episode_id,),
            ).fetchone()
            is not None
        )
        rows = store._db.execute(
            "SELECT t.operation_id, t.artifact_id, t.intended_effect, e.status, e.effect_status "
            "FROM lifecycle_tombstones t "
            "JOIN effect_intents e ON e.operation_id = t.operation_id "
            "WHERE t.episode_id = ? ORDER BY t.rowid DESC",
            (episode_id,),
        ).fetchall()
        for op_id, artifact_id, intended_effect, intent_status, effect_status in rows:
            tombstones.append({
                "operation_id": op_id,
                "artifact_id": artifact_id,
                "intended_effect": intended_effect,
                "intent_status": intent_status,
                "effect_status": effect_status,
            })

    pending_tombstones = [t for t in tombstones if t["intent_status"] == "pending"]
    cleanup_incomplete = bool(pending_tombstones)

    run_id = metadata.get("run_id")
    pub_events = store.operation_events(f"publication-{run_id}") if isinstance(run_id, str) and run_id else []
    committed_pub = next(
        (
            ev
            for ev in pub_events
            if ev.get("kind") == "publication"
            and ev.get("phase") == "result"
            and ev.get("fields", {}).get("outcome") == "committed"
            and ev.get("fields", {}).get("episode_id") == episode_id
        ),
        None,
    )
    lifecycle_audit = (
        "incomplete_pending_reconciliation"
        if pending_tombstones
        else ("recorded" if tombstones else "none")
    )

    lifecycle_state = {
        "status": "retired" if retired else "active",
        "retired": retired,
        "cleanup_incomplete": cleanup_incomplete,
        "reconciliation_required": cleanup_incomplete,
        "pending_tombstones": pending_tombstones,
        "tombstones": tombstones,
    }
    audit_state = {
        "publication_audit": "recorded" if committed_pub is not None else "not_recorded",
        "publication_event_id": committed_pub["event_id"] if committed_pub is not None else None,
        "publication_observed_at": committed_pub["observed_at"] if committed_pub is not None else None,
        "lifecycle_audit": lifecycle_audit,
    }
    return lifecycle_state, audit_state


def _build_content_availability(
    metadata: dict[str, Any],
    units: list[SourceUnit],
    briefings_by_domain: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    raw = metadata.get("content_availability")
    domains_out: dict[str, dict[str, Any]] = {}
    for domain in DOMAIN_ORDER:
        jobs = briefings_by_domain.get(domain, [])
        raw_dom = (
            raw.get("domains", {}).get(domain)
            if isinstance(raw, dict) and isinstance(raw.get("domains"), dict)
            else None
        )
        if jobs:
            domains_out[domain] = {
                "status": "available",
                "reason": (raw_dom.get("reason") if isinstance(raw_dom, dict) else None)
                or "Selected saved articles available",
                "article_count": len(jobs),
            }
        elif isinstance(raw_dom, dict) and isinstance(raw_dom.get("status"), str):
            domains_out[domain] = {
                "status": raw_dom["status"],
                "reason": str(raw_dom.get("reason") or "No selected articles in this domain"),
                "article_count": 0,
            }
        else:
            domains_out[domain] = {
                "status": "no_selected_articles",
                "reason": (
                    "No articles selected for this domain"
                    if units
                    else "No saved full articles recorded"
                ),
                "article_count": 0,
            }
    return {"schema_version": 1, "domains": domains_out}


def _project_voiceover_metadata(
    metadata: dict[str, Any],
    audio_info: dict[str, Any],
) -> dict[str, Any]:
    raw_vo = metadata.get("voiceover")
    vtag = audio_info.get("version_tag")
    if not isinstance(vtag, str) or not vtag.startswith("v"):
        if isinstance(raw_vo, dict) and isinstance(raw_vo.get("audio_version_tag"), str):
            vtag = raw_vo["audio_version_tag"]
        else:
            vtag = "v1" if audio_info.get("audio_url") else None
    ver_num = 1
    if isinstance(vtag, str) and vtag.startswith("v") and vtag[1:].isdecimal():
        ver_num = max(1, int(vtag[1:]))
    elif isinstance(raw_vo, dict) and type(raw_vo.get("version")) is int and raw_vo["version"] >= 1:
        ver_num = raw_vo["version"]

    if isinstance(raw_vo, dict):
        speakers = raw_vo.get("speakers") if isinstance(raw_vo.get("speakers"), list) else []
        voices = raw_vo.get("gemini_voices") if isinstance(raw_vo.get("gemini_voices"), list) else []
        engines = [str(e) for e in (raw_vo.get("engines_used") or []) if isinstance(e, str)]
        male_host = _scrub_text(
            str(raw_vo.get("male_host") or (speakers[0] if len(speakers) >= 1 else "Marcus"))
        ) or "Marcus"
        female_host = _scrub_text(
            str(raw_vo.get("female_host") or (speakers[1] if len(speakers) >= 2 else "Elena"))
        ) or "Elena"
        male_voice = _scrub_text(
            str(raw_vo.get("male_voice") or (voices[0] if len(voices) >= 1 else "Puck"))
        ) or "Puck"
        female_voice = _scrub_text(
            str(raw_vo.get("female_voice") or (voices[1] if len(voices) >= 2 else "Kore"))
        ) or "Kore"
        is_studio_tts = "gemini-3.8-flash-tts" in engines or raw_vo.get("mode") == "studio_two_host"
        mode = (
            "studio_two_host"
            if is_studio_tts
            else ("edge_two_host" if engines or raw_vo.get("mode") else "single_presenter")
        )
        default_label = (
            f"Studio Two-Host ({male_host}/{male_voice} & {female_host}/{female_voice})"
            if mode == "studio_two_host"
            else f"Two-Host Edge Fallback ({male_host} & {female_host})"
        )
        label = _scrub_text(str(raw_vo.get("label") or default_label)) or default_label
        out: dict[str, Any] = {
            "mode": mode,
            "label": label,
            "male_host": male_host,
            "female_host": female_host,
            "male_voice": male_voice,
            "female_voice": female_voice,
            "version": ver_num,
            "audio_version_tag": vtag or f"v{ver_num}",
        }
        if engines:
            out["engines_used"] = engines
        if isinstance(raw_vo.get("script_modes"), list):
            out["script_modes"] = [str(m) for m in raw_vo["script_modes"] if isinstance(m, str)]
        if isinstance(raw_vo.get("verification_status"), str):
            out["verification_status"] = _scrub_text(raw_vo["verification_status"])
        return out

    presenter_label = _scrub_text(str(audio_info.get("presenter") or "Avery Lin")) or "Avery Lin"
    return {
        "mode": "single_presenter",
        "label": f"Single Presenter ({presenter_label})",
        "male_host": "Marcus",
        "female_host": "Elena",
        "male_voice": "Puck",
        "female_voice": "Kore",
        "version": ver_num,
        "audio_version_tag": vtag or "v1",
    }


def _project_summary_from_parts(
    episode_id: str,
    ep_num: int,
    metadata: dict[str, Any],
    units: list[SourceUnit],
    audio_info: dict[str, Any],
    lifecycle_state: dict[str, Any],
    audit_state: dict[str, Any],
) -> dict[str, Any]:
    window = deepcopy(metadata["window"]) if isinstance(metadata.get("window"), dict) else None
    date_str = (
        window.get("local_date", "")
        if window and isinstance(window.get("local_date"), str)
        else (metadata.get("date") if isinstance(metadata.get("date"), str) else "")
    )
    title = metadata.get("title") if isinstance(metadata.get("title"), str) and metadata["title"].strip() else f"Episode {ep_num}"
    summary = metadata.get("summary") if isinstance(metadata.get("summary"), str) else ""
    return {
        "id": episode_id,
        "episode_number": ep_num,
        "schema": metadata.get("schema") or EPISODE_SCHEMA,
        "is_managed": True,
        "is_seed_demo": False,
        "title": title,
        "summary": summary,
        "date": date_str,
        "duration": audio_info["duration"],
        "total_seconds": audio_info["total_seconds"],
        "audio_url": audio_info["audio_url"],
        "audio_availability": audio_info["audio_availability"],
        "cue_alignment_status": audio_info["cue_alignment_status"],
        "seeks_enabled": audio_info["seeks_enabled"],
        "presenter": audio_info["presenter"],
        "hosts": None,
        "voiceover": _project_voiceover_metadata(metadata, audio_info),
        "timezone_id": metadata.get("timezone_id") if isinstance(metadata.get("timezone_id"), str) else None,
        "window": window,
        "run_id": metadata.get("run_id") if isinstance(metadata.get("run_id"), str) else None,
        "settings_revision": metadata.get("settings_revision") if type(metadata.get("settings_revision")) is int else None,
        "article_version_ids": [u.version_id for u in units],
        "article_count": len(units),
        "evidence_status": "available" if units else "no_source_units",
        "lifecycle_state": lifecycle_state,
        "audit_state": audit_state,
    }


def _load_episode_record_shallow(store: StateStore, episode_id: str) -> dict[str, Any] | None:
    """Read episode metadata and artifact IDs without failing on corrupt optional audio blobs."""
    row = store._db.execute(
        "SELECT metadata_json FROM episodes WHERE episode_id = ?", (episode_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        metadata = json.loads(row[0])
    except (TypeError, ValueError) as exc:
        raise StoreIntegrityError("invalid retained episode metadata") from exc
    if not isinstance(metadata, dict):
        raise StoreIntegrityError("invalid retained episode metadata")
    ids = [
        record[0]
        for record in store._db.execute(
            "SELECT artifact_id FROM episode_artifacts WHERE episode_id = ? ORDER BY position",
            (episode_id,),
        )
    ]
    retired = (
        store.schema_version() >= 4
        and store._db.execute(
            "SELECT 1 FROM lifecycle_episode_status WHERE episode_id = ? AND status = 'retired'",
            (episode_id,),
        ).fetchone()
        is not None
    )
    if not ids and not retired:
        raise StoreIntegrityError("published episode has no evidence")
    return {"metadata": metadata, "artifacts": ids}


def list_managed_episode_summaries(
    state_root: str | Path,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """Return ({active_episode_id: lightweight_summary}, all_managed_episode_ids)."""
    with _open_store(state_root) as store:
        all_rows = [
            row[0]
            for row in store._db.execute("SELECT episode_id FROM episodes").fetchall()
        ]
        all_ids = set(all_rows)
        retired_ids = (
            {
                row[0]
                for row in store._db.execute(
                    "SELECT episode_id FROM lifecycle_episode_status WHERE status = 'retired'"
                ).fetchall()
            }
            if store.schema_version() >= 4
            else set()
        )
        summaries: dict[str, dict[str, Any]] = {}
        for episode_id in all_rows:
            if episode_id in retired_ids:
                continue
            match = _EPISODE_ID_RE.fullmatch(episode_id)
            ep_num = int(match.group(1)) if match else 0
            try:
                record = _load_episode_record_shallow(store, episode_id)
                if record is None:
                    continue
                ep_num = _episode_number(episode_id, record["metadata"])
                units, units_by_key, passages_by_key = _load_validated_units(
                    store, episode_id, record, acquire_leases=False
                )
                _extract_briefings_and_practice(
                    store, episode_id, record, units_by_key, passages_by_key
                )
                audio_info = _project_audio_and_chapters(
                    store, episode_id, record, units_by_key, passages_by_key, retired=False
                )
                lifecycle_state, audit_state = _read_lifecycle_and_audit(
                    store, episode_id, record["metadata"]
                )
                summaries[episode_id] = _project_summary_from_parts(
                    episode_id, ep_num, record["metadata"], units, audio_info, lifecycle_state, audit_state
                )
            except (EpisodeProjectionError, StoreIntegrityError, ValueError, TypeError) as exc:
                if isinstance(exc, EpisodeProjectionError) and exc.status_code == 503:
                    raise
                summaries[episode_id] = {
                    "id": episode_id,
                    "episode_number": ep_num,
                    "schema": EPISODE_SCHEMA,
                    "is_managed": True,
                    "is_seed_demo": False,
                    "title": f"Episode {ep_num}" if ep_num else episode_id,
                    "summary": "",
                    "date": "",
                    "duration": "",
                    "total_seconds": 0,
                    "audio_url": "",
                    "audio_availability": {
                        "podcast": {
                            "status": "unavailable",
                            "reason": "Managed episode evidence or state unavailable",
                        }
                    },
                    "cue_alignment_status": "unavailable",
                    "seeks_enabled": False,
                    "presenter": None,
                    "hosts": None,
                    "timezone_id": None,
                    "window": None,
                    "article_version_ids": [],
                    "article_count": 0,
                    "evidence_status": "unavailable",
                    "error": "Managed episode evidence unavailable",
                }
        return summaries, all_ids


def project_managed_episode(state_root: str | Path, episode_id: str) -> dict[str, Any] | None:
    """Return full projected payload for one managed episode, or None if absent."""
    if not _EPISODE_ID_RE.fullmatch(episode_id):
        raise EpisodeProjectionError(404, "unknown_episode", "Episode not found")
    with _open_store(state_root) as store:
        try:
            record = _load_episode_record_shallow(store, episode_id)
        except sqlite3.Error as exc:
            raise EpisodeProjectionError(503, "store_busy", "Managed episode store busy") from exc
        except (StoreIntegrityError, ValueError) as exc:
            raise EpisodeProjectionError(
                409, "episode_corrupt", "Managed episode evidence or artifact is corrupt or missing"
            ) from exc
        if record is None:
            return None

        ep_num = _episode_number(episode_id, record["metadata"])
        units, units_by_key, passages_by_key = _load_validated_units(
            store, episode_id, record, acquire_leases=True
        )
        lifecycle_state, audit_state = _read_lifecycle_and_audit(
            store, episode_id, record["metadata"]
        )
        jobs, by_domain, practice_cards = _extract_briefings_and_practice(
            store, episode_id, record, units_by_key, passages_by_key
        )
        audio_info = _project_audio_and_chapters(
            store,
            episode_id,
            record,
            units_by_key,
            passages_by_key,
            retired=lifecycle_state["retired"],
        )
        base = _project_summary_from_parts(
            episode_id, ep_num, record["metadata"], units, audio_info, lifecycle_state, audit_state
        )
        projected_units = [_project_source_unit(u) for u in units]
        passages_index = {
            p["passage_id"]: p
            for unit_dict in projected_units
            for p in unit_dict["passages"]
        }
        return {
            **base,
            "source_units": projected_units,
            "passages_by_id": passages_index,
            "content_availability": _build_content_availability(record["metadata"], units, by_domain),
            "briefing_jobs": jobs,
            "briefings_by_domain": by_domain,
            "practice_cards": practice_cards,
            "chapters": audio_info["chapters"],
            "export_zip_url": f"/api/episodes/{episode_id}/export-zip" if units else None,
        }


def read_episode_chat_history(
    state_root: str | Path,
    episode_id: str,
    *,
    environ: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Read non-secret chat attempts, completed turns, and ordered events for one episode."""
    if not _EPISODE_ID_RE.fullmatch(episode_id):
        raise EpisodeProjectionError(404, "unknown_episode", "Episode not found")
    with _open_store(state_root) as store:
        try:
            record = _load_episode_record_shallow(store, episode_id)
        except sqlite3.Error as exc:
            raise EpisodeProjectionError(503, "store_busy", "Managed episode store busy") from exc
        except (StoreIntegrityError, ValueError) as exc:
            raise EpisodeProjectionError(
                409, "episode_corrupt", "Managed episode evidence or artifact is corrupt"
            ) from exc

        managed_present = record is not None
        units_by_key: dict[tuple[str, str], SourceUnit] = {}
        passages_by_key: dict[tuple[str, str, str], Passage] = {}
        if record is not None:
            _, units_by_key, passages_by_key = _load_validated_units(
                store,
                episode_id,
                record,
                acquire_leases=False,
                environ=environ,
            )

        try:
            view = read_chat_conversation(store, episode_id)
            raw_attempts = store.read_chat_attempts(episode_id=episode_id)
        except Exception as exc:
            raise EpisodeProjectionError(
                409, "chat_state_unavailable", "Chat state is unavailable or corrupt"
            ) from exc

        events_by_attempt: dict[str, list[dict[str, Any]]] = {}
        for attempt_id, ev_tuple in view.events:
            events_by_attempt[attempt_id] = [
                {
                    "attempt_id": ev.attempt_id,
                    "sequence": ev.sequence,
                    "kind": ev.kind,
                    "stage": ev.stage,
                    "status": ev.status,
                    "reason": _scrub_text(ev.reason),
                    "observed_at_utc": ev.observed_at_utc,
                    "text": _scrub_text(ev.text) if ev.text is not None else None,
                }
                for ev in ev_tuple
            ]

        attempt_row_by_id = {row["attempt_id"]: row for row in raw_attempts}
        completed_turns_out: list[dict[str, Any]] = []
        history_complete = bool(view.history_complete)

        for turn in view.completed_turns:
            row = attempt_row_by_id.get(turn.turn_id, {})
            answer_obj = {}
            try:
                answer_obj = json.loads(row.get("answer_json") or "{}")
            except (TypeError, ValueError):
                history_complete = False
                continue
            if not isinstance(answer_obj, dict):
                history_complete = False
                continue

            if units_by_key:
                bound_pairs = answer_obj.get("bound_unit_versions") or []
                if any(
                    not isinstance(p, list) or len(p) != 2 or (p[0], p[1]) not in units_by_key
                    for p in bound_pairs
                ):
                    history_complete = False
                    continue

            claims = answer_obj.get("claims") or []
            citations = [
                ref
                for claim in claims
                if isinstance(claim, dict)
                for ref in (claim.get("citations") or [])
                if isinstance(ref, dict)
            ]
            if passages_by_key:
                try:
                    for ref in citations:
                        _reconstruct_citation_ref(ref, passages_by_key)
                except EpisodeProjectionError:
                    history_complete = False
                    continue

            usage = None
            if row.get("usage_json"):
                try:
                    usage = json.loads(row["usage_json"])
                except (TypeError, ValueError):
                    usage = None

            exp_raw = answer_obj.get("explanation")
            if not isinstance(exp_raw, dict) and isinstance(answer_obj.get("support_map"), dict):
                exp_raw = answer_obj["support_map"].get("explanation")
            explanation_out = None
            if isinstance(exp_raw, dict):
                explanation_out = {
                    "evidence_support": [
                        _scrub_text(item) for item in (exp_raw.get("evidence_support") or []) if isinstance(item, str)
                    ],
                    "interpretation": _scrub_text(exp_raw.get("interpretation", "")),
                    "uncertainty": _scrub_text(exp_raw.get("uncertainty", "")),
                    "derived_from_thought_summary": bool(exp_raw.get("derived_from_thought_summary", False)),
                }

            completed_turns_out.append({
                "turn_id": turn.turn_id,
                "attempt_id": turn.turn_id,
                "request_id": row.get("request_id"),
                "attempt_number": row.get("attempt_number"),
                "episode_id": episode_id,
                "question": _scrub_text(turn.question),
                "answer": _scrub_text(turn.answer),
                "completed": True,
                "turn_index": turn.turn_index,
                "cited_article_ids": list(turn.cited_article_ids),
                "cited_version_ids": list(turn.cited_version_ids),
                "cited_passages": list(answer_obj.get("cited_passages") or []),
                "claims": claims,
                "citations": citations,
                "answer_explanation": explanation_out,
                "actual_provider": row.get("actual_provider"),
                "actual_model": row.get("actual_model"),
                "finish_reason": row.get("finish_reason"),
                "usage": usage,
                "actual_cost_usd": row.get("actual_cost_usd"),
                "created_at_utc": row.get("created_at_utc"),
                "terminal_at_utc": row.get("terminal_at_utc"),
            })

        from src.acquisition.homelab_fetch import is_homelab_general_fetch_enabled
        from src.chat.runtime import read_homelab_chat_turns_with_status

        env = environ if environ is not None else os.environ
        if is_homelab_general_fetch_enabled(env):
            storage_root = Path(state_root).parent
            homelab_turns, homelab_history_ok = read_homelab_chat_turns_with_status(
                storage_root, episode_id
            )
            if not homelab_history_ok:
                history_complete = False
            seen_turn_ids = {
                t["turn_id"]
                for t in completed_turns_out
                if isinstance(t.get("turn_id"), str)
            }
            for ht in homelab_turns:
                tid = str(ht.get("turn_id") or "").strip()
                if not tid or tid in seen_turn_ids:
                    continue
                seen_turn_ids.add(tid)

                clean_cits: list[dict[str, Any]] = []
                for raw_cit in ht.get("citations") or []:
                    if not isinstance(raw_cit, dict):
                        continue
                    raw_cidx = raw_cit.get("citation_index")
                    cidx = raw_cidx if type(raw_cidx) is int and raw_cidx >= 1 else len(clean_cits) + 1
                    clean_cits.append({
                        "citation_index": cidx,
                        "article_id": _scrub_text(raw_cit.get("article_id", "")),
                        "version_id": _scrub_text(raw_cit.get("version_id", "")),
                        "passage_id": _scrub_text(raw_cit.get("passage_id", "")),
                        "title": _scrub_text(raw_cit.get("title", "")),
                        "publisher": _scrub_text(raw_cit.get("publisher", "")),
                        "source_url": safe_url(_scrub_text(raw_cit.get("source_url", ""))),
                        "quoted_span": _scrub_text(raw_cit.get("quoted_span", "")),
                    })

                hl_exp = None
                raw_exp = ht.get("answer_explanation")
                if isinstance(raw_exp, dict):
                    hl_exp = {
                        "evidence_support": [
                            _scrub_text(item)
                            for item in (raw_exp.get("evidence_support") or [])
                            if isinstance(item, str) and _scrub_text(item).strip()
                        ],
                        "uncertainty": _scrub_text(raw_exp.get("uncertainty", "")),
                    }
                    if isinstance(raw_exp.get("interpretation"), str):
                        hl_exp["interpretation"] = _scrub_text(raw_exp["interpretation"])

                hl_follow_ups = [
                    _scrub_text(fq).strip()[:180]
                    for fq in (ht.get("follow_up_questions") or [])
                    if isinstance(fq, str) and _scrub_text(fq).strip()
                ][:3]

                raw_usage = ht.get("usage")
                hl_usage = (
                    {
                        k: v
                        for k, v in raw_usage.items()
                        if k in ("input_tokens", "output_tokens", "total_tokens")
                        and type(v) is int
                        and v >= 0
                    }
                    if isinstance(raw_usage, dict)
                    else None
                )

                hl_turn: dict[str, Any] = {
                    "turn_id": _scrub_text(tid),
                    "attempt_id": _scrub_text(str(ht.get("attempt_id") or tid)),
                    "request_id": _scrub_text(ht["request_id"]) if isinstance(ht.get("request_id"), str) else None,
                    "attempt_number": 1,
                    "episode_id": episode_id,
                    "question": _scrub_text(ht.get("question", "")),
                    "answer": _scrub_text(ht.get("answer", "")),
                    "completed": True,
                    "turn_index": len(completed_turns_out) + 1,
                    "verification_status": "homelab_unverified",
                    "grounding_mode": _scrub_text(ht.get("grounding_mode", "")) or "saved_evidence",
                    "cited_article_ids": list(dict.fromkeys(c["article_id"] for c in clean_cits if c["article_id"])),
                    "cited_version_ids": list(dict.fromkeys(c["version_id"] for c in clean_cits if c["version_id"])),
                    "cited_passages": list(dict.fromkeys(c["passage_id"] for c in clean_cits if c["passage_id"])),
                    "claims": [],
                    "citations": clean_cits,
                    "answer_explanation": hl_exp,
                    "follow_up_questions": hl_follow_ups,
                    "actual_provider": _scrub_text(ht["actual_provider"]) if isinstance(ht.get("actual_provider"), str) else None,
                    "actual_model": _scrub_text(ht["actual_model"]) if isinstance(ht.get("actual_model"), str) else None,
                    "finish_reason": None,
                    "usage": hl_usage or None,
                    "actual_cost_usd": None,
                    "created_at_utc": _scrub_text(ht["created_at_utc"]) if isinstance(ht.get("created_at_utc"), str) else None,
                    "terminal_at_utc": _scrub_text(ht["terminal_at_utc"]) if isinstance(ht.get("terminal_at_utc"), str) else None,
                }
                pub_link = safe_url(_scrub_text(ht.get("publisher_link", "")))
                if pub_link:
                    hl_turn["publisher_link"] = pub_link
                if isinstance(ht.get("disclosure"), str) and ht["disclosure"].strip():
                    hl_turn["disclosure"] = _scrub_text(ht["disclosure"].strip())
                completed_turns_out.append(hl_turn)

        def _nonsecret_attempt(row_or_rec: Any) -> dict[str, Any]:
            if isinstance(row_or_rec, dict):
                row = row_or_rec
            else:
                row = asdict(row_or_rec)
            usage = None
            if row.get("usage_json"):
                try:
                    usage = json.loads(row["usage_json"])
                except (TypeError, ValueError):
                    usage = None
            aid = row["attempt_id"]
            return {
                "attempt_id": aid,
                "request_id": row["request_id"],
                "attempt_number": row["attempt_number"],
                "episode_id": row["episode_id"],
                "client_idempotency_key": row["client_idempotency_key"],
                "question": _scrub_text(row["question"]),
                "state": row["state"],
                "generation": row["generation"],
                "terminal_reason": _scrub_text(row["terminal_reason"]) if row.get("terminal_reason") is not None else None,
                "created_at_utc": row["created_at_utc"],
                "terminal_at_utc": row.get("terminal_at_utc"),
                "actual_provider": row.get("actual_provider"),
                "actual_model": row.get("actual_model"),
                "finish_reason": row.get("finish_reason"),
                "usage": usage,
                "actual_cost_usd": row.get("actual_cost_usd"),
                "settings_revision": row["settings_revision"],
                "registry_revision": row["registry_revision"],
                "credential_revision": row["credential_revision"],
                "events": events_by_attempt.get(aid, []),
            }

        return {
            "episode_id": episode_id,
            "history_complete": history_complete,
            "completed_turns": completed_turns_out,
            "open_attempts": [_nonsecret_attempt(att) for att in view.open_attempts],
            "attempts": [_nonsecret_attempt(row) for row in raw_attempts],
            "events_by_attempt": events_by_attempt,
        }, managed_present


project_episode_chat = read_episode_chat_history
