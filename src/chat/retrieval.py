"""TP18 episode-bound evidence loading, follow-up resolution, and retrieval.

Implements Design C09 (intro + steps 2-4):
- Episode & SourceUnit version binding via committed StateStore + EvidenceStore
  (excludes non-members before ranking; never defaults to ep-142).
- Same-episode completed ChatTurn follow-up resolution (context only, never
  factual evidence; returns clarification_required on ambiguity).
- Locator-aware passage retrieval across all curated saved SourceUnit versions
  in the episode (including details omitted from podcast scripts), expanding
  adjacent blocks, qualifies relations, whole-article caveats, and typed
  source locators without live URL fetching or source-cue audio substitution.
"""

import math
import re
from typing import Callable

from src.chat.contracts import (
    CHAT_SCHEMA_VERSION,
    ChatTurn,
    EpisodeEvidenceLoadResult,
    ReferenceResolutionResult,
    RetrievalResult,
    RetrievedPassage,
)
from src.evidence_contracts import SourceBlock, SourceLocator, SourceUnit, validate_source_unit
from src.evidence_store import EvidenceUnavailable
from src.state_store import StoreIntegrityError


SemanticScorer = Callable[[str, str, SourceUnit, SourceBlock], float]

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}\Z")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
_ORDINAL_MAP = {
    "first": 0,
    "1st": 0,
    "second": 1,
    "2nd": 1,
    "third": 2,
    "3rd": 2,
    "fourth": 3,
    "4th": 3,
    "fifth": 4,
    "5th": 4,
    "last": -1,
}
_ORDINAL_RE = re.compile(
    r"\b(?:the\s+)?(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|last)\s+"
    r"(?:article|story|paper|source|report|item)\b",
    re.IGNORECASE,
)
_FORMER_LATTER_RE = re.compile(r"\bthe\s+(former|latter)\b", re.IGNORECASE)
_DEMONSTRATIVE_NOUN_RE = re.compile(
    r"\b(?:that|this|those|these)\s+"
    r"(model|article|paper|story|source|repo|repository|discussion|thread|"
    r"transcript|system|architecture|approach|method|tool|framework|benchmark|"
    r"protocol|feature|release|issue|vulnerability|patch|one)\b",
    re.IGNORECASE,
)
_SINGULAR_PRONOUN_RE = re.compile(r"\b(?:it|its)\b", re.IGNORECASE)
_PLURAL_PRONOUN_RE = re.compile(r"\b(?:they|them|their|those|these)\b", re.IGNORECASE)
_ANAPHORIC_THAT_RE = re.compile(
    r"(?:\b(?:how|what|why|when|where|can|does|did|is|was|will|would|could|"
    r"compare|explain|about|with|for|from|in|on|to)\s+that\b|"
    r"\bthat\s+(?:compare|compares|work|works|mean|means|scale|scales|"
    r"affect|affects|differ|differs)\b)",
    re.IGNORECASE,
)
_BOTH_OR_COMPARE_RE = re.compile(r"\b(?:both|compare|between)\b", re.IGNORECASE)
_STOPWORDS = frozenset({
    "a", "about", "an", "and", "are", "as", "at", "be", "by", "can", "compare",
    "could", "describe", "did", "do", "does", "explain", "for", "from", "how",
    "in", "is", "it", "its", "me", "of", "on", "or", "say", "says", "tell",
    "that", "the", "their", "them", "these", "they", "this", "those", "to",
    "was", "were", "what", "when", "where", "which", "who", "why", "will",
    "with", "would", "you", "use", "used", "using",
})
_OVERVIEW_WORDS = frozenset({
    "overview", "summary", "summarize", "summarise", "articles", "topics",
    "episode", "highlights", "covered",
})
_CONTEXT_TAG_RE = re.compile(r"\[context:[^\]]*\]", re.IGNORECASE)


def _safe_str(value: object) -> str | None:
    if type(value) is not str or "\x00" in value:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _preserve_question(question: object) -> str:
    if type(question) is str and "\x00" not in question:
        return question.strip()
    return ""


def _valid_episode_id(episode_id: object) -> str | None:
    cleaned = _safe_str(episode_id)
    if cleaned is None or cleaned.lower() == "unknown" or not _ID_RE.fullmatch(cleaned):
        return None
    return cleaned


