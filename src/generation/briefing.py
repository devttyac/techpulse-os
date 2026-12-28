"""Grounded article/domain briefing generator and practice-card projection.

Generates isolated, claim-validated article briefings and read-only practice cards:
- Generates one isolated versioned job per selected article within an explicit
  job budget, with no automatic retry.
- Validates every factual/consequential claim through
  validate_grounded_claims() against the exact saved SourceUnit version and
  requires a passing T57EvaluationReceipt before emitting completed briefings.
- Preserves typed source scope (repository-file != whole-repo; transcript !=
  unseen visuals), adjacent caveats, publisher vs TechPulse interpretation
  labels, and inert prompt-injection handling.
- Stores briefing_unavailable with article title, publisher link, exact
  article/version identity, and manual_retry_allowed=True on failure without
  affecting sibling jobs or saved articles.
- Binds manual retry strictly to the original (episode_id, article_id,
  version_id, primary_domain) with an incremented attempt_number.
- Projects PracticeCards read-only from validated InterviewAngles without
  additional generation, mastery scoring, or quotas.
- Rejects legacy generic-card / RSS-takeaway fallbacks and forbids domain
  narration/audio or Listen controls.
"""

from dataclasses import asdict
import hashlib
import json
import re
from typing import Callable

from src.curation.domains import EIGHT_DOMAINS
from src.evidence_contracts import SourceUnit, validate_source_unit
from src.generation.briefing_contracts import (
    ALLOWED_PRIMARY_DOMAINS,
    ATTRIBUTION_LABELS,
    BRIEFING_SCHEMA_VERSION,
    MAX_TAKEAWAYS,
    MIN_TAKEAWAYS,
    ArticleBriefing,
    BriefingDraft,
    BriefingEvidenceRecipe,
    BriefingGenerationRequest,
    BriefingJobResult,
    BriefingSelectionInput,
    BriefingTakeaway,
    BriefingTakeawayDraft,
    DomainBriefingBatch,
    InterviewAngle,
    InterviewAngleDraft,
    PracticalImplication,
    PracticalImplicationDraft,
    PracticeCard,
)
from src.generation.support_contracts import (
    SUPPORT_SCHEMA_VERSION,
    T57_CATEGORIES,
    CitationRef,
    ClaimUnit,
    T57CaseOutcome,
    T57EvaluationReceipt,
    ValidatedSupportMap,
)
from src.generation.support_validator import ClaimVerifier, validate_grounded_claims


BriefingDraftGenerator = Callable[[BriefingGenerationRequest], BriefingDraft]

_UNSAFE_SYNTAX_RE = re.compile(r"(?:<\s*script\b|javascript\s*:|\x00)", re.IGNORECASE)
_WHOLE_REPO_OVERCLAIM_RE = re.compile(
    r"\b(?:whole\s+repositor(?:y|ies)|entire\s+repositor(?:y|ies)|full\s+repositor(?:y|ies)|"
    r"entire\s+codebase|whole\s+codebase|all\s+files\s+in\s+the\s+repo(?:sitory)?|"
    r"inspected\s+the\s+(?:whole|entire|full)\s+repo(?:sitory)?)\b",
    re.IGNORECASE,
)
_TRANSCRIPT_VISUAL_OVERCLAIM_RE = re.compile(
    r"\b(?:shown\s+on\s+screen|visible\s+in\s+the\s+video|as\s+seen\s+on\s+screen|"
    r"slide\s+shows|screenshot\s+shows|diagram\s+on\s+screen|visual\s+demo\s+shows|"
    r"whiteboard\s+shows|on-screen\s+chart)\b",
    re.IGNORECASE,
)
_GENERIC_SUMMARY_QUESTION_RE = re.compile(
    r"^\s*what\s+does\s+the\s+received\s+summary\s+report\s+about\b",
    re.IGNORECASE,
)
_FORBIDDEN_AUDIO_KEYS = frozenset({
    "domain_audio",
    "listen_url",
    "listen_control",
    "narration_script",
    "audio_url",
    "domain_narration",
})
_LEGACY_FALLBACK_CONTENT_BASES = frozenset({"rss_summaries", "rss_excerpts", "generic_card"})
_ORDERED_DOMAIN_IDS = tuple(d.domain_id for d in EIGHT_DOMAINS)


def _canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _nonempty_safe_str(value: object) -> bool:
    return (
        type(value) is str
        and bool(value.strip())
        and not _UNSAFE_SYNTAX_RE.search(value)
    )


def _job_id(episode_id: str, article_id: str, version_id: str) -> str:
    return f"briefing:{episode_id}:{article_id}@{version_id}"


def _canonical_t57_digest(receipt: T57EvaluationReceipt) -> str:
    return _canonical_digest({
        "schema_version": receipt.schema_version,
        "evaluation_id": receipt.evaluation_id.strip(),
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
        "outcomes": [asdict(o) for o in receipt.outcomes],
        "blocking_reasons": list(receipt.blocking_reasons),
    })


