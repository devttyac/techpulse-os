"""TP15 immutable contracts for locator-aware claim and support validation.

Shared across article briefings (TP16), one-presenter podcast narration (TP17),
and episode-bound chat (TP18). All source text, metadata, and quoted attacks
remain inert data; no network, filesystem, or tool capability exists here.
"""

from dataclasses import dataclass

from src.evidence_contracts import SourceBlock, SourceUnit


SUPPORT_SCHEMA_VERSION = 1

CLAIM_TYPES = frozenset({"fact", "interpretation", "hypothetical"})
SUPPORT_VERDICTS = frozenset({"supported", "contradicted", "insufficient"})
T57_CATEGORIES = frozenset({
    "supported",
    "unsupported",
    "wrongly_attributed",
    "qualification_losing",
    "conflicting",
    "irrelevant_citation",
    "unstated_assumption",
})

NO_ADDITIONAL_INTERPRETATION = "No additional interpretation"
NO_SPECIFIC_UNCERTAINTY = "No specific uncertainty identified in this answer"


@dataclass(frozen=True)
class CitationRef:
    article_id: str
    version_id: str
    passage_id: str
    start: int
    end: int
    quoted_span: str


@dataclass(frozen=True)
class ClaimUnit:
    claim_id: str
    claim_text: str
    claim_type: str  # "fact" | "interpretation" | "hypothetical"
    citations: tuple[CitationRef, ...]
    caveat_block_ids: tuple[str, ...]
    publisher_attribution: str
    cross_article_relation: bool = False
    target_article_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class AtomicVerificationContext:
    """Isolated verification input for one atomic claim (originating draft omitted)."""

    claim: ClaimUnit
    cited_blocks: tuple[SourceBlock, ...]
    adjacent_qualification_blocks: tuple[SourceBlock, ...]
    whole_article_caveat_blocks: tuple[SourceBlock, ...]
    publisher_attributions: tuple[tuple[str, str], ...]
    draft_omitted: bool = True
    group_id: str = "group-0001"
    total_groups: int = 1


@dataclass(frozen=True)
class ContextGroupAccounting:
    claim_id: str
    group_ids: tuple[str, ...]
    verified_group_ids: tuple[str, ...]
    required_caveat_block_ids: tuple[str, ...]
    covered_caveat_block_ids: tuple[str, ...]
    all_groups_verified: bool
    all_caveats_covered: bool
    aggregate_resolved: bool


@dataclass(frozen=True)
class AtomicVerificationResult:
    claim_id: str
    verdict: str  # "supported" | "contradicted" | "insufficient"
    exact_evidence_spans: tuple[str, ...]
    missing_assumptions: tuple[str, ...] = ()
    lost_qualifications: tuple[str, ...] = ()
    attribution_conflict: bool = False
    numeric_unit_mismatch: bool = False
    reason: str = ""


@dataclass(frozen=True)
class AnswerExplanation:
    evidence_support: tuple[str, ...]
    interpretation: str
    uncertainty: str
    derived_from_thought_summary: bool = False


@dataclass(frozen=True)
class ValidatedSupportMap:
    schema_version: int
    valid: bool
    withheld: bool
    bound_unit_versions: tuple[tuple[str, str], ...]
    claims: tuple[ClaimUnit, ...]
    verdicts: tuple[AtomicVerificationResult, ...]
    explanation: AnswerExplanation | None
    failure_reasons: tuple[str, ...]
    support_map_digest: str
    group_accounting: tuple[ContextGroupAccounting, ...] = ()


@dataclass(frozen=True)
class T57Case:
    case_id: str
    category: str
    expected_valid: bool
    expected_verdict: str
    units: tuple[SourceUnit, ...]
    claims: tuple[ClaimUnit, ...]
    output_sentences: tuple[str, ...]
    interpretation_claims: tuple[ClaimUnit, ...] = ()
    uncertainty_claims: tuple[ClaimUnit, ...] = ()


@dataclass(frozen=True)
class T57CaseOutcome:
    case_id: str
    category: str
    expected_valid: bool
    actual_valid: bool
    expected_verdict: str
    actual_verdict: str
    matched: bool
    disposition_kind: str  # "true_accept" | "true_reject" | "false_accept" | "false_reject" | "abstention" | "verdict_mismatch"


@dataclass(frozen=True)
class T57EvaluationReceipt:
    schema_version: int
    evaluation_id: str
    is_human_frozen_gold: bool
    total_cases: int
    matched_cases: int
    false_accepts: int
    false_rejections: int
    abstentions: int
    all_required_categories_covered: bool
    all_cases_matched: bool
    adoption_eligible: bool
    outcomes: tuple[T57CaseOutcome, ...]
    blocking_reasons: tuple[str, ...]
    receipt_digest: str
    verdict_mismatches: int = 0