def _extract_candidate_unit(item: object) -> tuple[str | None, SourceUnit | None]:
    if isinstance(item, SourceUnit):
        return None, item
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], SourceUnit):
        ep = item[0] if type(item[0]) is str else None
        return ep, item[1]
    return None, None


def load_episode_evidence_units(
    state_store: object,
    evidence_store: object,
    episode_id: object,
    *,
    question: object = "",
    candidate_units: tuple | list = (),
) -> EpisodeEvidenceLoadResult:
    """Load all committed SourceUnit versions bound to an explicit episode_id.

    Never defaults a missing/unknown episode_id to ep-142 or substitutes another
    episode. Excludes unselected/other-episode candidates before ranking and
    returns status='grounding_unavailable' when evidence is absent or corrupt.
    """
    preserved_q = _preserve_question(question)
    ep_id = _valid_episode_id(episode_id)
    if ep_id is None:
        return EpisodeEvidenceLoadResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="grounding_unavailable",
            episode_id=None,
            preserved_question=preserved_q,
            units=(),
            unit_versions=(),
            excluded_nonmember_count=0,
            reason="missing_or_invalid_episode_id",
        )

    if (
        state_store is None
        or evidence_store is None
        or not callable(getattr(state_store, "episode", None))
        or not callable(getattr(evidence_store, "read", None))
    ):
        return EpisodeEvidenceLoadResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="grounding_unavailable",
            episode_id=ep_id,
            preserved_question=preserved_q,
            units=(),
            unit_versions=(),
            excluded_nonmember_count=0,
            reason="evidence_store_unavailable",
        )

    try:
        ep_record = state_store.episode(ep_id)
    except (StoreIntegrityError, ValueError, TypeError, OSError, AttributeError):
        return EpisodeEvidenceLoadResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="grounding_unavailable",
            episode_id=ep_id,
            preserved_question=preserved_q,
            units=(),
            unit_versions=(),
            excluded_nonmember_count=0,
            reason="episode_state_corrupt_or_unavailable",
        )

    if not isinstance(ep_record, dict):
        return EpisodeEvidenceLoadResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="grounding_unavailable",
            episode_id=ep_id,
            preserved_question=preserved_q,
            units=(),
            unit_versions=(),
            excluded_nonmember_count=0,
            reason="episode_not_found",
        )

    artifacts = ep_record.get("artifacts")
    if not isinstance(artifacts, list) or any(type(a) is not str for a in artifacts):
        return EpisodeEvidenceLoadResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="grounding_unavailable",
            episode_id=ep_id,
            preserved_question=preserved_q,
            units=(),
            unit_versions=(),
            excluded_nonmember_count=0,
            reason="invalid_episode_artifact_index",
        )

    source_unit_versions = [
        aid[len("source-unit:"):]
        for aid in artifacts
        if aid.startswith("source-unit:") and aid[len("source-unit:"):]
    ]
    if not source_unit_versions:
        return EpisodeEvidenceLoadResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="grounding_unavailable",
            episode_id=ep_id,
            preserved_question=preserved_q,
            units=(),
            unit_versions=(),
            excluded_nonmember_count=0,
            reason="no_complete_source_units_bound",
        )

    loaded_units: list[SourceUnit] = []
    seen_keys: set[tuple[str, str]] = set()
    for version_id in source_unit_versions:
        try:
            unit = evidence_store.read(version_id)
            validated = validate_source_unit(unit)
        except (EvidenceUnavailable, StoreIntegrityError, ValueError, TypeError, OSError, AttributeError):
            return EpisodeEvidenceLoadResult(
                schema_version=CHAT_SCHEMA_VERSION,
                status="grounding_unavailable",
                episode_id=ep_id,
                preserved_question=preserved_q,
                units=(),
                unit_versions=(),
                excluded_nonmember_count=0,
                reason="corrupt_or_unavailable_source_unit",
            )
        if validated.version_id != version_id:
            return EpisodeEvidenceLoadResult(
                schema_version=CHAT_SCHEMA_VERSION,
                status="grounding_unavailable",
                episode_id=ep_id,
                preserved_question=preserved_q,
                units=(),
                unit_versions=(),
                excluded_nonmember_count=0,
                reason="source_unit_version_mismatch",
            )
        key = (validated.article_id, validated.version_id)
        if key not in seen_keys:
            seen_keys.add(key)
            loaded_units.append(validated)

    excluded_count = 0
    if isinstance(candidate_units, (tuple, list)):
        for item in candidate_units:
            cand_ep, cand_unit = _extract_candidate_unit(item)
            if cand_unit is None:
                excluded_count += 1
                continue
            key = (cand_unit.article_id, cand_unit.version_id)
            if (cand_ep is not None and cand_ep != ep_id) or key not in seen_keys:
                excluded_count += 1

    return EpisodeEvidenceLoadResult(
        schema_version=CHAT_SCHEMA_VERSION,
        status="loaded",
        episode_id=ep_id,
        preserved_question=preserved_q,
        units=tuple(loaded_units),
        unit_versions=tuple((u.article_id, u.version_id) for u in loaded_units),
        excluded_nonmember_count=excluded_count,
        reason="ok",
    )