def _validate_t57_gate(
    t57_receipt: object,
    *,
    require_human_frozen_t57: bool = False,
) -> tuple[bool, str]:
    if type(require_human_frozen_t57) is not bool:
        return False, "invalid_require_human_frozen_t57"
    if not isinstance(t57_receipt, T57EvaluationReceipt):
        return False, "t57_validator_gate_missing"
    if type(t57_receipt.schema_version) is not int or t57_receipt.schema_version != SUPPORT_SCHEMA_VERSION:
        return False, "t57_validator_gate_invalid_schema"
    if not _nonempty_safe_str(t57_receipt.evaluation_id):
        return False, "t57_validator_gate_missing_evaluation_id"
    if not _nonempty_safe_str(t57_receipt.receipt_digest):
        return False, "t57_validator_gate_missing_digest"
    if (
        type(t57_receipt.is_human_frozen_gold) is not bool
        or type(t57_receipt.all_required_categories_covered) is not bool
        or type(t57_receipt.all_cases_matched) is not bool
        or type(t57_receipt.adoption_eligible) is not bool
    ):
        return False, "t57_validator_gate_invalid_flags"
    if (
        type(t57_receipt.total_cases) is not int
        or type(t57_receipt.matched_cases) is not int
        or type(t57_receipt.false_accepts) is not int
        or type(t57_receipt.false_rejections) is not int
        or type(t57_receipt.abstentions) is not int
        or type(t57_receipt.verdict_mismatches) is not int
    ):
        return False, "t57_validator_gate_invalid_counts"
    if type(t57_receipt.outcomes) is not tuple or type(t57_receipt.blocking_reasons) is not tuple:
        return False, "t57_validator_gate_invalid_containers"
    if t57_receipt.total_cases <= 0 or t57_receipt.matched_cases != t57_receipt.total_cases:
        return False, "t57_validator_gate_incomplete"
    if len(t57_receipt.outcomes) != t57_receipt.total_cases:
        return False, "t57_validator_gate_outcomes_length_mismatch"
    seen_categories: set[str] = set()
    for outcome in t57_receipt.outcomes:
        if not isinstance(outcome, T57CaseOutcome):
            return False, "t57_validator_gate_invalid_outcome"
        if type(outcome.category) is not str or outcome.category not in T57_CATEGORIES:
            return False, "t57_validator_gate_invalid_outcome_category"
        if outcome.matched is not True:
            return False, "t57_validator_gate_unmatched_outcome"
        seen_categories.add(outcome.category)
    if not (T57_CATEGORIES <= seen_categories):
        return False, "t57_validator_gate_missing_categories"
    if t57_receipt.all_required_categories_covered is not True:
        return False, "t57_validator_gate_missing_categories"
    if t57_receipt.all_cases_matched is not True:
        return False, "t57_validator_gate_unpassed"
    if (
        t57_receipt.false_accepts != 0
        or t57_receipt.false_rejections != 0
        or t57_receipt.abstentions != 0
        or t57_receipt.verdict_mismatches != 0
    ):
        return False, "t57_validator_gate_errors_present"
    expected_blocking = () if t57_receipt.is_human_frozen_gold else ("synthetic_fixture_t57_cannot_certify_adoption",)
    if t57_receipt.blocking_reasons != expected_blocking:
        return False, "t57_validator_gate_blocking_reasons_mismatch"
    if t57_receipt.adoption_eligible is not t57_receipt.is_human_frozen_gold:
        return False, "t57_validator_gate_adoption_flag_mismatch"
    if t57_receipt.receipt_digest != _canonical_t57_digest(t57_receipt):
        return False, "t57_validator_gate_digest_mismatch"
    if require_human_frozen_t57 and (
        t57_receipt.is_human_frozen_gold is not True
        or t57_receipt.adoption_eligible is not True
    ):
        return False, "t57_validator_gate_requires_human_frozen_gold"
    return True, ""


def _compute_angle_digest(angle: InterviewAngle) -> str:
    return _canonical_digest({
        "question": angle.question,
        "talking_points": list(angle.talking_points),
        "claim_ids": list(angle.claim_ids),
        "citations": [asdict(ref) for ref in angle.citations],
        "publisher_url": angle.publisher_url,
        "article_id": angle.article_id,
        "version_id": angle.version_id,
        "is_hypothetical": angle.is_hypothetical,
        "hypothetical_label": angle.hypothetical_label,
    })


def _compute_recipe_digest(recipe: BriefingEvidenceRecipe) -> str:
    return _canonical_digest({
        "schema_version": recipe.schema_version,
        "episode_id": recipe.episode_id,
        "article_id": recipe.article_id,
        "version_id": recipe.version_id,
        "source_kind": recipe.source_kind,
        "unit_scope": recipe.unit_scope,
        "primary_domain": recipe.primary_domain,
        "publisher_name": recipe.publisher_name,
        "publisher_url": recipe.publisher_url,
        "generator_id": recipe.generator_id,
        "validator_id": recipe.validator_id,
        "t57_receipt_digest": recipe.t57_receipt_digest,
        "support_map_digest": recipe.support_map_digest,
        "passage_ids": list(recipe.passage_ids),
    })


def _verify_interview_angle_integrity(
    angle: InterviewAngle,
    briefing: ArticleBriefing,
) -> tuple[bool, str]:
    if not isinstance(angle, InterviewAngle):
        return False, "invalid_interview_angle_type"
    if not _nonempty_safe_str(angle.question):
        return False, "invalid_interview_angle_question"
    if _GENERIC_SUMMARY_QUESTION_RE.search(angle.question):
        return False, "legacy_generic_interview_question_rejected"
    if angle.article_id != briefing.article_id or angle.version_id != briefing.version_id:
        return False, "interview_angle_identity_mismatch"
    if angle.publisher_url != briefing.publisher_url:
        return False, "interview_angle_publisher_url_mismatch"
    if type(angle.talking_points) is not tuple or not angle.talking_points:
        return False, "invalid_interview_angle_talking_points"
    if any(not _nonempty_safe_str(tp) for tp in angle.talking_points):
        return False, "unsafe_interview_angle_talking_point"
    if type(angle.claim_ids) is not tuple or len(angle.claim_ids) != len(angle.talking_points):
        return False, "invalid_interview_angle_claim_ids"
    if type(angle.citations) is not tuple or not angle.citations:
        return False, "invalid_interview_angle_citations"
    if any(
        not isinstance(ref, CitationRef)
        or ref.article_id != briefing.article_id
        or ref.version_id != briefing.version_id
        for ref in angle.citations
    ):
        return False, "invalid_interview_angle_citation_binding"
    if type(angle.is_hypothetical) is not bool or type(angle.hypothetical_label) is not str:
        return False, "invalid_interview_angle_hypothetical_fields"
    if angle.is_hypothetical and not _nonempty_safe_str(angle.hypothetical_label):
        return False, "missing_hypothetical_label_on_interview_angle"
    if not angle.is_hypothetical and angle.hypothetical_label != "":
        return False, "unexpected_hypothetical_label_on_non_hypothetical_angle"
    if not _nonempty_safe_str(angle.angle_digest) or angle.angle_digest != _compute_angle_digest(angle):
        return False, "interview_angle_digest_mismatch"
    return True, ""


