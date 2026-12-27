"""One-presenter grounded episode narration generator and cue validator.

Generates single-presenter grounded episode narration scripts and validated cues:
- Single presenter + voice_id bound in NarrationRecipe (rejects Host A/B or
  multi-speaker alternation for new scripts).
- Story-to-multiple-article joins (1..N admitted SourceUnit versions per story),
  distinct stories in the same domain, cross-article citations on related
  stories, and neutral transitions on unrelated stories.
- Retires one-chapter-per-article and narrate-all/chapter-count quotas.
- Grounded content (what happened, why interesting, key takeaways) validated via
  validate_grounded_claims() with T57 gate enforcement and inert PI checks.
- Flexible 10-20 minute target (within_target, sparse_shorter without filler,
  grounded_over_target with duration_variance_note without truncation).
- Validated recipe/citation/cue contract for measured audio
  (measured_start_seconds=None until measured audio synthesis, or plain_audio_only
  when timing cannot be established; never uses source transcript cues).
- Fail-closed NarrationGenerationFailure(status="podcast_unavailable") on any
  validation, T57, host, grounding, or association failure.
"""

from dataclasses import asdict, replace
import math
import re
from typing import Callable

from src.evidence_contracts import SourceUnit, original_publication_event, validate_source_unit
from src.generation.briefing import (
    _canonical_digest,
    _check_scope_fidelity,
    _nonempty_safe_str,
    _validate_t57_gate,
)
from src.generation.narration_contracts import (
    ALLOWED_PRIMARY_DOMAINS,
    CUE_ALIGNMENT_STATUSES,
    DEFAULT_WORDS_PER_MINUTE,
    DURATION_CLASSIFICATIONS,
    NARRATION_SCHEMA_VERSION,
    TARGET_MAX_MINUTES,
    TARGET_MIN_MINUTES,
    TRANSITION_MODES,
    CueAlignmentContract,
    EpisodeNarrationDraft,
    NarrationEpisodeRequest,
    NarrationGenerationFailure,
    NarrationRecipe,
    NarrationSegmentDraft,
    NarrationSourceInput,
    NarrationStoryDraft,
    NarrationStoryPlan,
    StoryChapterBinding,
    ValidatedEpisodeScript,
    ValidatedNarratedStory,
    ValidatedNarrationSegment,
)
from src.generation.support_contracts import (
    SUPPORT_SCHEMA_VERSION,
    CitationRef,
    ClaimUnit,
    T57EvaluationReceipt,
    ValidatedSupportMap,
)
from src.generation.support_validator import ClaimVerifier, validate_grounded_claims


NarrationDraftGenerator = Callable[[NarrationEpisodeRequest], EpisodeNarrationDraft]

_LEGACY_HOST_RE = re.compile(r"\bhost\s*[ab]\b", re.IGNORECASE)
_MULTI_PRESENTER_RE = re.compile(r"(?:\s&\s|\sand\s|,|/|\+)", re.IGNORECASE)
_FORBIDDEN_SPOKEN_LABEL_RE = re.compile(
    r"\b(?:source|further)\s+excerpt\s*:",
    re.IGNORECASE,
)
_SPOKEN_HOST_PREFIX_RE = re.compile(r"(?:^|\n)\s*host\s*[ab]\s*:", re.IGNORECASE)
_FILLER_PADDING_RE = re.compile(
    r"\b(?:to\s+fill\s+time|padding\s+out\s+the\s+episode|"
    r"just\s+to\s+(?:reach|hit|meet)\s+the\s+(?:target|minute\s+mark)|"
    r"filler\s+(?:content|segment))\b",
    re.IGNORECASE,
)
_LEGACY_CONTENT_BASES = frozenset({"rss_summaries", "rss_excerpts", "generic_card"})
_FORBIDDEN_DOMAIN_AUDIO_KEYS = frozenset({
    "domain_audio",
    "domain_narration",
    "listen_control",
    "listen_url",
})