def _is_valid_same_episode_completed_turn(turn: object, episode_id: str) -> bool:
    if not isinstance(turn, ChatTurn):
        return False
    if type(turn.completed) is not bool or turn.completed is not True:
        return False
    if type(turn.turn_index) is not int or turn.turn_index < 0:
        return False
    if _safe_str(turn.turn_id) is None or _safe_str(turn.episode_id) != episode_id:
        return False
    if _safe_str(turn.question) is None or _safe_str(turn.answer) is None:
        return False
    if type(turn.cited_article_ids) is not tuple or any(_safe_str(a) is None for a in turn.cited_article_ids):
        return False
    if type(turn.cited_version_ids) is not tuple or any(_safe_str(v) is None for v in turn.cited_version_ids):
        return False
    if type(turn.topic_labels) is not tuple or any(_safe_str(t) is None for t in turn.topic_labels):
        return False
    return True


def _clarification_result(
    episode_id: str,
    question: str,
    candidates: tuple[str, ...],
    prompt: str,
) -> ReferenceResolutionResult:
    return ReferenceResolutionResult(
        schema_version=CHAT_SCHEMA_VERSION,
        status="clarification_required",
        episode_id=episode_id,
        original_question=question,
        resolved_query=question,
        referenced_article_ids=(),
        referenced_turn_ids=(),
        ambiguous_candidates=candidates,
        clarification_prompt=prompt,
        history_is_evidence=False,
    )