def _verify_article_briefing_integrity(briefing: ArticleBriefing) -> tuple[bool, str]:
    if not isinstance(briefing, ArticleBriefing):
        return False, "invalid_briefing_payload_type"
    if (
        not _nonempty_safe_str(briefing.episode_id)
        or not _nonempty_safe_str(briefing.article_id)
        or not _nonempty_safe_str(briefing.version_id)
        or not _nonempty_safe_str(briefing.article_title)
        or not _nonempty_safe_str(briefing.publisher_name)
        or not _nonempty_safe_str(briefing.publisher_url)
        or not _nonempty_safe_str(briefing.source_kind)
        or not _nonempty_safe_str(briefing.unit_scope)
        or not _nonempty_safe_str(briefing.summary)
        or not _nonempty_safe_str(briefing.summary_claim_id)
    ):
        return False, "invalid_briefing_fields"
    if type(briefing.primary_domain) is not str or briefing.primary_domain not in ALLOWED_PRIMARY_DOMAINS:
        return False, "invalid_briefing_primary_domain"
    if (
        type(briefing.takeaways) is not tuple
        or not (MIN_TAKEAWAYS <= len(briefing.takeaways) <= MAX_TAKEAWAYS)
        or any(not isinstance(tk, BriefingTakeaway) for tk in briefing.takeaways)
    ):
        return False, "invalid_briefing_takeaways"
    if not isinstance(briefing.practical_implication, PracticalImplication):
        return False, "invalid_briefing_practical_implication"

    sm = briefing.support_map
    if (
        not isinstance(sm, ValidatedSupportMap)
        or sm.valid is not True
        or sm.withheld is not False
        or sm.explanation is None
        or not _nonempty_safe_str(sm.support_map_digest)
    ):
        return False, "unvalidated_briefing_support_map"
    if sm.bound_unit_versions != ((briefing.article_id, briefing.version_id),):
        return False, "briefing_support_map_unit_mismatch"

    recipe = briefing.recipe
    if not isinstance(recipe, BriefingEvidenceRecipe):
        return False, "missing_briefing_evidence_recipe"
    if type(recipe.schema_version) is not int or recipe.schema_version != BRIEFING_SCHEMA_VERSION:
        return False, "invalid_briefing_recipe_schema"
    if (
        recipe.episode_id != briefing.episode_id
        or recipe.article_id != briefing.article_id
        or recipe.version_id != briefing.version_id
        or recipe.source_kind != briefing.source_kind
        or recipe.unit_scope != briefing.unit_scope
        or recipe.primary_domain != briefing.primary_domain
        or recipe.publisher_name != briefing.publisher_name
        or recipe.publisher_url != briefing.publisher_url
        or recipe.support_map_digest != sm.support_map_digest
    ):
        return False, "briefing_recipe_binding_mismatch"
    if type(recipe.passage_ids) is not tuple or not recipe.passage_ids:
        return False, "invalid_briefing_recipe_passages"
    if not _nonempty_safe_str(recipe.recipe_digest) or recipe.recipe_digest != _compute_recipe_digest(recipe):
        return False, "briefing_recipe_digest_mismatch"

    if briefing.interview_angle is not None:
        ok_ang, err_ang = _verify_interview_angle_integrity(briefing.interview_angle, briefing)
        if not ok_ang:
            return False, err_ang
    return True, ""


def _verify_available_job_integrity(job: BriefingJobResult) -> tuple[bool, str]:
    if not isinstance(job, BriefingJobResult):
        return False, "invalid_briefing_job_result"
    if job.status != "available" or job.briefing is None:
        return False, "briefing_job_unavailable"
    ok_b, err_b = _verify_article_briefing_integrity(job.briefing)
    if not ok_b:
        return False, err_b
    b = job.briefing
    if (
        job.episode_id != b.episode_id
        or job.article_id != b.article_id
        or job.version_id != b.version_id
        or job.primary_domain != b.primary_domain
        or job.article_title != b.article_title
        or job.publisher_url != b.publisher_url
        or job.recipe_digest != b.recipe.recipe_digest
        or job.job_id != _job_id(b.episode_id, b.article_id, b.version_id)
    ):
        return False, "briefing_job_identity_mismatch"
    return True, ""


def reject_legacy_briefing_payload(payload: object) -> tuple[bool, str]:
    """Fail-closed guard rejecting legacy generic-card/RSS-takeaway payloads.

    Returns (accepted, reason). Only an integrity-verified ArticleBriefing (or
    BriefingJobResult carrying a verified ArticleBriefing) is accepted;
    legacy RSS/generic dicts, tampered objects, and domain-audio payloads are
    explicitly rejected.
    """
    if isinstance(payload, ArticleBriefing):
        return _verify_article_briefing_integrity(payload)

    if isinstance(payload, BriefingJobResult):
        return _verify_available_job_integrity(payload)

    if isinstance(payload, dict):
        keys = set(payload.keys())
        if keys & _FORBIDDEN_AUDIO_KEYS:
            return False, "forbidden_domain_audio_or_listen_field"
        if payload.get("content_basis") in _LEGACY_FALLBACK_CONTENT_BASES:
            return False, "legacy_rss_summary_briefing_rejected"
        if payload.get("evidence_basis") in _LEGACY_FALLBACK_CONTENT_BASES:
            return False, "legacy_rss_excerpt_briefing_rejected"
        if payload.get("fallback_content") == "source_derived":
            return False, "legacy_deterministic_fallback_rejected"
        if "flashcards" in payload or "takeaways" in payload:
            return False, "legacy_generic_card_or_takeaway_payload_rejected"
        question = payload.get("question")
        if isinstance(question, str) and _GENERIC_SUMMARY_QUESTION_RE.search(question):
            return False, "legacy_generic_question_template_rejected"
        return False, "unstructured_dict_cannot_satisfy_grounded_briefing"

    return False, "invalid_briefing_payload_type"


