"""TP18 immutable contracts for episode-bound chat retrieval and request context.

Implements Design C09 (steps 1-6, 8) and H10 boundary contracts:
- Explicit episode_id and committed SourceUnit version bindings (no ep-142 default).
- Same-episode completed ChatTurn history (context only, never factual evidence).
- Locator-aware RetrievedPassage expansion with adjacent blocks and caveats.
- Request-start SettingsSnapshotBinding and nonsecret credential revision freeze.
- Enforced 1 call / 20,000 input / 2,048 output+thinking / US$0.05 budget bounds.
- ValidatedChatAnswer bound to TP15 ValidatedSupportMap and T57EvaluationReceipt.
"""

from dataclasses import dataclass

from src.evidence_contracts import SourceBlock, SourceLocator
from src.generation.support_contracts import (
    AnswerExplanation,
    ClaimUnit,
    ValidatedSupportMap,
)


CHAT_SCHEMA_VERSION = 1
MAX_CHAT_CALLS = 1
MAX_CHAT_INPUT_TOKENS = 20000
MAX_CHAT_OUTPUT_AND_THINKING_TOKENS = 2048
MAX_CHAT_USD = 0.05

ALLOWED_CHAT_PROVIDERS = frozenset({"gemini", "openrouter"})
ALLOWED_CREDENTIAL_SOURCES = frozenset({
    "managed",
    "environment",
    "keygate",
    "disabled",
    "unconfigured",
    "unreadable",
})
ALLOWED_CREDENTIAL_STATUSES = frozenset({
    "configured",
    "present_unverified",
    "missing",
    "disabled",
    "unreadable",
    "invalid",
})
ALLOWED_MODEL_STATUSES = frozenset({
    "approved",
    "disabled",
    "stale",
    "pending",
    "unavailable",
})
ALLOWED_LOCATOR_KINDS = frozenset({
    "html",
    "document",
    "pdf",
    "repository",
    "discussion",
    "transcript",
})
REQUEST_STATUSES = frozenset({
    "ready",
    "grounding_unavailable",
    "insufficient_support",
    "clarification_required",
    "input_budget_exceeded",
    "dispatch_blocked",
    "invalid_request",
})
ANSWER_STATUSES = frozenset({"validated", "validation_failed"})
SECRET_FIELD_MARKERS = frozenset({
    "api_key",
    "secret",
    "token",
    "password",
    "private_key",
    "bearer",
    "authorization",
    "credential_value",
    "plaintext_key",
    "raw_key",
    "key_value",
})


@dataclass(frozen=True)
class ChatTurn:
    """One recorded conversation turn; context only, never factual evidence."""

    turn_id: str
    episode_id: str
    question: str
    answer: str
    completed: bool
    cited_article_ids: tuple[str, ...] = ()
    cited_version_ids: tuple[str, ...] = ()
    topic_labels: tuple[str, ...] = ()
    turn_index: int = 0


@dataclass(frozen=True)
class EpisodeEvidenceLoadResult:
    """Result of loading committed SourceUnit versions for an explicit episode_id."""

    schema_version: int
    status: str  # "loaded" | "grounding_unavailable"
    episode_id: str | None
    preserved_question: str
    units: tuple[object, ...]
    unit_versions: tuple[tuple[str, str], ...]
    excluded_nonmember_count: int
    reason: str
    manual_retry_allowed: bool = True


@dataclass(frozen=True)
class ReferenceResolutionResult:
    """Follow-up reference resolution scoped strictly to same-episode completed turns."""

    schema_version: int
    status: str  # "resolved" | "not_needed" | "clarification_required"
    episode_id: str
    original_question: str
    resolved_query: str
    referenced_article_ids: tuple[str, ...]
    referenced_turn_ids: tuple[str, ...]
    ambiguous_candidates: tuple[str, ...]
    clarification_prompt: str | None
    history_is_evidence: bool = False


@dataclass(frozen=True)
class RetrievedPassage:
    """Locator-aware saved passage with adjacent blocks and article caveat context."""

    passage_id: str
    article_id: str
    version_id: str
    source_kind: str
    unit_scope: str
    publisher: str
    source_url: str
    block_id: str
    block_kind: str
    text: str
    source_locator: SourceLocator
    locator_summary: str
    score: float
    adjacent_blocks: tuple[SourceBlock, ...]
    qualifying_blocks: tuple[SourceBlock, ...]
    whole_article_caveats: tuple[SourceBlock, ...]
    inert_data: bool = True


@dataclass(frozen=True)
class RetrievalResult:
    """Result of episode-scoped passage retrieval across saved SourceUnit versions."""

    schema_version: int
    status: str  # "ok" | "grounding_unavailable" | "insufficient_support" | "clarification_required"
    episode_id: str | None
    preserved_question: str
    resolved_query: str
    bound_unit_versions: tuple[tuple[str, str], ...]
    passages: tuple[RetrievedPassage, ...]
    reference_resolution: ReferenceResolutionResult | None
    reason: str
    excluded_nonmember_count: int = 0
    live_fetch_attempted: bool = False
    source_cue_audio_substituted: bool = False
    unseen_visual_inferred: bool = False


@dataclass(frozen=True)
class SettingsSnapshotBinding:
    """Immutable nonsecret Settings, model-registry, credential-source, and budget freeze."""

    schema_version: int
    settings_revision: int
    registry_revision: int
    chat_provider: str
    chat_model: str
    selected_model_status: str
    model_reason: str
    approved_chat_available: bool
    credential_source: str
    credential_status: str
    credential_revision: str
    max_calls: int
    max_input_tokens: int
    max_output_and_thinking_tokens: int
    max_usd: float
    price_revision: str | None
    binding_digest: str


@dataclass(frozen=True)
class GroundedChatRequest:
    """Immutable episode-bound request contract frozen at request start."""

    schema_version: int
    request_id: str
    attempt_id: str
    attempt_number: int
    client_idempotency_key: str
    episode_id: str | None
    question: str
    resolved_query: str
    completed_history: tuple[ChatTurn, ...]
    settings_snapshot: SettingsSnapshotBinding | None
    bound_unit_versions: tuple[tuple[str, str], ...]
    passages: tuple[RetrievedPassage, ...]
    estimated_input_tokens: int
    max_input_tokens: int
    max_output_and_thinking_tokens: int
    max_calls: int
    max_usd: float
    status: str
    dispatch_allowed: bool
    blocking_reason: str
    preserved_question: str
    deduplicated_retry: bool = False
    request_digest: str = ""


@dataclass(frozen=True)
class ValidatedChatAnswer:
    """Validated chat answer paired with TP15 support map and AnswerExplanation."""

    schema_version: int
    status: str  # "validated" | "validation_failed"
    request_id: str
    attempt_id: str
    attempt_number: int
    episode_id: str
    answer_text: str
    claims: tuple[ClaimUnit, ...]
    support_map: ValidatedSupportMap | None
    explanation: AnswerExplanation | None
    t57_receipt_digest: str
    bound_unit_versions: tuple[tuple[str, str], ...]
    cited_passages: tuple[str, ...]
    failure_reason: str
    answer_digest: str