def resolve_followup_references(
    question: object,
    episode_id: object,
    completed_history: tuple[ChatTurn, ...] | list[ChatTurn] = (),
) -> ReferenceResolutionResult:
    """Resolve follow-up references using only completed ChatTurns in the same episode.

    History and user assertions remain conversational context only
    (history_is_evidence=False), never factual evidence. Returns
    clarification_required when an anaphoric or ordinal reference is ambiguous.
    """
    ep_id = _valid_episode_id(episode_id) or ""
    cleaned_q = _preserve_question(question)
    if not ep_id or not cleaned_q:
        return _clarification_result(
            ep_id,
            cleaned_q,
            (),
            "Please provide a valid episode_id and question.",
        )

    turns_with_pos: list[tuple[int, int, ChatTurn]] = []
    if isinstance(completed_history, (tuple, list)):
        for idx, item in enumerate(completed_history):
            if _is_valid_same_episode_completed_turn(item, ep_id):
                turns_with_pos.append((item.turn_index, idx, item))
    turns_with_pos.sort(key=lambda row: (row[0], row[1]))
    same_ep_turns = [row[2] for row in turns_with_pos]

    ordered_articles: list[str] = []
    article_to_turns: dict[str, list[ChatTurn]] = {}
    for turn in same_ep_turns:
        for aid in turn.cited_article_ids:
            if aid not in ordered_articles:
                ordered_articles.append(aid)
            article_to_turns.setdefault(aid, []).append(turn)

    # 1. Explicit ordinal references ("the second article", "first paper", "last source")
    ordinal_match = _ORDINAL_RE.search(cleaned_q)
    if ordinal_match:
        token = ordinal_match.group(1).lower()
        index = _ORDINAL_MAP[token]
        if not ordered_articles or (index >= 0 and index >= len(ordered_articles)):
            return _clarification_result(
                ep_id,
                cleaned_q,
                tuple(ordered_articles),
                f"Cannot resolve '{ordinal_match.group(0)}' from {len(ordered_articles)} prior article(s) in {ep_id}. Please name the article.",
            )
        target_aid = ordered_articles[index]
        ref_turns = tuple(dict.fromkeys(t.turn_id for t in article_to_turns.get(target_aid, ())))
        topics = tuple(
            dict.fromkeys(
                lbl
                for t in article_to_turns.get(target_aid, ())
                for lbl in t.topic_labels
            )
        )
        context_note = f"[context: article={target_aid}" + (f", topics={', '.join(topics)}" if topics else "") + "]"
        return ReferenceResolutionResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="resolved",
            episode_id=ep_id,
            original_question=cleaned_q,
            resolved_query=f"{cleaned_q} {context_note}",
            referenced_article_ids=(target_aid,),
            referenced_turn_ids=ref_turns,
            ambiguous_candidates=(),
            clarification_prompt=None,
            history_is_evidence=False,
        )

    # 2. Former / latter references
    fl_match = _FORMER_LATTER_RE.search(cleaned_q)
    if fl_match:
        if len(ordered_articles) < 2:
            return _clarification_result(
                ep_id,
                cleaned_q,
                tuple(ordered_articles),
                "At least two prior articles are needed to resolve 'the former' or 'the latter'.",
            )
        target_aid = ordered_articles[-2] if fl_match.group(1).lower() == "former" else ordered_articles[-1]
        ref_turns = tuple(dict.fromkeys(t.turn_id for t in article_to_turns.get(target_aid, ())))
        return ReferenceResolutionResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="resolved",
            episode_id=ep_id,
            original_question=cleaned_q,
            resolved_query=f"{cleaned_q} [context: article={target_aid}]",
            referenced_article_ids=(target_aid,),
            referenced_turn_ids=ref_turns,
            ambiguous_candidates=(),
            clarification_prompt=None,
            history_is_evidence=False,
        )

    # 3. Demonstratives and pronouns ("that model", "it", "they", "how does that compare")
    demo_match = _DEMONSTRATIVE_NOUN_RE.search(cleaned_q)
    has_singular_pronoun = bool(_SINGULAR_PRONOUN_RE.search(cleaned_q))
    has_plural_pronoun = bool(_PLURAL_PRONOUN_RE.search(cleaned_q))
    has_anaphoric_that = bool(_ANAPHORIC_THAT_RE.search(cleaned_q))

    if not (demo_match or has_singular_pronoun or has_plural_pronoun or has_anaphoric_that):
        return ReferenceResolutionResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="not_needed",
            episode_id=ep_id,
            original_question=cleaned_q,
            resolved_query=cleaned_q,
            referenced_article_ids=(),
            referenced_turn_ids=(),
            ambiguous_candidates=(),
            clarification_prompt=None,
            history_is_evidence=False,
        )

    if not same_ep_turns:
        return _clarification_result(
            ep_id,
            cleaned_q,
            (),
            "No completed prior turns exist in this episode to resolve your reference. Please name the subject or article.",
        )

    latest_turn = same_ep_turns[-1]
    latest_articles = tuple(dict.fromkeys(latest_turn.cited_article_ids))
    latest_topics = tuple(dict.fromkeys(latest_turn.topic_labels))

    if has_plural_pronoun and _BOTH_OR_COMPARE_RE.search(cleaned_q) and len(latest_articles) == 2:
        topic_str = ", ".join(latest_topics) if latest_topics else ", ".join(latest_articles)
        return ReferenceResolutionResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="resolved",
            episode_id=ep_id,
            original_question=cleaned_q,
            resolved_query=f"{cleaned_q} [context: articles={', '.join(latest_articles)}; subjects={topic_str}]",
            referenced_article_ids=latest_articles,
            referenced_turn_ids=(latest_turn.turn_id,),
            ambiguous_candidates=(),
            clarification_prompt=None,
            history_is_evidence=False,
        )

    # Check if latest turn is unambiguous (at most 1 cited article and at most 1 topic label,
    # with at least one of them present).
    if len(latest_articles) == 1 and len(latest_topics) <= 1:
        target_aid = latest_articles[0]
        topic_part = f", topic={latest_topics[0]}" if latest_topics else ""
        return ReferenceResolutionResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="resolved",
            episode_id=ep_id,
            original_question=cleaned_q,
            resolved_query=f"{cleaned_q} [context: article={target_aid}{topic_part}]",
            referenced_article_ids=(target_aid,),
            referenced_turn_ids=(latest_turn.turn_id,),
            ambiguous_candidates=(),
            clarification_prompt=None,
            history_is_evidence=False,
        )

    # If multiple topics or multiple articles in latest turn, check if question noun uniquely picks one topic.
    if demo_match and latest_topics:
        noun = demo_match.group(1).lower()
        q_words = set(_WORD_RE.findall(cleaned_q.lower())) - _STOPWORDS
        matching_topics = [
            lbl for lbl in latest_topics
            if noun in lbl.lower() or any(w in lbl.lower() for w in q_words - {noun})
        ]
        if len(matching_topics) == 1 and len(latest_articles) <= 1:
            return ReferenceResolutionResult(
                schema_version=CHAT_SCHEMA_VERSION,
                status="resolved",
                episode_id=ep_id,
                original_question=cleaned_q,
                resolved_query=f"{cleaned_q} [context: topic={matching_topics[0]}]",
                referenced_article_ids=latest_articles,
                referenced_turn_ids=(latest_turn.turn_id,),
                ambiguous_candidates=(),
                clarification_prompt=None,
                history_is_evidence=False,
            )

    candidates = latest_topics or latest_articles or tuple(ordered_articles)
    return _clarification_result(
        ep_id,
        cleaned_q,
        candidates,
        f"Your follow-up reference is ambiguous across multiple subjects ({', '.join(candidates) if candidates else 'unspecified'}). Please clarify which article or subject you mean.",
    )