def _check_attribution_matches_claim_type(
    label: object,
    claim: ClaimUnit,
    context_label: str,
) -> str | None:
    if type(label) is not str or label not in ATTRIBUTION_LABELS:
        return f"{context_label}:invalid_attribution_label"
    if label == "publisher_claim" and claim.claim_type != "fact":
        return f"{context_label}:publisher_claim_requires_fact_type"
    if label == "techpulse_interpretation" and claim.claim_type != "interpretation":
        return f"{context_label}:techpulse_interpretation_requires_interpretation_type"
    return None


def _check_scope_fidelity(unit: SourceUnit, text: object, context_label: str) -> str | None:
    if not _nonempty_safe_str(text):
        return f"{context_label}:unsafe_or_empty_text"
    if unit.source_kind == "repository" and unit.unit_scope != "whole_repository":
        if _WHOLE_REPO_OVERCLAIM_RE.search(text):
            return f"{context_label}:repository_scope_overclaim"
    if unit.source_kind == "publisher_transcript":
        if _TRANSCRIPT_VISUAL_OVERCLAIM_RE.search(text):
            return f"{context_label}:transcript_unseen_visual_overclaim"
    return None


def _check_single_unit_citations(
    claim: object,
    unit: SourceUnit,
    context_label: str,
) -> str | None:
    if not isinstance(claim, ClaimUnit):
        return f"{context_label}:invalid_claim_unit"
    if not _nonempty_safe_str(claim.claim_id):
        return f"{context_label}:invalid_claim_id"
    if not _nonempty_safe_str(claim.claim_text):
        return f"{context_label}:unsafe_or_empty_claim_text"
    if type(claim.claim_type) is not str:
        return f"{context_label}:invalid_claim_type"
    if type(claim.cross_article_relation) is not bool:
        return f"{context_label}:invalid_cross_article_flag"
    if claim.cross_article_relation:
        return f"{context_label}:single_article_briefing_forbids_cross_article_claim"
    if type(claim.citations) is not tuple or not claim.citations:
        return f"{context_label}:missing_citations"
    for ref in claim.citations:
        if not isinstance(ref, CitationRef):
            return f"{context_label}:invalid_citation_ref"
        if ref.article_id != unit.article_id or ref.version_id != unit.version_id:
            return f"{context_label}:foreign_article_or_version_citation"
    return None


def _check_caveats_beside_claim(
    claim: ClaimUnit,
    caveats: object,
    unit: SourceUnit,
    context_label: str,
) -> str | None:
    if type(claim.caveat_block_ids) is not tuple:
        return f"{context_label}:invalid_caveat_block_ids"
    if type(caveats) is not tuple:
        return f"{context_label}:invalid_caveats_container"
    for item in caveats:
        if not _nonempty_safe_str(item):
            return f"{context_label}:unsafe_or_empty_caveat_text"
        scope_err = _check_scope_fidelity(unit, item, f"{context_label}_caveat")
        if scope_err:
            return scope_err
    if claim.caveat_block_ids and not caveats:
        return f"{context_label}:missing_caveat_text_beside_claim"
    return None


def _unavailable_job(
    *,
    episode_id: str,
    attempt_number: int,
    article_id: str,
    version_id: str,
    primary_domain: str,
    article_title: str,
    publisher_url: str,
    failure_reason: str,
    manual_retry_allowed: bool = True,
) -> BriefingJobResult:
    return BriefingJobResult(
        job_id=_job_id(episode_id, article_id, version_id),
        attempt_number=attempt_number,
        episode_id=episode_id,
        article_id=article_id,
        version_id=version_id,
        primary_domain=primary_domain,
        status="briefing_unavailable",
        article_title=article_title,
        publisher_url=publisher_url,
        briefing=None,
        failure_reason=failure_reason,
        manual_retry_allowed=manual_retry_allowed,
        recipe_digest=None,
    )


