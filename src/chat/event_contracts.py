"""Immutable contracts for durable chat attempts, ordered events and conversation reads.

Defines the contract layer for chat attempts, event ordering, and conversation views:
- ``ChatAttemptRecord`` / ``ChatEventRecord`` are the retained, secret-free view of one
  attempt and its ordered, durable event timeline. No field can hold an API key,
  an unvalidated answer draft or raw provider reasoning.
- ``ChatConversationView`` returns completed turns (context only, never evidence), the
  failed or pending attempts with their preserved question, and ordered events.
- ``LateEventRejected`` signals that a terminal write lost the compare-and-set race.
"""

from dataclasses import dataclass

from src.chat.contracts import ChatTurn


EVENT_CONTRACT_VERSION = 1

ATTEMPT_STATES = ("running", "complete", "failed", "cancelled", "timeout", "interrupted")
TERMINAL_STATES = ("complete", "failed", "cancelled", "timeout", "interrupted")
NON_COMPLETE_TERMINAL_STATES = ("failed", "cancelled", "timeout", "interrupted")

EVENT_KINDS = ("application_event", "provider_summary")
EVENT_STAGES = (
    "request_saved",
    "evidence_loaded",
    "provider_started",
    "provider_summary",
    "provider_finished",
    "validation_started",
    "terminal",
)
EVENT_STATUSES = ("ok", "failed", "complete", "cancelled", "timeout", "interrupted")

# A provider summary is bounded plain text in its own labelled area; it is never
# citation support and never feeds the answer explanation.
MAX_PROVIDER_SUMMARY_CHARS = 2000

# Provider outcomes that end a stream without a usable answer; each is its own
# terminal reason and never persists a partial answer.
BROKEN_STREAM_OUTCOMES = frozenset({
    "incomplete_stream",
    "transport_failure",
    "protocol_failure",
    "abnormal_finish",
    "output_cap_reached",
    "cap_breached",
    "model_mismatch",
})


class ChatEventError(RuntimeError):
    """A chat attempt or event operation was refused; ``code`` is a sanitized category."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class LateEventRejected(ChatEventError):
    """A write arrived after the attempt became terminal or its generation moved on."""

    def __init__(self, code: str = "late_event_rejected"):
        super().__init__(code)


@dataclass(frozen=True)
class ChatTerminalState:
    """Terminal state and sanitized reason chosen for one attempt."""

    state: str
    reason: str


@dataclass(frozen=True)
class ChatAttemptRecord:
    """One retained attempt row. ``answer_json`` is set only for a validated ``complete``."""

    attempt_id: str
    request_id: str
    attempt_number: int
    episode_id: str
    client_idempotency_key: str
    request_digest: str
    question: str
    settings_revision: int
    registry_revision: int
    credential_revision: str
    state: str
    generation: int
    terminal_reason: str | None
    created_at_utc: str
    terminal_at_utc: str | None
    answer_json: str | None
    answer_digest: str | None
    finish_reason: str | None
    actual_provider: str | None
    actual_model: str | None
    usage_json: str | None
    actual_cost_usd: str | None

    @property
    def terminal(self) -> bool:
        return self.state != "running"


@dataclass(frozen=True)
class ChatEventRecord:
    """One durable ordered event. ``text`` exists only for ``provider_summary`` events."""

    attempt_id: str
    sequence: int
    kind: str
    stage: str
    status: str
    reason: str
    observed_at_utc: str
    text: str | None = None


@dataclass(frozen=True)
class ChatAttemptStart:
    """Result of ``start_chat_attempt``; ``created`` is False for an idempotent replay."""

    attempt: ChatAttemptRecord
    created: bool


@dataclass(frozen=True)
class ChatRetryResult:
    """Result of an explicit manual retry.

    ``attempt`` is the already-stored attempt on an idempotent replay (``deduplicated``) and
    ``None`` otherwise: a new attempt is saved only when ``run_chat_attempt`` starts it.
    """

    request: object
    attempt: ChatAttemptRecord | None
    deduplicated: bool
    blocking_reason: str


@dataclass(frozen=True)
class ChatConversationView:
    """Same-episode chat history read back from durable state."""

    episode_id: str
    completed_turns: tuple[ChatTurn, ...]
    open_attempts: tuple[ChatAttemptRecord, ...]
    events: tuple[tuple[str, tuple[ChatEventRecord, ...]], ...]
    history_complete: bool