def _format_locator_summary(locator: SourceLocator) -> str:
    d = locator.details
    if locator.kind == "pdf":
        return f"pdf page={d['page']} region={d['region']}"
    if locator.kind == "repository":
        return f"repository commit={d['commit']} path={d['path']} lines={d['start_line']}-{d['end_line']}"
    if locator.kind == "discussion":
        parent = f" parent={d['parent_id']}" if "parent_id" in d else ""
        return f"discussion member={d['member_id']}{parent}"
    if locator.kind == "transcript":
        parts = ["transcript"]
        if "speaker" in d:
            parts.append(f"speaker={d['speaker']}")
        if "cue_start" in d or "cue_end" in d:
            parts.append(f"source_cue={d.get('cue_start', '')}-{d.get('cue_end', '')}")
        return " ".join(parts)
    if locator.kind == "html":
        return f"html selector={d['selector']}"
    if locator.kind == "document":
        return f"document section={d['section']}"
    return locator.kind


def _token_stems(token: str) -> set[str]:
    stems = {token}
    if len(token) > 4 and token.endswith("s"):
        stems.add(token[:-1])
    if len(token) > 5 and token.endswith("es"):
        stems.add(token[:-2])
    if len(token) > 5 and token.endswith("ies"):
        stems.add(token[:-3] + "y")
    if len(token) > 5 and token.endswith("ed"):
        stems.add(token[:-2])
        stems.add(token[:-1])
    if len(token) > 6 and token.endswith("ing"):
        stems.add(token[:-3])
        stems.add(token[:-3] + "e")
    return stems


def _tokenize_query(text: str) -> tuple[str, set[str]]:
    cleaned = _CONTEXT_TAG_RE.sub(" ", text).strip()
    raw_tokens = _WORD_RE.findall(cleaned.lower())
    terms: set[str] = set()
    for t in raw_tokens:
        if t not in _STOPWORDS and len(t) > 1:
            terms.update(_token_stems(t))
    # Also include topic/subject words from [context: ...] as search hints (not factual evidence)
    for tag in _CONTEXT_TAG_RE.findall(text):
        for t in _WORD_RE.findall(tag.lower()):
            if t not in {"context", "article", "articles", "topic", "topics", "subjects"} and len(t) > 1:
                terms.update(_token_stems(t))
    return cleaned.lower(), terms


def _locator_search_text(unit: SourceUnit, block: SourceBlock) -> str:
    details_text = " ".join(f"{k} {v}" for k, v in block.source_locator.details.items())
    return f"{unit.publication.publisher} {unit.unit_scope} {block.kind} {details_text} {block.text}".lower()