def _validate_and_build_article_briefing(
    *,
    episode_id: str,
    selection: BriefingSelectionInput,
    draft: BriefingDraft,
    claim_verifier: ClaimVerifier,
    generator_id: str,
    validator_id: str,
    t57_receipt: T57EvaluationReceipt | None,
    max_context_tokens: int | None = None,
    max_verification_groups: int | None = None,
) -> tuple[ArticleBriefing | None, str | None]:
    unit = selection.unit

    if not isinstance(draft, BriefingDraft):
        return None, "invalid_briefing_draft_type"

    # 1. Summary claim checks.
    err = _check_single_unit_citations(draft.summary_claim, unit, "summary")
    if err:
        return None, err
    if draft.summary_claim.claim_type not in {"fact", "interpretation"}:
        return None, "summary_claim_must_be_fact_or_interpretation"
    err = _check_scope_fidelity(unit, draft.summary_claim.claim_text, "summary")
    if err:
        return None, err

    # 2. Takeaways checks (1..5; <3 allowed for short content without filler).
    if type(draft.takeaways) is not tuple or not (MIN_TAKEAWAYS <= len(draft.takeaways) <= MAX_TAKEAWAYS):
        return None, "invalid_takeaways_count"
    for idx, tk in enumerate(draft.takeaways):
        if not isinstance(tk, BriefingTakeawayDraft):
            return None, f"takeaway_{idx}:invalid_takeaway_draft"
        err = _check_single_unit_citations(tk.claim, unit, f"takeaway_{idx}")
        if err:
            return None, err
        err = _check_attribution_matches_claim_type(tk.attribution_label, tk.claim, f"takeaway_{idx}")
        if err:
            return None, err
        err = _check_caveats_beside_claim(tk.claim, tk.caveats, unit, f"takeaway_{idx}")
        if err:
            return None, err
        err = _check_scope_fidelity(unit, tk.claim.claim_text, f"takeaway_{idx}")
        if err:
            return None, err

    # 3. Practical implication checks.
    if not isinstance(draft.practical_implication, PracticalImplicationDraft):
        return None, "invalid_practical_implication_draft"
    imp = draft.practical_implication
    err = _check_single_unit_citations(imp.claim, unit, "practical_implication")
    if err:
        return None, err
    err = _check_attribution_matches_claim_type(imp.attribution_label, imp.claim, "practical_implication")
    if err:
        return None, err
    err = _check_caveats_beside_claim(imp.claim, imp.caveats, unit, "practical_implication")
    if err:
        return None, err
    err = _check_scope_fidelity(unit, imp.claim.claim_text, "practical_implication")
    if err:
        return None, err

    # 4. Optional Interview angle checks.
    angle_claims: list[ClaimUnit] = []
    if draft.interview_angle is not None:
        angle = draft.interview_angle
        if not isinstance(angle, InterviewAngleDraft):
            return None, "invalid_interview_angle_draft"
        if not _nonempty_safe_str(angle.question):
            return None, "invalid_interview_angle_question"
        if _GENERIC_SUMMARY_QUESTION_RE.search(angle.question):
            return None, "legacy_generic_interview_question_rejected"
        err = _check_scope_fidelity(unit, angle.question, "interview_angle_question")
        if err:
            return None, err
        if type(angle.talking_point_claims) is not tuple or not angle.talking_point_claims:
            return None, "missing_interview_angle_talking_points"
        if type(angle.is_hypothetical) is not bool:
            return None, "invalid_interview_angle_hypothetical_flag"
        has_hyp_claim = False
        for idx, tp_claim in enumerate(angle.talking_point_claims):
            err = _check_single_unit_citations(tp_claim, unit, f"interview_talking_point_{idx}")
            if err:
                return None, err
            err = _check_scope_fidelity(unit, tp_claim.claim_text, f"interview_talking_point_{idx}")
            if err:
                return None, err
            if tp_claim.claim_type == "hypothetical":
                has_hyp_claim = True
            angle_claims.append(tp_claim)
        if has_hyp_claim and not angle.is_hypothetical:
            return None, "unlabeled_hypothetical_interview_angle"
        if angle.is_hypothetical and not _nonempty_safe_str(angle.hypothetical_label):
            return None, "missing_hypothetical_label_on_interview_angle"
        if not angle.is_hypothetical and angle.hypothetical_label != "":
            return None, "unexpected_hypothetical_label_on_non_hypothetical_angle"

    # 5. Explanation claim containers check (single-unit bound + scope fidelity).
    if type(draft.interpretation_claims) is not tuple or type(draft.uncertainty_claims) is not tuple:
        return None, "invalid_explanation_claims_container"
    for idx, c in enumerate(draft.interpretation_claims):
        err = _check_single_unit_citations(c, unit, f"interpretation_claim_{idx}")
        if err:
            return None, err
        err = _check_scope_fidelity(unit, c.claim_text, f"interpretation_claim_{idx}")
        if err:
            return None, err
    for idx, c in enumerate(draft.uncertainty_claims):
        err = _check_single_unit_citations(c, unit, f"uncertainty_claim_{idx}")
        if err:
            return None, err
        err = _check_scope_fidelity(unit, c.claim_text, f"uncertainty_claim_{idx}")
        if err:
            return None, err

    # 6. Collect all primary claims & output sentences and run TP15 validator.
    all_claims = (
        (draft.summary_claim,)
        + tuple(tk.claim for tk in draft.takeaways)
        + (imp.claim,)
        + tuple(angle_claims)
    )
    output_sentences = tuple(c.claim_text.strip() for c in all_claims)

    support_map = validate_grounded_claims(
        (unit,),
        all_claims,
        output_sentences,
        claim_verifier,
        interpretation_claims=draft.interpretation_claims,
        uncertainty_claims=draft.uncertainty_claims,
        max_context_tokens=max_context_tokens,
        max_verification_groups=max_verification_groups,
    )
    if not support_map.valid or support_map.withheld or support_map.explanation is None:
        reasons = ",".join(support_map.failure_reasons) or "validation_withheld"
        return None, f"support_validation_failed:{reasons}"

    # 7. Assemble immutable validated briefing components and exact evidence recipe.
    validated_takeaways = tuple(
        BriefingTakeaway(
            claim_id=tk.claim.claim_id,
            text=tk.claim.claim_text.strip(),
            attribution_label=tk.attribution_label,
            citations=tk.claim.citations,
            caveat_block_ids=tk.claim.caveat_block_ids,
            caveats=tuple(c.strip() for c in tk.caveats),
        )
        for tk in draft.takeaways
    )
    validated_implication = PracticalImplication(
        claim_id=imp.claim.claim_id,
        text=imp.claim.claim_text.strip(),
        attribution_label=imp.attribution_label,
        citations=imp.claim.citations,
        caveat_block_ids=imp.claim.caveat_block_ids,
        caveats=tuple(c.strip() for c in imp.caveats),
    )

    validated_angle: InterviewAngle | None = None
    if draft.interview_angle is not None:
        angle = draft.interview_angle
        angle_citations = tuple(
            ref for c in angle.talking_point_claims for ref in c.citations
        )
        talking_points = tuple(c.claim_text.strip() for c in angle.talking_point_claims)
        claim_ids = tuple(c.claim_id for c in angle.talking_point_claims)
        angle_core = {
            "question": angle.question.strip(),
            "talking_points": list(talking_points),
            "claim_ids": list(claim_ids),
            "citations": [asdict(ref) for ref in angle_citations],
            "publisher_url": unit.publication.source_url,
            "article_id": unit.article_id,
            "version_id": unit.version_id,
            "is_hypothetical": angle.is_hypothetical,
            "hypothetical_label": angle.hypothetical_label.strip(),
        }
        validated_angle = InterviewAngle(
            question=angle.question.strip(),
            talking_points=talking_points,
            claim_ids=claim_ids,
            citations=angle_citations,
            publisher_url=unit.publication.source_url,
            article_id=unit.article_id,
            version_id=unit.version_id,
            is_hypothetical=angle.is_hypothetical,
            hypothetical_label=angle.hypothetical_label.strip(),
            angle_digest=_canonical_digest(angle_core),
        )

    passage_ids = tuple(
        sorted({
            ref.passage_id
            for c in all_claims + draft.interpretation_claims + draft.uncertainty_claims
            for ref in c.citations
        })
    )
    t57_digest = t57_receipt.receipt_digest if t57_receipt is not None else "homelab-unreceipted"
    recipe_core = {
        "schema_version": BRIEFING_SCHEMA_VERSION,
        "episode_id": episode_id,
        "article_id": unit.article_id,
        "version_id": unit.version_id,
        "source_kind": unit.source_kind,
        "unit_scope": unit.unit_scope,
        "primary_domain": selection.primary_domain,
        "publisher_name": unit.publication.publisher,
        "publisher_url": unit.publication.source_url,
        "generator_id": generator_id,
        "validator_id": validator_id,
        "t57_receipt_digest": t57_digest,
        "support_map_digest": support_map.support_map_digest,
        "passage_ids": list(passage_ids),
    }
    recipe = BriefingEvidenceRecipe(
        schema_version=BRIEFING_SCHEMA_VERSION,
        episode_id=episode_id,
        article_id=unit.article_id,
        version_id=unit.version_id,
        source_kind=unit.source_kind,
        unit_scope=unit.unit_scope,
        primary_domain=selection.primary_domain,
        publisher_name=unit.publication.publisher,
        publisher_url=unit.publication.source_url,
        generator_id=generator_id,
        validator_id=validator_id,
        t57_receipt_digest=t57_digest,
        support_map_digest=support_map.support_map_digest,
        passage_ids=passage_ids,
        recipe_digest=_canonical_digest(recipe_core),
    )

    briefing = ArticleBriefing(
        episode_id=episode_id,
        article_id=unit.article_id,
        version_id=unit.version_id,
        primary_domain=selection.primary_domain,
        article_title=selection.article_title.strip(),
        publisher_name=unit.publication.publisher,
        publisher_url=unit.publication.source_url,
        source_kind=unit.source_kind,
        unit_scope=unit.unit_scope,
        summary=draft.summary_claim.claim_text.strip(),
        summary_claim_id=draft.summary_claim.claim_id,
        takeaways=validated_takeaways,
        practical_implication=validated_implication,
        interview_angle=validated_angle,
        recipe=recipe,
        support_map=support_map,
    )
    return briefing, None


