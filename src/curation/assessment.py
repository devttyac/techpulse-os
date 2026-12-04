"""TP13 combined whole-article semantic and event-history assessment runner.

Orchestrates TP13 semantic judgment (primary domain, optional tags, usefulness,
explained abstention) and exhaustive event-history comparison (new, repeated,
meaningful_update, uncertain, deferred) over TP12 EligibleCurationInputs.
"""

from dataclasses import dataclass

from src.curation.eligibility import EligibleCurationInput
from src.curation.history import (
    ComparisonCache,
    EventComparator,
    FullBodyLookup,
    HistorySnapshot,
    NoveltyDecision,
    evaluate_novelty,
)
from src.curation.semantic import (
    ChunkAssessor,
    SemanticAssessmentCache,
    WholeArticleJudgment,
    assess_whole_article,
)
from src.evidence_contracts import SourceUnit


ASSESSMENT_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ArticleCurationAssessment:
    schema_version: int
    article_id: str
    version_id: str
    semantic: WholeArticleJudgment
    novelty: NoveltyDecision | None
    eligible_for_ranking: bool
    disposition: str  # "qualified" | "abstained" | "repeated" | "uncertain" | "deferred"
    reason: str


def assess_curation_candidates(
    eligible_inputs: tuple[EligibleCurationInput, ...] | list[EligibleCurationInput],
    history: HistorySnapshot,
    chunk_assessor: ChunkAssessor,
    comparator: EventComparator,
    *,
    semantic_cache: SemanticAssessmentCache | None = None,
    comparison_cache: ComparisonCache | None = None,
    full_body_lookup: FullBodyLookup | None = None,
    max_chunk_calls: int | None = None,
    max_comparisons_budget: int | None = None,
) -> tuple[ArticleCurationAssessment, ...]:
    """Assess eligible TP12 candidates for domain, usefulness, and novelty."""
    if not isinstance(eligible_inputs, (tuple, list)):
        raise ValueError("eligible_inputs must be a tuple or list")
    assessments: list[ArticleCurationAssessment] = []
    assessed_same_run_units: list[SourceUnit] = []

    for item in eligible_inputs:
        semantic = assess_whole_article(
            item,
            chunk_assessor,
            cache=semantic_cache,
            max_chunk_calls=max_chunk_calls,
        )
        if semantic.status != "assessed":
            assessments.append(
                ArticleCurationAssessment(
                    schema_version=ASSESSMENT_SCHEMA_VERSION,
                    article_id=semantic.article_id,
                    version_id=semantic.version_id,
                    semantic=semantic,
                    novelty=None,
                    eligible_for_ranking=False,
                    disposition=semantic.status,
                    reason=semantic.reason,
                )
            )
            continue

        novelty = evaluate_novelty(
            item,
            history,
            comparator,
            same_run_units=tuple(assessed_same_run_units),
            full_body_lookup=full_body_lookup,
            cache=comparison_cache,
            max_comparisons_budget=max_comparisons_budget,
        )
        qualified = novelty.decision in ("new", "meaningful_update")
        if qualified:
            disposition = "qualified"
            assessed_same_run_units.append(item.unit)
        else:
            disposition = novelty.decision

        assessments.append(
            ArticleCurationAssessment(
                schema_version=ASSESSMENT_SCHEMA_VERSION,
                article_id=semantic.article_id,
                version_id=semantic.version_id,
                semantic=semantic,
                novelty=novelty,
                eligible_for_ranking=qualified,
                disposition=disposition,
                reason=novelty.reason,
            )
        )

    return tuple(assessments)