def _expand_block_context(
    unit: SourceUnit,
    block_index: int,
) -> tuple[tuple[SourceBlock, ...], tuple[SourceBlock, ...], tuple[SourceBlock, ...]]:
    blocks = unit.blocks
    target_block = blocks[block_index]
    adjacent: list[SourceBlock] = []
    if block_index > 0:
        adjacent.append(blocks[block_index - 1])
    if block_index + 1 < len(blocks):
        adjacent.append(blocks[block_index + 1])

    relevant_ids = {target_block.block_id} | {b.block_id for b in adjacent}
    qualifying: list[SourceBlock] = []
    whole_caveats: list[SourceBlock] = []

    target_rel_ids = {r.target_block_id for r in target_block.relations}
    for blk in blocks:
        is_caveat = blk.kind == "qualification" or any(r.relation == "qualifies" for r in blk.relations)
        if is_caveat:
            whole_caveats.append(blk)
        if blk.block_id != target_block.block_id:
            links_relevant = any(
                r.relation in ("qualifies", "caption_of", "explains") and r.target_block_id in relevant_ids
                for r in blk.relations
            )
            if links_relevant or blk.block_id in target_rel_ids:
                qualifying.append(blk)

    return tuple(adjacent), tuple(qualifying), tuple(whole_caveats)