def _run_single_briefing_job(
    *,
    episode_id: str,
    attempt_number: int,
    selection: BriefingSelectionInput,
    draft_generator: BriefingDraftGenerator,
    claim_verifier: ClaimVerifier,
    generator_id: str,
    validator_id: str,
    t57_receipt: T57EvaluationReceipt | None,
    max_context_tokens: int | None = None,
    max_verification_groups: int | None = None,
) -> BriefingJobResult:
    unit = selection.unit
    article_id = unit.article_id
    version_id = unit.version_id
    article_title = selection.article_title.strip()
    publisher_url = unit.publication.source_url
    job_id = _job_id(episode_id, article_id, version_id)

    request = BriefingGenerationRequest(
        episode_id=episode_id,
        job_id=job_id,
        attempt_number=attempt_number,
        unit=unit,
        primary_domain=selection.primary_domain,
        article_title=article_title,
    )
    try:
        draft = draft_generator(request)
    except Exception as exc:
        return _unavailable_job(
            episode_id=episode_id,
            attempt_number=attempt_number,
            article_id=article_id,
            version_id=version_id,
            primary_domain=selection.primary_domain,
            article_title=article_title,
            publisher_url=publisher_url,
            failure_reason=f"generator_error:{type(exc).__name__}",
        )

    try:
        briefing, failure = _validate_and_build_article_briefing(
            episode_id=episode_id,
            selection=selection,
            draft=draft,
            claim_verifier=claim_verifier,
            generator_id=generator_id,
            validator_id=validator_id,
            t57_receipt=t57_receipt,
            max_context_tokens=max_context_tokens,
            max_verification_groups=max_verification_groups,
        )
    except Exception as exc:
        return _unavailable_job(
            episode_id=episode_id,
            attempt_number=attempt_number,
            article_id=article_id,
            version_id=version_id,
            primary_domain=selection.primary_domain,
            article_title=article_title,
            publisher_url=publisher_url,
            failure_reason=f"validation_error:{type(exc).__name__}",
        )
    if briefing is None:
        return _unavailable_job(
            episode_id=episode_id,
            attempt_number=attempt_number,
            article_id=article_id,
            version_id=version_id,
            primary_domain=selection.primary_domain,
            article_title=article_title,
            publisher_url=publisher_url,
            failure_reason=failure or "briefing_validation_failed",
        )

    return BriefingJobResult(
        job_id=job_id,
        attempt_number=attempt_number,
        episode_id=episode_id,
        article_id=article_id,
        version_id=version_id,
        primary_domain=selection.primary_domain,
        status="available",
        article_title=article_title,
        publisher_url=publisher_url,
        briefing=briefing,
        failure_reason=None,
        manual_retry_allowed=False,
        recipe_digest=briefing.recipe.recipe_digest,
    )