def _safe_episode_context(request: object) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Extract episode_id and any valid bound unit pairs without raising."""
    episode_id = "unknown"
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    try:
        if isinstance(request, NarrationEpisodeRequest):
            if _nonempty_safe_str(request.episode_id):
                episode_id = request.episode_id.strip()
            plans = request.story_plans
            if isinstance(plans, tuple):
                for plan in plans:
                    if not isinstance(plan, NarrationStoryPlan):
                        continue
                    inputs = plan.source_inputs
                    if not isinstance(inputs, tuple):
                        continue
                    for src in inputs:
                        if isinstance(src, NarrationSourceInput) and isinstance(src.unit, SourceUnit):
                            aid = src.unit.article_id
                            vid = src.unit.version_id
                            if _nonempty_safe_str(aid) and _nonempty_safe_str(vid):
                                pair = (aid, vid)
                                if pair not in seen:
                                    seen.add(pair)
                                    pairs.append(pair)
    except Exception:
        pass
    return episode_id, tuple(sorted(pairs))


def _failure(
    episode_id: str,
    reason: str,
    blocking_stage: str,
    preserved_unit_versions: tuple[tuple[str, str], ...] = (),
) -> NarrationGenerationFailure:
    return NarrationGenerationFailure(
        schema_version=NARRATION_SCHEMA_VERSION,
        status="podcast_unavailable",
        episode_id=episode_id,
        failure_reason=reason,
        blocking_stage=blocking_stage,
        preserve_article_only_publication=True,
        preserved_unit_versions=preserved_unit_versions,
    )


def _is_valid_single_presenter(name: object) -> bool:
    if not _nonempty_safe_str(name):
        return False
    assert isinstance(name, str)
    cleaned = name.strip()
    if _LEGACY_HOST_RE.search(cleaned) or _MULTI_PRESENTER_RE.search(cleaned):
        return False
    return True


def _is_valid_single_voice(voice_id: object) -> bool:
    if not _nonempty_safe_str(voice_id):
        return False
    assert isinstance(voice_id, str)
    cleaned = voice_id.strip()
    if _LEGACY_HOST_RE.search(cleaned) or _MULTI_PRESENTER_RE.search(cleaned):
        return False
    return True


def _check_spoken_text(
    text: object,
    units: tuple[SourceUnit, ...],
    context_label: str,
) -> str | None:
    if not _nonempty_safe_str(text):
        return f"{context_label}:unsafe_or_empty_spoken_text"
    assert isinstance(text, str)
    if _FORBIDDEN_SPOKEN_LABEL_RE.search(text):
        return f"{context_label}:forbidden_rss_excerpt_spoken_label"
    if _SPOKEN_HOST_PREFIX_RE.search(text):
        return f"{context_label}:legacy_host_speaker_prefix_rejected"
    if _FILLER_PADDING_RE.search(text):
        return f"{context_label}:filler_padding_rejected"
    for unit in units:
        err = _check_scope_fidelity(unit, text, context_label)
        if err:
            return err
    return None


def _check_claim_container(
    claims: object,
    allowed_keys: set[tuple[str, str]],
    units: tuple[SourceUnit, ...],
    context_label: str,
) -> str | None:
    if type(claims) is not tuple:
        return f"{context_label}:invalid_claims_container"
    for idx, claim in enumerate(claims):
        if not isinstance(claim, ClaimUnit):
            return f"{context_label}_{idx}:invalid_claim_unit"
        if not _nonempty_safe_str(claim.claim_id):
            return f"{context_label}_{idx}:invalid_claim_id"
        if not _nonempty_safe_str(claim.claim_text):
            return f"{context_label}_{idx}:unsafe_or_empty_claim_text"
        if type(claim.cross_article_relation) is not bool:
            return f"{context_label}_{idx}:invalid_cross_article_flag"
        if type(claim.caveat_block_ids) is not tuple:
            return f"{context_label}_{idx}:invalid_caveat_block_ids"
        if type(claim.citations) is not tuple or not claim.citations:
            return f"{context_label}_{idx}:missing_citations"
        for ref in claim.citations:
            if not isinstance(ref, CitationRef):
                return f"{context_label}_{idx}:invalid_citation_ref"
            if (ref.article_id, ref.version_id) not in allowed_keys:
                return f"{context_label}_{idx}:foreign_article_or_version_citation"
        for unit in units:
            err = _check_scope_fidelity(unit, claim.claim_text, f"{context_label}_{idx}")
            if err:
                return err
    return None


def _classify_duration(estimated_duration_seconds: float) -> tuple[str, str | None]:
    minutes = estimated_duration_seconds / 60.0
    if minutes < TARGET_MIN_MINUTES:
        return "sparse_shorter", None
    if minutes <= TARGET_MAX_MINUTES:
        return "within_target", None
    note = (
        f"Grounded useful narration estimated at {minutes:.1f} min exceeds "
        "10-20 min target; full grounded content preserved without truncation."
    )
    return "grounded_over_target", note


def _compute_script_digest(
    *,
    episode_id: str,
    presenter_name: str,
    voice_id: str,
    segments: tuple[ValidatedNarrationSegment, ...],
    chapters: tuple[StoryChapterBinding, ...],
    total_words: int,
    estimated_duration_seconds: float,
    duration_classification: str,
) -> str:
    return _canonical_digest({
        "schema_version": NARRATION_SCHEMA_VERSION,
        "episode_id": episode_id,
        "presenter_name": presenter_name,
        "voice_id": voice_id,
        "segments": [asdict(s) for s in segments],
        "chapters": [
            {
                "story_id": c.story_id,
                "primary_domain": c.primary_domain,
                "chapter_title": c.chapter_title,
                "segment_range": list(c.segment_range),
                "cited_versions": [list(pair) for pair in c.cited_versions],
                "publisher_urls": list(c.publisher_urls),
            }
            for c in chapters
        ],
        "total_words": total_words,
        "estimated_duration_seconds": estimated_duration_seconds,
        "duration_classification": duration_classification,
    })


def _compute_narration_recipe_digest(recipe: NarrationRecipe) -> str:
    return _canonical_digest({
        "schema_version": recipe.schema_version,
        "episode_id": recipe.episode_id,
        "presenter_name": recipe.presenter_name,
        "voice_id": recipe.voice_id,
        "generator_id": recipe.generator_id,
        "validator_id": recipe.validator_id,
        "t57_receipt_digest": recipe.t57_receipt_digest,
        "bound_unit_versions": [list(pair) for pair in recipe.bound_unit_versions],
        "story_joins": [
            [story_id, [list(pair) for pair in versions]]
            for story_id, versions in recipe.story_joins
        ],
        "support_map_digests": [
            [story_id, sm_digest]
            for story_id, sm_digest in recipe.support_map_digests
        ],
        "script_digest": recipe.script_digest,
    })


def _compute_support_map_digest(sm: ValidatedSupportMap) -> str:
    return _canonical_digest({
        "schema_version": SUPPORT_SCHEMA_VERSION,
        "valid": True,
        "withheld": False,
        "bound_unit_versions": [list(pair) for pair in sm.bound_unit_versions],
        "claims": [asdict(c) for c in sm.claims],
        "verdicts": [asdict(v) for v in sm.verdicts],
        "group_accounting": [asdict(g) for g in sm.group_accounting],
        "explanation": asdict(sm.explanation),
    })


def _validate_request(
    request: NarrationEpisodeRequest,
) -> tuple[NarrationEpisodeRequest | None, str | None]:
    if not isinstance(request, NarrationEpisodeRequest):
        return None, "invalid_narration_request_type"
    if not _nonempty_safe_str(request.episode_id):
        return None, "invalid_episode_id"
    if not _is_valid_single_presenter(request.presenter_name):
        return None, "invalid_single_presenter_identity"
    if not _is_valid_single_voice(request.voice_id):
        return None, "invalid_single_voice_id"
    if (
        type(request.words_per_minute) is not int
        or request.words_per_minute < 60
        or request.words_per_minute > 300
    ):
        return None, "invalid_words_per_minute"
    if type(request.story_plans) is not tuple or not request.story_plans:
        return None, "missing_story_plans"

    seen_story_ids: set[str] = set()
    seen_chapter_titles: set[str] = set()
    article_version_by_id: dict[str, str] = {}
    validated_plans: list[NarrationStoryPlan] = []

    for plan_idx, plan in enumerate(request.story_plans):
        if not isinstance(plan, NarrationStoryPlan):
            return None, f"story_{plan_idx}:invalid_story_plan"
        if not _nonempty_safe_str(plan.story_id):
            return None, f"story_{plan_idx}:invalid_story_id"
        story_id = plan.story_id.strip()
        if story_id in seen_story_ids:
            return None, f"duplicate_story_id:{story_id}"
        seen_story_ids.add(story_id)

        if type(plan.primary_domain) is not str or plan.primary_domain not in ALLOWED_PRIMARY_DOMAINS:
            return None, f"{story_id}:invalid_primary_domain"
        if not _nonempty_safe_str(plan.chapter_title):
            return None, f"{story_id}:invalid_chapter_title"
        chapter_title = plan.chapter_title.strip()
        if chapter_title in seen_chapter_titles:
            return None, f"{story_id}:duplicate_chapter_title"
        seen_chapter_titles.add(chapter_title)

        if type(plan.is_related_to_previous) is not bool:
            return None, f"{story_id}:invalid_is_related_to_previous_flag"
        if plan_idx == 0 and plan.is_related_to_previous:
            return None, f"{story_id}:first_story_cannot_be_related_to_previous"
        if type(plan.relationship_article_ids) is not tuple or any(
            not _nonempty_safe_str(aid) for aid in plan.relationship_article_ids
        ):
            return None, f"{story_id}:invalid_relationship_article_ids"
        if not plan.is_related_to_previous and plan.relationship_article_ids:
            return None, f"{story_id}:unrelated_story_forbids_relationship_article_ids"

        if type(plan.source_inputs) is not tuple or not plan.source_inputs:
            return None, f"{story_id}:missing_source_inputs"

        seen_story_pairs: set[tuple[str, str]] = set()
        validated_sources: list[NarrationSourceInput] = []
        for s_idx, src in enumerate(plan.source_inputs):
            if not isinstance(src, NarrationSourceInput):
                return None, f"{story_id}:source_{s_idx}:invalid_source_input"
            if not isinstance(src.unit, SourceUnit):
                return None, f"{story_id}:source_{s_idx}:invalid_source_unit"
            try:
                v_unit = validate_source_unit(src.unit)
            except ValueError:
                return None, f"{story_id}:source_{s_idx}:invalid_source_unit"
            if original_publication_event(v_unit) is None:
                return None, f"{story_id}:source_{s_idx}:missing_known_publication_event"
            if type(src.primary_domain) is not str or src.primary_domain not in ALLOWED_PRIMARY_DOMAINS:
                return None, f"{story_id}:source_{s_idx}:invalid_primary_domain"
            if not _nonempty_safe_str(src.article_title):
                return None, f"{story_id}:source_{s_idx}:invalid_article_title"

            pair = (v_unit.article_id, v_unit.version_id)
            if pair in seen_story_pairs:
                return None, f"{story_id}:duplicate_source_version:{v_unit.article_id}"
            seen_story_pairs.add(pair)

            existing_ver = article_version_by_id.get(v_unit.article_id)
            if existing_ver is not None and existing_ver != v_unit.version_id:
                return None, f"{story_id}:conflicting_article_versions:{v_unit.article_id}"
            article_version_by_id[v_unit.article_id] = v_unit.version_id

            validated_sources.append(
                NarrationSourceInput(
                    unit=v_unit,
                    primary_domain=src.primary_domain,
                    article_title=src.article_title.strip(),
                )
            )

        validated_plans.append(
            NarrationStoryPlan(
                story_id=story_id,
                primary_domain=plan.primary_domain,
                chapter_title=chapter_title,
                source_inputs=tuple(validated_sources),
                is_related_to_previous=plan.is_related_to_previous,
                relationship_article_ids=tuple(a.strip() for a in plan.relationship_article_ids),
            )
        )

    normalized_request = NarrationEpisodeRequest(
        episode_id=request.episode_id.strip(),
        presenter_name=request.presenter_name.strip(),
        voice_id=request.voice_id.strip(),
        story_plans=tuple(validated_plans),
        words_per_minute=request.words_per_minute,
    )
    return normalized_request, None


def generate_episode_narration(
    request: NarrationEpisodeRequest,
    draft_generator: NarrationDraftGenerator,
    claim_verifier: ClaimVerifier,
    *,
    generator_id: str,
    validator_id: str,
    t57_receipt: T57EvaluationReceipt | None,
    require_human_frozen_t57: bool = False,
    allow_homelab_unreceipted: bool = False,
    max_context_tokens: int | None = None,
    max_verification_groups: int | None = None,
) -> ValidatedEpisodeScript | NarrationGenerationFailure:
    """Generate and validate a one-presenter grounded episode narration script."""
    safe_ep_id, safe_pairs = _safe_episode_context(request)

    if type(require_human_frozen_t57) is not bool:
        return _failure(safe_ep_id, "invalid_require_human_frozen_t57", "precondition_validation", safe_pairs)
    if type(allow_homelab_unreceipted) is not bool:
        return _failure(safe_ep_id, "invalid_allow_homelab_unreceipted", "precondition_validation", safe_pairs)
    if max_context_tokens is not None and (type(max_context_tokens) is not int or max_context_tokens <= 0):
        return _failure(safe_ep_id, "invalid_max_context_tokens", "precondition_validation", safe_pairs)
    if max_verification_groups is not None and (type(max_verification_groups) is not int or max_verification_groups <= 0):
        return _failure(safe_ep_id, "invalid_max_verification_groups", "precondition_validation", safe_pairs)
    if not _nonempty_safe_str(generator_id):
        return _failure(safe_ep_id, "invalid_generator_id", "precondition_validation", safe_pairs)
    if not _nonempty_safe_str(validator_id):
        return _failure(safe_ep_id, "invalid_validator_id", "precondition_validation", safe_pairs)
    if not callable(draft_generator):
        return _failure(safe_ep_id, "invalid_draft_generator", "precondition_validation", safe_pairs)
    if not callable(claim_verifier):
        return _failure(safe_ep_id, "invalid_claim_verifier", "precondition_validation", safe_pairs)

    try:
        norm_req, req_err = _validate_request(request)
    except Exception as exc:
        return _failure(safe_ep_id, f"request_validation_error:{type(exc).__name__}", "request_validation", safe_pairs)
    if norm_req is None:
        return _failure(safe_ep_id, req_err or "invalid_request", "request_validation", safe_pairs)

    bound_versions = tuple(
        sorted({
            (src.unit.article_id, src.unit.version_id)
            for plan in norm_req.story_plans
            for src in plan.source_inputs
        })
    )

    if allow_homelab_unreceipted and t57_receipt is None:
        t57_ok, t57_err = True, ""
    else:
        t57_ok, t57_err = _validate_t57_gate(
            t57_receipt,
            require_human_frozen_t57=require_human_frozen_t57,
        )
    if not t57_ok:
        return _failure(norm_req.episode_id, t57_err, "t57_validator_gate", bound_versions)

    try:
        draft = draft_generator(norm_req)
    except Exception as exc:
        return _failure(
            norm_req.episode_id,
            f"generator_error:{type(exc).__name__}",
            "narration_generation",
            bound_versions,
        )

    try:
        return _validate_and_build_episode_script(
            request=norm_req,
            draft=draft,
            claim_verifier=claim_verifier,
            generator_id=generator_id.strip(),
            validator_id=validator_id.strip(),
            t57_receipt=t57_receipt,
            bound_versions=bound_versions,
            max_context_tokens=max_context_tokens,
            max_verification_groups=max_verification_groups,
        )
    except Exception as exc:
        return _failure(
            norm_req.episode_id,
            f"validation_error:{type(exc).__name__}",
            "narration_validation",
            bound_versions,
        )


def _validate_and_build_episode_script(
    *,
    request: NarrationEpisodeRequest,
    draft: object,
    claim_verifier: ClaimVerifier,
    generator_id: str,
    validator_id: str,
    t57_receipt: T57EvaluationReceipt,
    bound_versions: tuple[tuple[str, str], ...],
    max_context_tokens: int | None,
    max_verification_groups: int | None,
) -> ValidatedEpisodeScript | NarrationGenerationFailure:
    ep_id = request.episode_id
    if not isinstance(draft, EpisodeNarrationDraft):
        return _failure(ep_id, "invalid_episode_narration_draft_type", "narration_validation", bound_versions)

    if not _is_valid_single_presenter(draft.presenter_name) or draft.presenter_name.strip() != request.presenter_name:
        return _failure(ep_id, "presenter_identity_mismatch_or_legacy_host", "host_validation", bound_versions)
    if not _is_valid_single_voice(draft.voice_id) or draft.voice_id.strip() != request.voice_id:
        return _failure(ep_id, "voice_id_mismatch", "host_validation", bound_versions)

    if type(draft.opening_note) is not str or type(draft.closing_note) is not str:
        return _failure(ep_id, "invalid_opening_or_closing_note_type", "narration_validation", bound_versions)
    all_episode_units = tuple(
        src.unit for plan in request.story_plans for src in plan.source_inputs
    )
    for note_name, note_val in (("opening_note", draft.opening_note), ("closing_note", draft.closing_note)):
        if note_val != "":
            note_err = _check_spoken_text(note_val, all_episode_units, note_name)
            if note_err:
                return _failure(ep_id, note_err, "narration_validation", bound_versions)

    if type(draft.stories) is not tuple or len(draft.stories) != len(request.story_plans):
        return _failure(ep_id, "story_count_mismatch", "story_association", bound_versions)

    unit_lookup: dict[tuple[str, str], SourceUnit] = {
        (u.article_id, u.version_id): u for u in all_episode_units
    }
    seen_segment_ids: set[str] = set()
    seen_spoken_texts: set[str] = set()
    seen_episode_claim_ids: set[str] = set()

    validated_segments: list[ValidatedNarrationSegment] = []
    validated_stories: list[ValidatedNarratedStory] = []
    chapters: list[StoryChapterBinding] = []

    for plan_idx, (plan, story_draft) in enumerate(zip(request.story_plans, draft.stories)):
        sid = plan.story_id
        if not isinstance(story_draft, NarrationStoryDraft):
            return _failure(ep_id, f"{sid}:invalid_story_draft_type", "story_validation", bound_versions)
        if type(story_draft.story_id) is not str or story_draft.story_id.strip() != sid:
            return _failure(ep_id, f"{sid}:story_id_mismatch", "story_association", bound_versions)
        if not _nonempty_safe_str(story_draft.chapter_title) or story_draft.chapter_title.strip() != plan.chapter_title:
            return _failure(ep_id, f"{sid}:chapter_title_mismatch", "story_association", bound_versions)
        if type(story_draft.segments) is not tuple or not story_draft.segments:
            return _failure(ep_id, f"{sid}:missing_story_segments", "story_validation", bound_versions)

        story_units = tuple(src.unit for src in plan.source_inputs)
        story_keys = {(u.article_id, u.version_id) for u in story_units}
        story_article_ids = {u.article_id for u in story_units}
        prior_units = (
            tuple(src.unit for src in request.story_plans[plan_idx - 1].source_inputs)
            if plan_idx > 0
            else ()
        )
        prior_article_ids = {u.article_id for u in prior_units}

        story_what_claims: list[ClaimUnit] = []
        story_why_claims: list[ClaimUnit] = []
        story_takeaway_claims: list[ClaimUnit] = []
        story_transition_claims: list[ClaimUnit] = []
        story_all_citations: list[CitationRef] = []
        story_caveats: list[str] = []
        extra_units_for_support: dict[tuple[str, str], SourceUnit] = dict(
            ((u.article_id, u.version_id), u) for u in story_units
        )

        seg_start_idx = len(validated_segments)

        for seg_idx, seg in enumerate(story_draft.segments):
            if not isinstance(seg, NarrationSegmentDraft):
                return _failure(ep_id, f"{sid}:seg_{seg_idx}:invalid_segment_type", "segment_validation", bound_versions)
            if not _nonempty_safe_str(seg.segment_id):
                return _failure(ep_id, f"{sid}:seg_{seg_idx}:invalid_segment_id", "segment_validation", bound_versions)
            seg_id = seg.segment_id.strip()
            if seg_id in seen_segment_ids:
                return _failure(ep_id, f"{sid}:duplicate_segment_id:{seg_id}", "segment_validation", bound_versions)
            seen_segment_ids.add(seg_id)

            if not _is_valid_single_presenter(seg.speaker_name) or seg.speaker_name.strip() != request.presenter_name:
                return _failure(ep_id, f"{sid}:{seg_id}:speaker_mismatch_or_legacy_host", "host_validation", bound_versions)

            spoken_err = _check_spoken_text(seg.spoken_text, story_units, f"{sid}:{seg_id}")
            if spoken_err:
                return _failure(ep_id, spoken_err, "segment_validation", bound_versions)
            spoken_clean = seg.spoken_text.strip()
            normalized_spoken = " ".join(spoken_clean.lower().split())
            if normalized_spoken in seen_spoken_texts:
                return _failure(ep_id, f"{sid}:{seg_id}:duplicate_or_filler_padding_rejected", "segment_validation", bound_versions)
            seen_spoken_texts.add(normalized_spoken)

            if type(seg.transition_mode) is not str or seg.transition_mode not in TRANSITION_MODES:
                return _failure(ep_id, f"{sid}:{seg_id}:invalid_transition_mode", "transition_validation", bound_versions)

            # Enforce story transition contract.
            if plan_idx == 0 and seg_idx == 0:
                if seg.transition_mode == "related_supported" or seg.transition_claim is not None:
                    return _failure(ep_id, f"{sid}:{seg_id}:first_segment_cannot_reference_prior_story", "transition_validation", bound_versions)
            elif seg_idx == 0:
                if plan.is_related_to_previous:
                    if seg.transition_mode != "related_supported":
                        return _failure(ep_id, f"{sid}:{seg_id}:related_story_requires_related_supported_transition", "transition_validation", bound_versions)
                    if not isinstance(seg.transition_claim, ClaimUnit):
                        return _failure(ep_id, f"{sid}:{seg_id}:related_transition_requires_claim", "transition_validation", bound_versions)
                    if seg.transition_claim.cross_article_relation is not True:
                        return _failure(ep_id, f"{sid}:{seg_id}:related_transition_requires_cross_article_relation", "transition_validation", bound_versions)
                else:
                    if seg.transition_mode != "unrelated_neutral" or seg.transition_claim is not None:
                        return _failure(ep_id, f"{sid}:{seg_id}:unrelated_story_requires_neutral_transition_without_link", "transition_validation", bound_versions)
            else:
                if seg.transition_mode == "opening":
                    return _failure(ep_id, f"{sid}:{seg_id}:opening_transition_only_allowed_first", "transition_validation", bound_versions)
                if seg.transition_mode == "related_supported":
                    if len(story_article_ids) < 2 or not isinstance(seg.transition_claim, ClaimUnit) or seg.transition_claim.cross_article_relation is not True:
                        return _failure(ep_id, f"{sid}:{seg_id}:within_story_related_transition_invalid", "transition_validation", bound_versions)
                elif seg.transition_claim is not None:
                    return _failure(ep_id, f"{sid}:{seg_id}:neutral_transition_forbids_transition_claim", "transition_validation", bound_versions)

            for label, container in (
                (f"{sid}:{seg_id}:what_happened", seg.what_happened_claims),
                (f"{sid}:{seg_id}:why_interesting", seg.why_interesting_claims),
                (f"{sid}:{seg_id}:key_takeaways", seg.key_takeaway_claims),
            ):
                err = _check_claim_container(container, story_keys, story_units, label)
                if err:
                    return _failure(ep_id, err, "grounding_validation", bound_versions)

            seg_primary_claims = (
                seg.what_happened_claims + seg.why_interesting_claims + seg.key_takeaway_claims
            )
            if not seg_primary_claims:
                return _failure(ep_id, f"{sid}:{seg_id}:segment_has_no_grounded_claims", "grounding_validation", bound_versions)

            seg_all_claims: list[ClaimUnit] = list(seg_primary_claims)
            if seg.transition_claim is not None:
                tc = seg.transition_claim
                if not _nonempty_safe_str(tc.claim_id) or not _nonempty_safe_str(tc.claim_text):
                    return _failure(ep_id, f"{sid}:{seg_id}:invalid_transition_claim", "transition_validation", bound_versions)
                if type(tc.citations) is not tuple or len(tc.citations) < 2:
                    return _failure(ep_id, f"{sid}:{seg_id}:transition_claim_requires_multiple_citations", "transition_validation", bound_versions)
                tc_units: list[SourceUnit] = []
                tc_art_ids: set[str] = set()
                for ref in tc.citations:
                    if not isinstance(ref, CitationRef):
                        return _failure(ep_id, f"{sid}:{seg_id}:invalid_transition_citation_ref", "transition_validation", bound_versions)
                    u = unit_lookup.get((ref.article_id, ref.version_id))
                    if u is None:
                        return _failure(ep_id, f"{sid}:{seg_id}:foreign_transition_citation", "transition_validation", bound_versions)
                    if seg_idx == 0 and plan.is_related_to_previous:
                        if ref.article_id not in story_article_ids and ref.article_id not in prior_article_ids:
                            return _failure(ep_id, f"{sid}:{seg_id}:transition_citation_outside_related_stories", "transition_validation", bound_versions)
                    elif ref.article_id not in story_article_ids:
                        return _failure(ep_id, f"{sid}:{seg_id}:within_story_transition_citation_foreign", "transition_validation", bound_versions)
                    extra_units_for_support[(u.article_id, u.version_id)] = u
                    tc_units.append(u)
                    tc_art_ids.add(ref.article_id)
                if seg_idx == 0 and plan.is_related_to_previous:
                    if not (tc_art_ids & story_article_ids) or not (tc_art_ids & prior_article_ids):
                        return _failure(ep_id, f"{sid}:{seg_id}:related_transition_must_cite_both_stories", "transition_validation", bound_versions)
                    if plan.relationship_article_ids and not (set(plan.relationship_article_ids) <= tc_art_ids):
                        return _failure(ep_id, f"{sid}:{seg_id}:related_transition_missing_planned_article", "transition_validation", bound_versions)
                elif len(tc_art_ids) < 2:
                    return _failure(ep_id, f"{sid}:{seg_id}:transition_must_cite_multiple_articles", "transition_validation", bound_versions)
                for u in tc_units:
                    scope_err = _check_scope_fidelity(u, tc.claim_text, f"{sid}:{seg_id}:transition")
                    if scope_err:
                        return _failure(ep_id, scope_err, "grounding_validation", bound_versions)
                story_transition_claims.append(tc)
                seg_all_claims.append(tc)

            if type(seg.caveats) is not tuple:
                return _failure(ep_id, f"{sid}:{seg_id}:invalid_caveats_container", "grounding_validation", bound_versions)
            seg_caveats_clean: list[str] = []
            for cav in seg.caveats:
                cav_err = _check_spoken_text(cav, story_units, f"{sid}:{seg_id}:caveat")
                if cav_err:
                    return _failure(ep_id, cav_err, "grounding_validation", bound_versions)
                cav_s = cav.strip()
                seg_caveats_clean.append(cav_s)
                if cav_s not in story_caveats:
                    story_caveats.append(cav_s)
            if any(c.caveat_block_ids for c in seg_all_claims) and not seg_caveats_clean:
                return _failure(ep_id, f"{sid}:{seg_id}:missing_caveat_text_beside_claim", "grounding_validation", bound_versions)

            for c in seg_all_claims:
                if c.claim_id in seen_episode_claim_ids:
                    return _failure(ep_id, f"{sid}:{seg_id}:duplicate_claim_id:{c.claim_id}", "grounding_validation", bound_versions)
                seen_episode_claim_ids.add(c.claim_id)

            story_what_claims.extend(seg.what_happened_claims)
            story_why_claims.extend(seg.why_interesting_claims)
            story_takeaway_claims.extend(seg.key_takeaway_claims)

            seg_citations: list[CitationRef] = []
            for c in seg_all_claims:
                for ref in c.citations:
                    if ref not in seg_citations:
                        seg_citations.append(ref)
                    if ref not in story_all_citations:
                        story_all_citations.append(ref)

            wc = len(spoken_clean.split())
            est_sec = round((wc / request.words_per_minute) * 60.0, 3)
            validated_segments.append(
                ValidatedNarrationSegment(
                    segment_index=len(validated_segments),
                    segment_id=seg_id,
                    story_id=sid,
                    chapter_title=plan.chapter_title,
                    presenter_name=request.presenter_name,
                    voice_id=request.voice_id,
                    spoken_text=spoken_clean,
                    word_count=wc,
                    estimated_duration_seconds=est_sec,
                    transition_mode=seg.transition_mode,
                    claim_ids=tuple(c.claim_id for c in seg_all_claims),
                    citations=tuple(seg_citations),
                    caveats=tuple(seg_caveats_clean),
                )
            )

        if type(story_draft.interpretation_claims) is not tuple or type(story_draft.uncertainty_claims) is not tuple:
            return _failure(ep_id, f"{sid}:invalid_explanation_claims_container", "grounding_validation", bound_versions)
        support_keys = set(extra_units_for_support.keys())
        support_units = tuple(
            extra_units_for_support[k] for k in sorted(support_keys)
        )
        err = _check_claim_container(
            story_draft.interpretation_claims, support_keys, support_units, f"{sid}:interpretation"
        )
        if err:
            return _failure(ep_id, err, "grounding_validation", bound_versions)
        err = _check_claim_container(
            story_draft.uncertainty_claims, support_keys, support_units, f"{sid}:uncertainty"
        )
        if err:
            return _failure(ep_id, err, "grounding_validation", bound_versions)

        for c in story_draft.interpretation_claims + story_draft.uncertainty_claims:
            if c.claim_id in seen_episode_claim_ids:
                return _failure(ep_id, f"{sid}:duplicate_claim_id:{c.claim_id}", "grounding_validation", bound_versions)
            seen_episode_claim_ids.add(c.claim_id)

        if not story_what_claims:
            return _failure(ep_id, f"{sid}:missing_what_happened_content", "content_completeness", bound_versions)
        if not story_why_claims:
            return _failure(ep_id, f"{sid}:missing_why_interesting_content", "content_completeness", bound_versions)
        if not story_takeaway_claims:
            return _failure(ep_id, f"{sid}:missing_key_takeaways_content", "content_completeness", bound_versions)

        # Every supporting article in a story join must be cited (025.03, 039.01-039.03).
        story_non_transition_claims = tuple(story_what_claims + story_why_claims + story_takeaway_claims)
        cited_story_keys = {
            (ref.article_id, ref.version_id)
            for c in story_non_transition_claims
            for ref in c.citations
        }
        if cited_story_keys != story_keys:
            return _failure(ep_id, f"{sid}:uncited_story_supporting_article", "story_association", bound_versions)

        all_story_claims = story_non_transition_claims + tuple(story_transition_claims)
        output_sentences = tuple(c.claim_text.strip() for c in all_story_claims)
        support_map = validate_grounded_claims(
            support_units,
            all_story_claims,
            output_sentences,
            claim_verifier,
            interpretation_claims=story_draft.interpretation_claims,
            uncertainty_claims=story_draft.uncertainty_claims,
            max_context_tokens=max_context_tokens,
            max_verification_groups=max_verification_groups,
        )
        if not support_map.valid or support_map.withheld or support_map.explanation is None:
            reasons = ",".join(support_map.failure_reasons) or "validation_withheld"
            return _failure(ep_id, f"{sid}:support_validation_failed:{reasons}", "support_validation", bound_versions)

        seg_end_idx = len(validated_segments)
        seg_range = (seg_start_idx, seg_end_idx)
        sorted_story_keys = tuple(sorted(story_keys))
        pub_urls = tuple(dict.fromkeys(src.unit.publication.source_url for src in plan.source_inputs))

        chapters.append(
            StoryChapterBinding(
                story_id=sid,
                primary_domain=plan.primary_domain,
                chapter_title=plan.chapter_title,
                segment_range=seg_range,
                cited_versions=sorted_story_keys,
                citations=tuple(story_all_citations),
                publisher_urls=pub_urls,
                measured_start_seconds=None,
            )
        )
        validated_stories.append(
            ValidatedNarratedStory(
                story_id=sid,
                primary_domain=plan.primary_domain,
                chapter_title=plan.chapter_title,
                what_happened=tuple(c.claim_text.strip() for c in story_what_claims),
                why_interesting=tuple(c.claim_text.strip() for c in story_why_claims),
                key_takeaways=tuple(c.claim_text.strip() for c in story_takeaway_claims),
                cited_versions=sorted_story_keys,
                citations=tuple(story_all_citations),
                caveats=tuple(story_caveats),
                support_map=support_map,
                segment_range=seg_range,
            )
        )

    segments_tuple = tuple(validated_segments)
    stories_tuple = tuple(validated_stories)
    chapters_tuple = tuple(chapters)
    total_words = sum(s.word_count for s in segments_tuple)
    estimated_duration_seconds = round((total_words / request.words_per_minute) * 60.0, 3)
    duration_class, variance_note = _classify_duration(estimated_duration_seconds)

    script_digest = _compute_script_digest(
        episode_id=ep_id,
        presenter_name=request.presenter_name,
        voice_id=request.voice_id,
        segments=segments_tuple,
        chapters=chapters_tuple,
        total_words=total_words,
        estimated_duration_seconds=estimated_duration_seconds,
        duration_classification=duration_class,
    )

    story_joins = tuple(
        (st.story_id, st.cited_versions) for st in stories_tuple
    )
    support_map_digests = tuple(
        (st.story_id, st.support_map.support_map_digest) for st in stories_tuple
    )
    recipe_draft = NarrationRecipe(
        schema_version=NARRATION_SCHEMA_VERSION,
        episode_id=ep_id,
        presenter_name=request.presenter_name,
        voice_id=request.voice_id,
        generator_id=generator_id,
        validator_id=validator_id,
        t57_receipt_digest=t57_receipt.receipt_digest if t57_receipt is not None else "homelab-unreceipted",
        bound_unit_versions=bound_versions,
        story_joins=story_joins,
        support_map_digests=support_map_digests,
        script_digest=script_digest,
        recipe_digest="",
    )
    recipe = replace(recipe_draft, recipe_digest=_compute_narration_recipe_digest(recipe_draft))

    cue_contract = CueAlignmentContract(
        schema_version=NARRATION_SCHEMA_VERSION,
        episode_id=ep_id,
        script_digest=script_digest,
        recipe_digest=recipe.recipe_digest,
        status="unmeasured_pending_audio",
        seeks_enabled=False,
        chapters=chapters_tuple,
        measured_total_duration_seconds=None,
        timing_source="pending_tp21_measured_audio",
        unestablished_reason="awaiting_tp21_measured_audio",
    )

    return ValidatedEpisodeScript(
        schema_version=NARRATION_SCHEMA_VERSION,
        status="available",
        episode_id=ep_id,
        presenter_name=request.presenter_name,
        voice_id=request.voice_id,
        segments=segments_tuple,
        stories=stories_tuple,
        chapters=chapters_tuple,
        total_words=total_words,
        estimated_duration_seconds=estimated_duration_seconds,
        duration_classification=duration_class,
        duration_variance_note=variance_note,
        script_digest=script_digest,
        recipe=recipe,
        cue_contract=cue_contract,
    )


def _verify_validated_episode_script_integrity(script: object) -> tuple[bool, str]:
    if not isinstance(script, ValidatedEpisodeScript):
        return False, "invalid_episode_script_type"
    if type(script.schema_version) is not int or script.schema_version != NARRATION_SCHEMA_VERSION:
        return False, "invalid_narration_schema_version"
    if type(script.status) is not str or script.status != "available":
        return False, "invalid_script_status"
    if not _nonempty_safe_str(script.episode_id):
        return False, "invalid_episode_id"
    if not _is_valid_single_presenter(script.presenter_name):
        return False, "invalid_single_presenter_identity"
    if not _is_valid_single_voice(script.voice_id):
        return False, "invalid_single_voice_id"
    if type(script.segments) is not tuple or not script.segments:
        return False, "missing_script_segments"
    if type(script.stories) is not tuple or not script.stories:
        return False, "missing_script_stories"
    if type(script.chapters) is not tuple or len(script.chapters) != len(script.stories):
        return False, "chapter_story_count_mismatch"
    if type(script.total_words) is not int or script.total_words <= 0:
        return False, "invalid_total_words"
    if (
        type(script.estimated_duration_seconds) not in (int, float)
        or type(script.estimated_duration_seconds) is bool
        or not math.isfinite(script.estimated_duration_seconds)
        or script.estimated_duration_seconds <= 0.0
    ):
        return False, "invalid_estimated_duration"
    if type(script.duration_classification) is not str or script.duration_classification not in DURATION_CLASSIFICATIONS:
        return False, "invalid_duration_classification"
    expected_class, _ = _classify_duration(float(script.estimated_duration_seconds))
    if script.duration_classification != expected_class:
        return False, "duration_classification_mismatch"
    if script.duration_classification == "grounded_over_target":
        if not _nonempty_safe_str(script.duration_variance_note):
            return False, "missing_duration_variance_note"
    elif script.duration_variance_note is not None:
        return False, "unexpected_duration_variance_note"

    computed_words = 0
    seen_seg_ids: set[str] = set()
    for idx, seg in enumerate(script.segments):
        if not isinstance(seg, ValidatedNarrationSegment):
            return False, "invalid_segment_type"
        if type(seg.segment_index) is not int or seg.segment_index != idx:
            return False, "noncontiguous_segment_index"
        if not _nonempty_safe_str(seg.segment_id) or seg.segment_id in seen_seg_ids:
            return False, "invalid_or_duplicate_segment_id"
        seen_seg_ids.add(seg.segment_id)
        if not _is_valid_single_presenter(seg.presenter_name) or seg.presenter_name != script.presenter_name:
            return False, "segment_presenter_mismatch_or_legacy_host"
        if not _is_valid_single_voice(seg.voice_id) or seg.voice_id != script.voice_id:
            return False, "segment_voice_mismatch"
        if not _nonempty_safe_str(seg.spoken_text) or _FORBIDDEN_SPOKEN_LABEL_RE.search(seg.spoken_text):
            return False, "invalid_or_legacy_spoken_text"
        if _SPOKEN_HOST_PREFIX_RE.search(seg.spoken_text) or _FILLER_PADDING_RE.search(seg.spoken_text):
            return False, "forbidden_spoken_content"
        if type(seg.word_count) is not int or seg.word_count != len(seg.spoken_text.split()):
            return False, "segment_word_count_mismatch"
        if (
            type(seg.estimated_duration_seconds) not in (int, float)
            or type(seg.estimated_duration_seconds) is bool
            or not math.isfinite(seg.estimated_duration_seconds)
            or seg.estimated_duration_seconds <= 0.0
        ):
            return False, "segment_duration_invalid"
        if type(seg.transition_mode) is not str or seg.transition_mode not in TRANSITION_MODES:
            return False, "segment_transition_mode_invalid"
        computed_words += seg.word_count

    if computed_words != script.total_words:
        return False, "total_words_mismatch"

    expected_seg_cursor = 0
    union_versions: set[tuple[str, str]] = set()
    seen_story_ids: set[str] = set()
    for st, ch in zip(script.stories, script.chapters):
        if not isinstance(st, ValidatedNarratedStory) or not isinstance(ch, StoryChapterBinding):
            return False, "invalid_story_or_chapter_type"
        if not _nonempty_safe_str(st.story_id) or st.story_id in seen_story_ids:
            return False, "invalid_or_duplicate_story_id"
        seen_story_ids.add(st.story_id)
        if st.story_id != ch.story_id or st.primary_domain != ch.primary_domain or st.chapter_title != ch.chapter_title:
            return False, "story_chapter_identity_mismatch"
        if type(st.primary_domain) is not str or st.primary_domain not in ALLOWED_PRIMARY_DOMAINS:
            return False, "invalid_story_primary_domain"
        if not _nonempty_safe_str(st.chapter_title):
            return False, "invalid_chapter_title"
        if (
            type(ch.segment_range) is not tuple
            or len(ch.segment_range) != 2
            or type(ch.segment_range[0]) is not int
            or type(ch.segment_range[1]) is not int
            or ch.segment_range[0] != expected_seg_cursor
            or ch.segment_range[1] <= ch.segment_range[0]
            or ch.segment_range[1] > len(script.segments)
            or st.segment_range != ch.segment_range
        ):
            return False, "noncontiguous_chapter_segment_range"
        for seg in script.segments[ch.segment_range[0]:ch.segment_range[1]]:
            if seg.story_id != ch.story_id or seg.chapter_title != ch.chapter_title:
                return False, "segment_chapter_binding_mismatch"
        expected_seg_cursor = ch.segment_range[1]

        if type(st.cited_versions) is not tuple or not st.cited_versions or st.cited_versions != ch.cited_versions:
            return False, "story_chapter_cited_versions_mismatch"
        if tuple(sorted(set(st.cited_versions))) != st.cited_versions:
            return False, "unsorted_or_duplicate_cited_versions"
        for pair in st.cited_versions:
            if (
                type(pair) is not tuple
                or len(pair) != 2
                or not _nonempty_safe_str(pair[0])
                or not _nonempty_safe_str(pair[1])
            ):
                return False, "invalid_cited_version_pair"
            union_versions.add(pair)

        sm = st.support_map
        if (
            not isinstance(sm, ValidatedSupportMap)
            or sm.valid is not True
            or sm.withheld is not False
            or sm.explanation is None
            or not _nonempty_safe_str(sm.support_map_digest)
            or sm.support_map_digest != _compute_support_map_digest(sm)
        ):
            return False, "unvalidated_or_tampered_story_support_map"
        if not set(st.cited_versions) <= set(sm.bound_unit_versions):
            return False, "story_support_map_missing_cited_versions"
        if (
            type(st.what_happened) is not tuple
            or not st.what_happened
            or type(st.why_interesting) is not tuple
            or not st.why_interesting
            or type(st.key_takeaways) is not tuple
            or not st.key_takeaways
        ):
            return False, "story_missing_required_narrative_sections"
        sm_claim_texts = {c.claim_text.strip() for c in sm.claims}
        if not set(st.what_happened + st.why_interesting + st.key_takeaways) <= sm_claim_texts:
            return False, "story_narrative_claims_not_in_support_map"
        if st.citations != ch.citations or not ch.citations:
            return False, "story_chapter_citations_mismatch"

    if expected_seg_cursor != len(script.segments):
        return False, "unassigned_segments_outside_chapters"

    expected_script_digest = _compute_script_digest(
        episode_id=script.episode_id,
        presenter_name=script.presenter_name,
        voice_id=script.voice_id,
        segments=script.segments,
        chapters=script.chapters,
        total_words=script.total_words,
        estimated_duration_seconds=script.estimated_duration_seconds,
        duration_classification=script.duration_classification,
    )
    if not _nonempty_safe_str(script.script_digest) or script.script_digest != expected_script_digest:
        return False, "script_digest_mismatch"

    recipe = script.recipe
    if not isinstance(recipe, NarrationRecipe):
        return False, "missing_narration_recipe"
    if type(recipe.schema_version) is not int or recipe.schema_version != NARRATION_SCHEMA_VERSION:
        return False, "invalid_narration_recipe_schema"
    if (
        recipe.episode_id != script.episode_id
        or recipe.presenter_name != script.presenter_name
        or recipe.voice_id != script.voice_id
        or recipe.script_digest != script.script_digest
        or not _nonempty_safe_str(recipe.generator_id)
        or not _nonempty_safe_str(recipe.validator_id)
        or not _nonempty_safe_str(recipe.t57_receipt_digest)
    ):
        return False, "narration_recipe_identity_mismatch"
    if recipe.bound_unit_versions != tuple(sorted(union_versions)):
        return False, "narration_recipe_bound_versions_mismatch"
    expected_joins = tuple((st.story_id, st.cited_versions) for st in script.stories)
    if recipe.story_joins != expected_joins:
        return False, "narration_recipe_story_joins_mismatch"
    expected_sm_digests = tuple((st.story_id, st.support_map.support_map_digest) for st in script.stories)
    if recipe.support_map_digests != expected_sm_digests:
        return False, "narration_recipe_support_map_digests_mismatch"
    if not _nonempty_safe_str(recipe.recipe_digest) or recipe.recipe_digest != _compute_narration_recipe_digest(recipe):
        return False, "narration_recipe_digest_mismatch"

    cue = script.cue_contract
    if not isinstance(cue, CueAlignmentContract):
        return False, "missing_cue_alignment_contract"
    if type(cue.schema_version) is not int or cue.schema_version != NARRATION_SCHEMA_VERSION:
        return False, "invalid_cue_contract_schema"
    if (
        cue.episode_id != script.episode_id
        or cue.script_digest != script.script_digest
        or cue.recipe_digest != recipe.recipe_digest
        or type(cue.status) is not str
        or cue.status not in CUE_ALIGNMENT_STATUSES
        or type(cue.seeks_enabled) is not bool
        or type(cue.chapters) is not tuple
        or len(cue.chapters) != len(script.chapters)
    ):
        return False, "cue_contract_binding_mismatch"
    if cue.status == "measured_aligned":
        if cue.seeks_enabled is not True:
            return False, "measured_aligned_requires_seeks_enabled"
        if (
            type(cue.measured_total_duration_seconds) not in (int, float)
            or type(cue.measured_total_duration_seconds) is bool
            or not math.isfinite(cue.measured_total_duration_seconds)
            or cue.measured_total_duration_seconds <= 0.0
        ):
            return False, "measured_aligned_invalid_total_duration"
        prev_onset: float | None = None
        for ch_ref, ch_cue in zip(script.chapters, cue.chapters):
            if not isinstance(ch_cue, StoryChapterBinding):
                return False, "invalid_cue_chapter_type"
            if (
                ch_cue.story_id != ch_ref.story_id
                or ch_cue.primary_domain != ch_ref.primary_domain
                or ch_cue.chapter_title != ch_ref.chapter_title
                or ch_cue.segment_range != ch_ref.segment_range
                or ch_cue.cited_versions != ch_ref.cited_versions
                or ch_cue.publisher_urls != ch_ref.publisher_urls
            ):
                return False, "cue_chapter_identity_mismatch"
            onset = ch_cue.measured_start_seconds
            if (
                type(onset) not in (int, float)
                or type(onset) is bool
                or not math.isfinite(onset)
                or onset < 0.0
                or onset >= cue.measured_total_duration_seconds
            ):
                return False, "cue_chapter_invalid_measured_start"
            if prev_onset is not None and onset <= prev_onset:
                return False, "cue_chapter_non_monotonic_start"
            prev_onset = float(onset)
    else:
        if cue.seeks_enabled is not False:
            return False, "unmeasured_cue_contract_cannot_enable_seeks"
        for ch_ref, ch_cue in zip(script.chapters, cue.chapters):
            if not isinstance(ch_cue, StoryChapterBinding):
                return False, "invalid_cue_chapter_type"
            if (
                ch_cue.story_id != ch_ref.story_id
                or ch_cue.primary_domain != ch_ref.primary_domain
                or ch_cue.chapter_title != ch_ref.chapter_title
                or ch_cue.segment_range != ch_ref.segment_range
                or ch_cue.cited_versions != ch_ref.cited_versions
                or ch_cue.publisher_urls != ch_ref.publisher_urls
                or ch_cue.measured_start_seconds is not None
            ):
                return False, "unmeasured_cue_chapter_mismatch"

    return True, ""


def validate_narration_recipe_compatibility(
    script: ValidatedEpisodeScript,
    *,
    expected_episode_id: str | None = None,
    expected_unit_versions: tuple[tuple[str, str], ...] | None = None,
    expected_story_joins: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] | None = None,
    expected_presenter_name: str | None = None,
    expected_voice_id: str | None = None,
    expected_script_digest: str | None = None,
) -> tuple[bool, str]:
    """Verify integrity and input/voice/script compatibility before audio reuse or synthesis."""
    try:
        ok, err = _verify_validated_episode_script_integrity(script)
        if not ok:
            return False, err

        if expected_episode_id is not None:
            if not _nonempty_safe_str(expected_episode_id) or expected_episode_id.strip() != script.episode_id:
                return False, "episode_id_mismatch"
        if expected_presenter_name is not None:
            if not _nonempty_safe_str(expected_presenter_name) or expected_presenter_name.strip() != script.presenter_name:
                return False, "presenter_name_mismatch"
        if expected_voice_id is not None:
            if not _nonempty_safe_str(expected_voice_id) or expected_voice_id.strip() != script.voice_id:
                return False, "voice_id_mismatch"
        if expected_script_digest is not None:
            if not _nonempty_safe_str(expected_script_digest) or expected_script_digest.strip() != script.script_digest:
                return False, "script_digest_mismatch"
        if expected_unit_versions is not None:
            if type(expected_unit_versions) is not tuple or any(
                type(p) is not tuple or len(p) != 2 or not _nonempty_safe_str(p[0]) or not _nonempty_safe_str(p[1])
                for p in expected_unit_versions
            ):
                return False, "invalid_expected_unit_versions"
            if tuple(sorted(set(expected_unit_versions))) != script.recipe.bound_unit_versions:
                return False, "unit_versions_mismatch"
        if expected_story_joins is not None:
            if type(expected_story_joins) is not tuple:
                return False, "invalid_expected_story_joins"
            if expected_story_joins != script.recipe.story_joins:
                return False, "story_joins_mismatch"
        return True, ""
    except Exception as exc:
        return False, f"compatibility_check_error:{type(exc).__name__}"


def _plain_audio_cue_contract(
    script: ValidatedEpisodeScript,
    measured_total_duration_seconds: float,
    reason: str,
) -> CueAlignmentContract:
    plain_chapters = tuple(
        replace(ch, measured_start_seconds=None) for ch in script.chapters
    )
    return CueAlignmentContract(
        schema_version=NARRATION_SCHEMA_VERSION,
        episode_id=script.episode_id,
        script_digest=script.script_digest,
        recipe_digest=script.recipe.recipe_digest,
        status="plain_audio_only",
        seeks_enabled=False,
        chapters=plain_chapters,
        measured_total_duration_seconds=measured_total_duration_seconds,
        timing_source="unestablished",
        unestablished_reason=reason,
    )


def attach_measured_audio_cues(
    script: ValidatedEpisodeScript,
    *,
    episode_id: str,
    script_digest: str,
    recipe_digest: str,
    voice_id: str,
    audio_validated: bool,
    measured_total_duration_seconds: float | None,
    chapter_onsets_seconds: dict[str, float] | tuple[tuple[str, float], ...] | None = None,
    timing_source: str = "measured_generated_audio",
    is_source_transcript_cue: bool = False,
) -> CueAlignmentContract | NarrationGenerationFailure:
    """Attach TP21 measured chapter onsets or fall back to plain_audio_only without invented seeks."""
    safe_ep_id = episode_id.strip() if _nonempty_safe_str(episode_id) else "unknown"
    try:
        if type(audio_validated) is not bool or type(is_source_transcript_cue) is not bool:
            return _failure(safe_ep_id, "invalid_audio_cue_boolean_flag", "audio_cue_binding")

        ok, err = validate_narration_recipe_compatibility(
            script,
            expected_episode_id=episode_id,
            expected_voice_id=voice_id,
            expected_script_digest=script_digest,
        )
        if not ok:
            return _failure(safe_ep_id, f"audio_recipe_or_identity_mismatch:{err}", "audio_cue_binding")
        if not _nonempty_safe_str(recipe_digest) or recipe_digest.strip() != script.recipe.recipe_digest:
            return _failure(
                script.episode_id,
                "audio_recipe_digest_mismatch",
                "audio_cue_binding",
                script.recipe.bound_unit_versions,
            )
        if audio_validated is not True:
            return _failure(
                script.episode_id,
                "audio_artifact_not_validated",
                "audio_validation",
                script.recipe.bound_unit_versions,
            )
        if (
            type(measured_total_duration_seconds) not in (int, float)
            or type(measured_total_duration_seconds) is bool
            or not math.isfinite(measured_total_duration_seconds)
            or measured_total_duration_seconds <= 0.0
        ):
            return _failure(
                script.episode_id,
                "invalid_measured_audio_duration",
                "audio_validation",
                script.recipe.bound_unit_versions,
            )
        total_dur = float(measured_total_duration_seconds)

        if is_source_transcript_cue or (
            isinstance(timing_source, str) and "transcript" in timing_source.lower()
        ):
            return _plain_audio_cue_contract(
                script,
                total_dur,
                "source_transcript_cues_forbidden_for_generated_audio",
            )
        if not _nonempty_safe_str(timing_source):
            return _plain_audio_cue_contract(script, total_dur, "invalid_timing_source")
        if chapter_onsets_seconds is None:
            return _plain_audio_cue_contract(script, total_dur, "chapter_onsets_not_provided")

        if isinstance(chapter_onsets_seconds, dict):
            onset_map = chapter_onsets_seconds
        elif isinstance(chapter_onsets_seconds, tuple):
            if any(type(p) is not tuple or len(p) != 2 for p in chapter_onsets_seconds):
                return _plain_audio_cue_contract(script, total_dur, "invalid_chapter_onset_tuple")
            onset_map = dict(chapter_onsets_seconds)
            if len(onset_map) != len(chapter_onsets_seconds):
                return _plain_audio_cue_contract(script, total_dur, "duplicate_chapter_onset_story_id")
        else:
            return _plain_audio_cue_contract(script, total_dur, "invalid_chapter_onsets_container")

        expected_story_ids = [ch.story_id for ch in script.chapters]
        if set(onset_map.keys()) != set(expected_story_ids):
            return _plain_audio_cue_contract(script, total_dur, "chapter_cue_story_set_mismatch")

        aligned_chapters: list[StoryChapterBinding] = []
        previous_onset: float | None = None
        for ch in script.chapters:
            raw_onset = onset_map[ch.story_id]
            if (
                type(raw_onset) not in (int, float)
                or type(raw_onset) is bool
                or not math.isfinite(raw_onset)
            ):
                return _plain_audio_cue_contract(script, total_dur, "non_numeric_or_nonfinite_chapter_onset")
            onset = float(raw_onset)
            if onset < 0.0 or onset >= total_dur:
                return _plain_audio_cue_contract(script, total_dur, "chapter_onset_out_of_audio_bounds")
            if previous_onset is not None and onset <= previous_onset:
                return _plain_audio_cue_contract(script, total_dur, "non_monotonic_chapter_onsets")
            previous_onset = onset
            aligned_chapters.append(replace(ch, measured_start_seconds=onset))

        return CueAlignmentContract(
            schema_version=NARRATION_SCHEMA_VERSION,
            episode_id=script.episode_id,
            script_digest=script.script_digest,
            recipe_digest=script.recipe.recipe_digest,
            status="measured_aligned",
            seeks_enabled=True,
            chapters=tuple(aligned_chapters),
            measured_total_duration_seconds=total_dur,
            timing_source=timing_source.strip(),
            unestablished_reason=None,
        )
    except Exception as exc:
        return _failure(safe_ep_id, f"cue_attachment_error:{type(exc).__name__}", "audio_cue_binding")


def reject_legacy_narration_payload(payload: object) -> tuple[bool, str]:
    """Fail-closed guard rejecting v1 dual-host/RSS-excerpt/one-article narration payloads."""
    try:
        if isinstance(payload, ValidatedEpisodeScript):
            return validate_narration_recipe_compatibility(payload)

        if isinstance(payload, NarrationGenerationFailure):
            reason = payload.failure_reason if _nonempty_safe_str(payload.failure_reason) else "unknown"
            return False, f"narration_unavailable:{reason}"

        if isinstance(payload, dict):
            keys = set(payload.keys())
            if keys & _FORBIDDEN_DOMAIN_AUDIO_KEYS:
                return False, "forbidden_domain_audio_payload"
            hosts = payload.get("hosts")
            if isinstance(hosts, str) and (_LEGACY_HOST_RE.search(hosts) or _MULTI_PRESENTER_RE.search(hosts)):
                return False, "legacy_dual_host_metadata_rejected"
            if payload.get("content_basis") in _LEGACY_CONTENT_BASES or payload.get("evidence_basis") in _LEGACY_CONTENT_BASES:
                return False, "legacy_rss_excerpt_script_rejected"
            if "story_manifest" in payload:
                return False, "legacy_v1_story_manifest_rejected"
            segments = payload.get("script_segments")
            if isinstance(segments, list):
                for seg in segments:
                    if isinstance(seg, dict):
                        speaker = seg.get("speaker")
                        text = seg.get("text")
                        if isinstance(speaker, str) and (_LEGACY_HOST_RE.search(speaker) or _MULTI_PRESENTER_RE.search(speaker)):
                            return False, "legacy_dual_host_segment_rejected"
                        if isinstance(text, str) and _FORBIDDEN_SPOKEN_LABEL_RE.search(text):
                            return False, "legacy_rss_excerpt_segment_rejected"
            if payload.get("schema_version") == 1:
                return False, "legacy_schema_v1_rejected"
            return False, "unstructured_dict_cannot_satisfy_grounded_narration"

        return False, "invalid_narration_payload_type"
    except Exception as exc:
        return False, f"legacy_guard_error:{type(exc).__name__}"