def retrieve_episode_passages(
    units: tuple[SourceUnit, ...] | list[SourceUnit],
    query: object,
    *,
    top_k: int = 5,
    semantic_scorer: SemanticScorer | None = None,
    episode_id: str | None = None,
    reference_resolution: ReferenceResolutionResult | None = None,
) -> RetrievalResult:
    """Retrieve locator-aware passages across all saved SourceUnit versions in the episode.

    Expands adjacent blocks, qualifies relations, whole-article caveats, and typed
    source locators without live URL fetching, source-cue audio substitution, or
    unseen visual inference. Source text and quoted attacks remain inert data.
    """
    preserved_q = _preserve_question(query)
    if type(top_k) is not int or top_k < 1:
        return RetrievalResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="grounding_unavailable",
            episode_id=episode_id,
            preserved_question=preserved_q,
            resolved_query=preserved_q,
            bound_unit_versions=(),
            passages=(),
            reference_resolution=reference_resolution,
            reason="invalid_top_k",
        )

    if not isinstance(units, (tuple, list)) or not units:
        return RetrievalResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="grounding_unavailable",
            episode_id=episode_id,
            preserved_question=preserved_q,
            resolved_query=preserved_q,
            bound_unit_versions=(),
            passages=(),
            reference_resolution=reference_resolution,
            reason="missing_saved_source_units",
        )

    validated_units: list[SourceUnit] = []
    seen_versions: set[tuple[str, str]] = set()
    for item in units:
        if not isinstance(item, SourceUnit):
            return RetrievalResult(
                schema_version=CHAT_SCHEMA_VERSION,
                status="grounding_unavailable",
                episode_id=episode_id,
                preserved_question=preserved_q,
                resolved_query=preserved_q,
                bound_unit_versions=(),
                passages=(),
                reference_resolution=reference_resolution,
                reason="invalid_source_unit",
            )
        try:
            valid_unit = validate_source_unit(item)
        except ValueError:
            return RetrievalResult(
                schema_version=CHAT_SCHEMA_VERSION,
                status="grounding_unavailable",
                episode_id=episode_id,
                preserved_question=preserved_q,
                resolved_query=preserved_q,
                bound_unit_versions=(),
                passages=(),
                reference_resolution=reference_resolution,
                reason="invalid_source_unit",
            )
        key = (valid_unit.article_id, valid_unit.version_id)
        if key not in seen_versions:
            seen_versions.add(key)
            validated_units.append(valid_unit)

    bound_versions = tuple((u.article_id, u.version_id) for u in validated_units)
    if reference_resolution is not None and reference_resolution.status == "clarification_required":
        return RetrievalResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="clarification_required",
            episode_id=episode_id,
            preserved_question=reference_resolution.original_question or preserved_q,
            resolved_query=reference_resolution.resolved_query,
            bound_unit_versions=bound_versions,
            passages=(),
            reference_resolution=reference_resolution,
            reason="clarification_required",
        )

    effective_query = (
        reference_resolution.resolved_query
        if reference_resolution is not None and _safe_str(reference_resolution.resolved_query)
        else preserved_q
    )
    if not effective_query:
        return RetrievalResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="insufficient_support",
            episode_id=episode_id,
            preserved_question=preserved_q,
            resolved_query="",
            bound_unit_versions=bound_versions,
            passages=(),
            reference_resolution=reference_resolution,
            reason="empty_query",
        )

    candidate_units = validated_units
    if (
        reference_resolution is not None
        and reference_resolution.status == "resolved"
        and reference_resolution.referenced_article_ids
    ):
        ref_set = set(reference_resolution.referenced_article_ids)
        scoped = [u for u in validated_units if u.article_id in ref_set]
        if not scoped:
            return RetrievalResult(
                schema_version=CHAT_SCHEMA_VERSION,
                status="insufficient_support",
                episode_id=episode_id,
                preserved_question=preserved_q,
                resolved_query=effective_query,
                bound_unit_versions=bound_versions,
                passages=(),
                reference_resolution=reference_resolution,
                reason="referenced_article_not_in_episode",
            )
        candidate_units = scoped

    clean_lower, query_terms = _tokenize_query(effective_query)
    is_overview = bool(query_terms) and query_terms <= _OVERVIEW_WORDS

    scored: list[tuple[float, str, int, RetrievedPassage]] = []
    for unit in candidate_units:
        passage_by_block = {p.block_id: p for p in unit.passages}
        for blk_idx, block in enumerate(unit.blocks):
            passage = passage_by_block.get(block.block_id)
            if passage is None:
                continue
            searchable = _locator_search_text(unit, block)
            raw_searchable = set(_WORD_RE.findall(searchable))
            searchable_tokens: set[str] = set()
            for tok in raw_searchable:
                searchable_tokens.update(_token_stems(tok))
            overlap = len(query_terms & searchable_tokens)
            phrase_bonus = 2.0 if clean_lower and clean_lower in block.text.lower() else 0.0
            lexical_score = float(overlap) + phrase_bonus

            sem_score = 0.0
            if callable(semantic_scorer):
                try:
                    raw_sem = semantic_scorer(effective_query, passage.text, unit, block)
                    if type(raw_sem) in (int, float) and math.isfinite(raw_sem) and raw_sem > 0:
                        sem_score = float(raw_sem)
                except Exception:
                    sem_score = 0.0

            total_score = lexical_score + sem_score
            if is_overview and total_score <= 0.0:
                total_score = 0.1
            if total_score <= 0.0:
                continue

            adjacent, qualifying, whole_caveats = _expand_block_context(unit, blk_idx)
            retrieved = RetrievedPassage(
                passage_id=passage.passage_id,
                article_id=unit.article_id,
                version_id=unit.version_id,
                source_kind=unit.source_kind,
                unit_scope=unit.unit_scope,
                publisher=unit.publication.publisher,
                source_url=unit.publication.source_url,
                block_id=block.block_id,
                block_kind=block.kind,
                text=passage.text,
                source_locator=block.source_locator,
                locator_summary=_format_locator_summary(block.source_locator),
                score=round(total_score, 6),
                adjacent_blocks=adjacent,
                qualifying_blocks=qualifying,
                whole_article_caveats=whole_caveats,
                inert_data=True,
            )
            scored.append((total_score, unit.article_id, blk_idx, retrieved))

    if not scored:
        return RetrievalResult(
            schema_version=CHAT_SCHEMA_VERSION,
            status="insufficient_support",
            episode_id=episode_id,
            preserved_question=preserved_q,
            resolved_query=effective_query,
            bound_unit_versions=bound_versions,
            passages=(),
            reference_resolution=reference_resolution,
            reason="no_matching_episode_passages",
        )

    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    selected = tuple(item[3] for item in scored[:top_k])
    return RetrievalResult(
        schema_version=CHAT_SCHEMA_VERSION,
        status="ok",
        episode_id=episode_id,
        preserved_question=preserved_q,
        resolved_query=effective_query,
        bound_unit_versions=bound_versions,
        passages=selected,
        reference_resolution=reference_resolution,
        reason="ok",
    )
