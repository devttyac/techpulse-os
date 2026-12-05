"""TP16 immutable contracts for grounded article briefings and practice reuse.

Implements Design C07:
- Per-article isolated versioned briefing jobs bound to exact saved SourceUnit
  versions and TP15 ValidatedSupportMap outputs.
- Explicit publisher vs TechPulse interpretation attribution labels.
- Optional supported InterviewAngle with hypothetical labeling and read-only
  PracticeCard projection (no additional generation, mastery scoring, or quota).
- Zero domain narration/audio or Listen controls; explicit rejection of legacy
  generic-card or RSS-takeaway fallback payloads.
"""

from dataclasses import dataclass

from src.curation.domains import EIGHT_DOMAINS
from src.evidence_contracts import SourceUnit
from src.generation.support_contracts import CitationRef, ClaimUnit, ValidatedSupportMap


BRIEFING_SCHEMA_VERSION = 1
ALLOWED_PRIMARY_DOMAINS = frozenset(d.domain_id for d in EIGHT_DOMAINS)
ATTRIBUTION_LABELS = frozenset({"publisher_claim", "techpulse_interpretation"})
JOB_STATUSES = frozenset({"available", "briefing_unavailable"})
MIN_TAKEAWAYS = 1
MAX_TAKEAWAYS = 5


@dataclass(frozen=True)
class BriefingSelectionInput:
    """One selected article version entering an isolated TP16 briefing job."""

    unit: SourceUnit
    primary_domain: str
    article_title: str


@dataclass(frozen=True)
class BriefingGenerationRequest:
    """Isolated per-article generation request (single article, no cross-article merge)."""

    episode_id: str
    job_id: str
    attempt_number: int
    unit: SourceUnit
    primary_domain: str
    article_title: str


@dataclass(frozen=True)
class BriefingTakeawayDraft:
    claim: ClaimUnit
    attribution_label: str  # "publisher_claim" | "techpulse_interpretation"
    caveats: tuple[str, ...] = ()


@dataclass(frozen=True)
class PracticalImplicationDraft:
    claim: ClaimUnit
    attribution_label: str  # "publisher_claim" | "techpulse_interpretation"
    caveats: tuple[str, ...] = ()


@dataclass(frozen=True)
class InterviewAngleDraft:
    question: str
    talking_point_claims: tuple[ClaimUnit, ...]
    is_hypothetical: bool = False
    hypothetical_label: str = ""


@dataclass(frozen=True)
class BriefingDraft:
    """Structured single-article briefing draft submitted for TP15 support validation."""

    summary_claim: ClaimUnit
    takeaways: tuple[BriefingTakeawayDraft, ...]
    practical_implication: PracticalImplicationDraft
    interview_angle: InterviewAngleDraft | None = None
    interpretation_claims: tuple[ClaimUnit, ...] = ()
    uncertainty_claims: tuple[ClaimUnit, ...] = ()


@dataclass(frozen=True)
class BriefingTakeaway:
    claim_id: str
    text: str
    attribution_label: str
    citations: tuple[CitationRef, ...]
    caveat_block_ids: tuple[str, ...]
    caveats: tuple[str, ...]


@dataclass(frozen=True)
class PracticalImplication:
    claim_id: str
    text: str
    attribution_label: str
    citations: tuple[CitationRef, ...]
    caveat_block_ids: tuple[str, ...]
    caveats: tuple[str, ...]


@dataclass(frozen=True)
class InterviewAngle:
    question: str
    talking_points: tuple[str, ...]
    claim_ids: tuple[str, ...]
    citations: tuple[CitationRef, ...]
    publisher_url: str
    article_id: str
    version_id: str
    is_hypothetical: bool
    hypothetical_label: str
    angle_digest: str


@dataclass(frozen=True)
class BriefingEvidenceRecipe:
    schema_version: int
    episode_id: str
    article_id: str
    version_id: str
    source_kind: str
    unit_scope: str
    primary_domain: str
    publisher_name: str
    publisher_url: str
    generator_id: str
    validator_id: str
    t57_receipt_digest: str
    support_map_digest: str
    passage_ids: tuple[str, ...]
    recipe_digest: str


@dataclass(frozen=True)
class ArticleBriefing:
    episode_id: str
    article_id: str
    version_id: str
    primary_domain: str
    article_title: str
    publisher_name: str
    publisher_url: str
    source_kind: str
    unit_scope: str
    summary: str
    summary_claim_id: str
    takeaways: tuple[BriefingTakeaway, ...]
    practical_implication: PracticalImplication
    interview_angle: InterviewAngle | None
    recipe: BriefingEvidenceRecipe
    support_map: ValidatedSupportMap


@dataclass(frozen=True)
class PracticeCard:
    """Read-only projection of a validated InterviewAngle (no generation or mastery)."""

    card_id: str
    episode_id: str
    article_id: str
    version_id: str
    primary_domain: str
    article_title: str
    front_question: str
    back_talking_points: tuple[str, ...]
    citations: tuple[CitationRef, ...]
    publisher_url: str
    is_hypothetical: bool
    hypothetical_label: str
    source_angle_digest: str


@dataclass(frozen=True)
class BriefingJobResult:
    """Isolated per-article versioned job outcome."""

    job_id: str
    attempt_number: int
    episode_id: str
    article_id: str
    version_id: str
    primary_domain: str
    status: str  # "available" | "briefing_unavailable"
    article_title: str
    publisher_url: str
    briefing: ArticleBriefing | None
    failure_reason: str | None
    manual_retry_allowed: bool
    recipe_digest: str | None


@dataclass(frozen=True)
class DomainBriefingBatch:
    """Per-domain grouped briefing jobs and read-only practice cards for one episode."""

    schema_version: int
    episode_id: str
    jobs: tuple[BriefingJobResult, ...]
    jobs_by_domain: tuple[tuple[str, tuple[BriefingJobResult, ...]], ...]
    practice_cards: tuple[PracticeCard, ...]
    available_count: int
    unavailable_count: int
    budget_deferred_count: int