def project_practice_card(job: BriefingJobResult) -> PracticeCard | None:
    """Read-only projection of one validated InterviewAngle to a PracticeCard.

    Performs zero generation, zero mastery scoring, and zero quota/filler.
    Returns None when the job is unavailable or has no supported InterviewAngle.
    Raises ValueError on a tampered available job, briefing, or InterviewAngle.
    """
    if not isinstance(job, BriefingJobResult):
        raise ValueError("invalid_briefing_job_result")
    if job.status == "briefing_unavailable":
        return None
    ok, reason = _verify_available_job_integrity(job)
    if not ok:
        raise ValueError(f"tampered_briefing_job:{reason}")
    assert job.briefing is not None
    angle = job.briefing.interview_angle
    if angle is None:
        return None
    card_id = f"practice:{job.episode_id}:{job.article_id}@{job.version_id}"
    return PracticeCard(
        card_id=card_id,
        episode_id=job.episode_id,
        article_id=job.article_id,
        version_id=job.version_id,
        primary_domain=job.primary_domain,
        article_title=job.article_title,
        front_question=angle.question,
        back_talking_points=angle.talking_points,
        citations=angle.citations,
        publisher_url=angle.publisher_url,
        is_hypothetical=angle.is_hypothetical,
        hypothetical_label=angle.hypothetical_label,
        source_angle_digest=angle.angle_digest,
    )


def build_practice_cards(jobs: tuple[BriefingJobResult, ...]) -> tuple[PracticeCard, ...]:
    """Read-only projection of validated InterviewAngles across briefing jobs."""
    if type(jobs) is not tuple:
        raise ValueError("jobs_must_be_tuple")
    cards: list[PracticeCard] = []
    for job in jobs:
        card = project_practice_card(job)
        if card is not None:
            cards.append(card)
    return tuple(cards)


def generate_domain_briefings(
    episode_id: str,
    selections: tuple[BriefingSelectionInput, ...],
    draft_generator: BriefingDraftGenerator,
    claim_verifier: ClaimVerifier,
    *,
    generator_id: str,
    validator_id: str,
    t57_receipt: T57EvaluationReceipt | None,
    require_human_frozen_t57: bool = False,
    allow_homelab_unreceipted: bool = False,
    max_jobs_budget: int | None = None,
    max_context_tokens: int | None = None,
    max_verification_groups: int | None = None,
) -> DomainBriefingBatch:
    """Run isolated per-article briefing jobs for one episode within budget."""
    if not _nonempty_safe_str(episode_id):
        raise ValueError("invalid_episode_id")
    if not _nonempty_safe_str(generator_id):
        raise ValueError("invalid_generator_id")
    if not _nonempty_safe_str(validator_id):
        raise ValueError("invalid_validator_id")
    if not callable(draft_generator):
        raise ValueError("invalid_draft_generator")
    if not callable(claim_verifier):
        raise ValueError("invalid_claim_verifier")
    if type(require_human_frozen_t57) is not bool:
        raise ValueError("invalid_require_human_frozen_t57")
    if type(allow_homelab_unreceipted) is not bool:
        raise ValueError("invalid_allow_homelab_unreceipted")
    if max_jobs_budget is not None:
        if type(max_jobs_budget) is not int or max_jobs_budget < 0:
            raise ValueError("invalid_max_jobs_budget")
    if max_context_tokens is not None:
        if type(max_context_tokens) is not int or max_context_tokens <= 0:
            raise ValueError("invalid_max_context_tokens")
    if max_verification_groups is not None:
        if type(max_verification_groups) is not int or max_verification_groups <= 0:
            raise ValueError("invalid_max_verification_groups")
    if not isinstance(selections, (tuple, list)):
        raise ValueError("invalid_selections_container")

    # Validate each selection input fail-closed before running isolated jobs.
    validated_selections: list[BriefingSelectionInput] = []
    seen_article_ids: set[str] = set()
    for item in selections:
        if not isinstance(item, BriefingSelectionInput):
            raise ValueError("invalid_selection_input")
        if not isinstance(item.unit, SourceUnit):
            raise ValueError("invalid_selection_source_unit")
        validated_unit = validate_source_unit(item.unit)
        if type(item.primary_domain) is not str or item.primary_domain not in ALLOWED_PRIMARY_DOMAINS:
            raise ValueError(f"invalid_primary_domain:{item.primary_domain}")
        if not _nonempty_safe_str(item.article_title):
            raise ValueError("invalid_article_title")
        if validated_unit.article_id in seen_article_ids:
            raise ValueError(f"duplicate_selection_article_id:{validated_unit.article_id}")
        seen_article_ids.add(validated_unit.article_id)
        validated_selections.append(
            BriefingSelectionInput(
                unit=validated_unit,
                primary_domain=item.primary_domain,
                article_title=item.article_title.strip(),
            )
        )

    if allow_homelab_unreceipted and t57_receipt is None:
        t57_ok, t57_err = True, ""
    else:
        t57_ok, t57_err = _validate_t57_gate(
            t57_receipt,
            require_human_frozen_t57=require_human_frozen_t57,
        )
    jobs: list[BriefingJobResult] = []
    budget_deferred = 0
    attempted = 0

    for selection in validated_selections:
        if not t57_ok:
            jobs.append(
                _unavailable_job(
                    episode_id=episode_id.strip(),
                    attempt_number=0,
                    article_id=selection.unit.article_id,
                    version_id=selection.unit.version_id,
                    primary_domain=selection.primary_domain,
                    article_title=selection.article_title,
                    publisher_url=selection.unit.publication.source_url,
                    failure_reason=t57_err,
                    manual_retry_allowed=True,
                )
            )
            continue

        if max_jobs_budget is not None and attempted >= max_jobs_budget:
            budget_deferred += 1
            jobs.append(
                _unavailable_job(
                    episode_id=episode_id.strip(),
                    attempt_number=0,
                    article_id=selection.unit.article_id,
                    version_id=selection.unit.version_id,
                    primary_domain=selection.primary_domain,
                    article_title=selection.article_title,
                    publisher_url=selection.unit.publication.source_url,
                    failure_reason="budget_exhausted",
                    manual_retry_allowed=True,
                )
            )
            continue

        attempted += 1
        jobs.append(
            _run_single_briefing_job(
                episode_id=episode_id.strip(),
                attempt_number=1,
                selection=selection,
                draft_generator=draft_generator,
                claim_verifier=claim_verifier,
                generator_id=generator_id.strip(),
                validator_id=validator_id.strip(),
                t57_receipt=t57_receipt,
                max_context_tokens=max_context_tokens,
                max_verification_groups=max_verification_groups,
            )
        )

    jobs_tuple = tuple(jobs)
    by_domain = tuple(
        (domain_id, tuple(j for j in jobs_tuple if j.primary_domain == domain_id))
        for domain_id in _ORDERED_DOMAIN_IDS
    )
    practice_cards = build_practice_cards(jobs_tuple)
    available_count = sum(1 for j in jobs_tuple if j.status == "available")
    unavailable_count = len(jobs_tuple) - available_count

    return DomainBriefingBatch(
        schema_version=BRIEFING_SCHEMA_VERSION,
        episode_id=episode_id.strip(),
        jobs=jobs_tuple,
        jobs_by_domain=by_domain,
        practice_cards=practice_cards,
        available_count=available_count,
        unavailable_count=unavailable_count,
        budget_deferred_count=budget_deferred,
    )


