"""Immutable contracts for one-presenter grounded episode narration.

Defines the narration contract for single-presenter scripts and story cues:
- Single presenter + voice_id bound in NarrationRecipe (retires Host A/B alternation).
- Story-to-multiple-article joins (1..N admitted SourceUnit versions per story),
  distinct same-domain stories, cross-article citations on related stories, and
  neutral transitions on unrelated stories.
- Flexible 10-20 minute target (within_target, sparse_shorter without filler,
  grounded_over_target with duration_variance_note without truncation).
- Validated recipe/citation/cue contract with measured_start_seconds=None until
  measured audio synthesis (or plain_audio_only when timing is unestablished).
- Fail-closed NarrationGenerationFailure(status="podcast_unavailable") on any
  validation, T57, host, grounding, or association failure.
"""

from dataclasses import dataclass

from src.curation.domains import EIGHT_DOMAINS
from src.evidence_contracts import SourceUnit
from src.generation.support_contracts import CitationRef, ClaimUnit, ValidatedSupportMap


NARRATION_SCHEMA_VERSION = 2
ALLOWED_PRIMARY_DOMAINS = frozenset(d.domain_id for d in EIGHT_DOMAINS)
TARGET_MIN_MINUTES = 10.0
TARGET_MAX_MINUTES = 20.0
DEFAULT_WORDS_PER_MINUTE = 150
DURATION_CLASSIFICATIONS = frozenset({
    "within_target",
    "sparse_shorter",
    "grounded_over_target",
})
TRANSITION_MODES = frozenset({
    "opening",
    "related_supported",
    "unrelated_neutral",
})
CUE_ALIGNMENT_STATUSES = frozenset({
    "unmeasured_pending_audio",
    "measured_aligned",
    "plain_audio_only",
})
NARRATION_STATUSES = frozenset({"available", "podcast_unavailable"})


@dataclass(frozen=True)
class NarrationSourceInput:
    """One admitted SourceUnit version contributing to a narrated story."""

    unit: SourceUnit
    primary_domain: str
    article_title: str


@dataclass(frozen=True)
class NarrationStoryPlan:
    """Story-level plan joining 1..N admitted SourceUnit versions into one chapter."""

    story_id: str
    primary_domain: str
    chapter_title: str
    source_inputs: tuple[NarrationSourceInput, ...]
    is_related_to_previous: bool = False
    relationship_article_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class NarrationEpisodeRequest:
    """Episode-level request for one-presenter grounded narration."""

    episode_id: str
    presenter_name: str
    voice_id: str
    story_plans: tuple[NarrationStoryPlan, ...]
    words_per_minute: int = DEFAULT_WORDS_PER_MINUTE


@dataclass(frozen=True)
class NarrationSegmentDraft:
    """One spoken narration segment draft with explicit grounded claim units."""

    segment_id: str
    speaker_name: str
    spoken_text: str
    transition_mode: str  # "opening" | "related_supported" | "unrelated_neutral"
    what_happened_claims: tuple[ClaimUnit, ...]
    why_interesting_claims: tuple[ClaimUnit, ...]
    key_takeaway_claims: tuple[ClaimUnit, ...]
    caveats: tuple[str, ...] = ()
    transition_claim: ClaimUnit | None = None


@dataclass(frozen=True)
class NarrationStoryDraft:
    """Story draft grouping one or more segments under one chapter."""

    story_id: str
    chapter_title: str
    segments: tuple[NarrationSegmentDraft, ...]
    interpretation_claims: tuple[ClaimUnit, ...] = ()
    uncertainty_claims: tuple[ClaimUnit, ...] = ()


@dataclass(frozen=True)
class EpisodeNarrationDraft:
    """Full episode narration draft submitted for TP15/TP17 validation."""

    presenter_name: str
    voice_id: str
    stories: tuple[NarrationStoryDraft, ...]
    opening_note: str = ""
    closing_note: str = ""


@dataclass(frozen=True)
class StoryChapterBinding:
    """Immutable chapter binding tying spoken segments, cited articles, and audio cues."""

    story_id: str
    primary_domain: str
    chapter_title: str
    segment_range: tuple[int, int]  # [start_idx, end_idx)
    cited_versions: tuple[tuple[str, str], ...]
    citations: tuple[CitationRef, ...]
    publisher_urls: tuple[str, ...]
    measured_start_seconds: float | None = None


@dataclass(frozen=True)
class ValidatedNarrationSegment:
    """Validated single-presenter spoken segment."""

    segment_index: int
    segment_id: str
    story_id: str
    chapter_title: str
    presenter_name: str
    voice_id: str
    spoken_text: str
    word_count: int
    estimated_duration_seconds: float
    transition_mode: str
    claim_ids: tuple[str, ...]
    citations: tuple[CitationRef, ...]
    caveats: tuple[str, ...]


@dataclass(frozen=True)
class ValidatedNarratedStory:
    """Validated story narration bound to its TP15 ValidatedSupportMap."""

    story_id: str
    primary_domain: str
    chapter_title: str
    what_happened: tuple[str, ...]
    why_interesting: tuple[str, ...]
    key_takeaways: tuple[str, ...]
    cited_versions: tuple[tuple[str, str], ...]
    citations: tuple[CitationRef, ...]
    caveats: tuple[str, ...]
    support_map: ValidatedSupportMap
    segment_range: tuple[int, int]


@dataclass(frozen=True)
class NarrationRecipe:
    """Immutable recipe binding exact article versions, story joins, script, and voice."""

    schema_version: int
    episode_id: str
    presenter_name: str
    voice_id: str
    generator_id: str
    validator_id: str
    t57_receipt_digest: str
    bound_unit_versions: tuple[tuple[str, str], ...]
    story_joins: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
    support_map_digests: tuple[tuple[str, str], ...]
    script_digest: str
    recipe_digest: str


@dataclass(frozen=True)
class CueAlignmentContract:
    """Chapter timing/seek contract separated from source transcript cues."""

    schema_version: int
    episode_id: str
    script_digest: str
    recipe_digest: str
    status: str  # "unmeasured_pending_audio" | "measured_aligned" | "plain_audio_only"
    seeks_enabled: bool
    chapters: tuple[StoryChapterBinding, ...]
    measured_total_duration_seconds: float | None = None
    timing_source: str = "pending_tp21_measured_audio"
    unestablished_reason: str | None = None


@dataclass(frozen=True)
class ValidatedEpisodeScript:
    """Validated one-presenter episode narration script ready for TP21 measured audio."""

    schema_version: int
    status: str  # "available"
    episode_id: str
    presenter_name: str
    voice_id: str
    segments: tuple[ValidatedNarrationSegment, ...]
    stories: tuple[ValidatedNarratedStory, ...]
    chapters: tuple[StoryChapterBinding, ...]
    total_words: int
    estimated_duration_seconds: float
    duration_classification: str
    duration_variance_note: str | None
    script_digest: str
    recipe: NarrationRecipe
    cue_contract: CueAlignmentContract


@dataclass(frozen=True)
class NarrationGenerationFailure:
    """Explicit failure outcome preserving article-only publication and blocking audio."""

    schema_version: int
    status: str  # "podcast_unavailable"
    episode_id: str
    failure_reason: str
    blocking_stage: str
    preserve_article_only_publication: bool = True
    preserved_unit_versions: tuple[tuple[str, str], ...] = ()