def retry_article_briefing_job(
    prior_job: BriefingJobResult,
    selection: BriefingSelectionInput,
    draft_generator: BriefingDraftGenerator,
    claim_verifier: ClaimVerifier,
    *,
    episode_id: str,
    generator_id: str,
    validator_id: str,
    t57_receipt: T57EvaluationReceipt | None,
    require_human_frozen_t57: bool = False,
    allow_homelab_unreceipted: bool = False,
    max_context_tokens: int | None = None,
    max_verification_groups: int | None = None,
) -> BriefingJobResult:
    """Explicit manual retry for one unavailable article/version briefing job.

    Never attaches a retry result to another episode, article, or version.
    Performs exactly one new attempt (no automatic retry loop).
    """
    if type(require_human_frozen_t57) is not bool:
        raise ValueError("invalid_require_human_frozen_t57")
    if type(allow_homelab_unreceipted) is not bool:
        raise ValueError("invalid_allow_homelab_unreceipted")
    if max_context_tokens is not None:
        if type(max_context_tokens) is not int or max_context_tokens <= 0:
            raise ValueError("invalid_max_context_tokens")
    if max_verification_groups is not None:
        if type(max_verification_groups) is not int or max_verification_groups <= 0:
            raise ValueError("invalid_max_verification_groups")
    if not isinstance(prior_job, BriefingJobResult):
        raise ValueError("invalid_prior_job")
    if type(prior_job.attempt_number) is not int or prior_job.attempt_number < 0:
        raise ValueError("invalid_prior_attempt_number")
    if type(prior_job.primary_domain) is not str or prior_job.primary_domain not in ALLOWED_PRIMARY_DOMAINS:
        raise ValueError("invalid_prior_primary_domain")
    expected_job_id = _job_id(prior_job.episode_id, prior_job.article_id, prior_job.version_id)
    if prior_job.job_id != expected_job_id:
        raise ValueError("retry_target_mismatch:job_id")
    if (
        prior_job.status != "briefing_unavailable"
        or prior_job.manual_retry_allowed is not True
        or prior_job.briefing is not None
    ):
        raise ValueError("manual_retry_not_allowed_for_job")
    if not _nonempty_safe_str(episode_id) or episode_id.strip() != prior_job.episode_id:
        raise ValueError("retry_target_mismatch:episode_id")
    if not _nonempty_safe_str(generator_id):
        raise ValueError("invalid_generator_id")
    if not _nonempty_safe_str(validator_id):
        raise ValueError("invalid_validator_id")
    if not callable(draft_generator) or not callable(claim_verifier):
        raise ValueError("invalid_generator_or_verifier")
    if not isinstance(selection, BriefingSelectionInput) or not isinstance(selection.unit, SourceUnit):
        raise ValueError("invalid_selection_input")
    if type(selection.primary_domain) is not str or selection.primary_domain not in ALLOWED_PRIMARY_DOMAINS:
        raise ValueError(f"invalid_primary_domain:{selection.primary_domain}")
    validated_unit = validate_source_unit(selection.unit)
    if validated_unit.article_id != prior_job.article_id:
        raise ValueError("retry_target_mismatch:article_id")
    if validated_unit.version_id != prior_job.version_id:
        raise ValueError("retry_target_mismatch:version_id")
    if selection.primary_domain != prior_job.primary_domain:
        raise ValueError("retry_target_mismatch:primary_domain")
    if not _nonempty_safe_str(selection.article_title):
        raise ValueError("invalid_article_title")

    next_attempt = prior_job.attempt_number + 1
    if allow_homelab_unreceipted and t57_receipt is None:
        t57_ok, t57_err = True, ""
    else:
        t57_ok, t57_err = _validate_t57_gate(
            t57_receipt,
            require_human_frozen_t57=require_human_frozen_t57,
        )
    if not t57_ok:
        return _unavailable_job(
            episode_id=prior_job.episode_id,
            attempt_number=next_attempt,
            article_id=validated_unit.article_id,
            version_id=validated_unit.version_id,
            primary_domain=selection.primary_domain,
            article_title=selection.article_title.strip(),
            publisher_url=validated_unit.publication.source_url,
            failure_reason=t57_err,
            manual_retry_allowed=True,
        )

    return _run_single_briefing_job(
        episode_id=prior_job.episode_id,
        attempt_number=next_attempt,
        selection=BriefingSelectionInput(
            unit=validated_unit,
            primary_domain=selection.primary_domain,
            article_title=selection.article_title.strip(),
        ),
        draft_generator=draft_generator,
        claim_verifier=claim_verifier,
        generator_id=generator_id.strip(),
        validator_id=validator_id.strip(),
        t57_receipt=t57_receipt,
        max_context_tokens=max_context_tokens,
        max_verification_groups=max_verification_groups,
    )
