"""Immutable provider-call, stream-event, observed-result and admission contracts.

Defines the contract layer for provider call planning, streaming events, and admission:
- ``ProviderCallPlan`` binds one provider/model call to the request-start
  settings snapshot, adapter/price/credential revisions and the fixed
  1 call / 20,000 input / 2,048 output+thinking / US$0.05 budget.
- ``ProviderStreamEvent`` is the normalized answer/thought/usage/finish/error event.
- ``ObservedProviderResult`` records the actual provider, model, usage, finish
  reason, outcome and cost of one call. Its answer is an unvalidated draft.
- ``AdmissionEvidence`` / ``AdmissionDecision`` serve the model-admission gate.

No contract in this module has a secret-bearing field: API keys travel only in
the transient ``ResolvedProviderCredential`` handed to the adapter at dispatch.
"""

from dataclasses import dataclass, field


PROVIDER_CONTRACT_VERSION = 1

PROVIDER_EVENT_KINDS = frozenset({
    "answer_delta",
    "thought_summary",
    "usage",
    "finish",
    "error",
})

# Sanitized failure categories; never carry a response body, header or key.
ERROR_CATEGORIES = frozenset({
    "auth",
    "quota",
    "transport",
    "timeout",
    "price",
    "budget",
    "credential",
    "admission",
    "request",
    "protocol",
    "provider",
})

PROVIDER_OUTCOMES = frozenset({
    "complete",
    "output_cap_reached",
    "abnormal_finish",
    "incomplete_stream",
    "model_mismatch",
    "cap_breached",
    "cancelled",
    "timeout",
    "transport_failure",
    "auth_failure",
    "quota_failure",
    "provider_failure",
    "protocol_failure",
    "preflight_refused",
})

ADMISSION_STATUSES = frozenset({"approved", "rejected", "stale"})

# Admission gate names; the first eight match Settings.record_model_approval.
ADMISSION_GATES = (
    "real_article",
    "price",
    "capability",
    "adapter",
    "budget",
    "grounding",
    "citation",
    "pi",
    "insufficiency",
)


@dataclass(frozen=True)
class ProviderPrice:
    """Injected provider price evidence (USD per one million tokens).

    TP19 hardcodes no live price. A price is usable only when ``verified`` is
    ``True`` and ``price_revision`` equals the request-start snapshot revision.
    """

    price_revision: str
    input_usd_per_million_tokens: str
    output_usd_per_million_tokens: str
    verified: bool


@dataclass(frozen=True)
class ProviderUsage:
    """Observed token usage; output_tokens includes thinking tokens."""

    input_tokens: int
    output_tokens: int
    thinking_tokens: int = 0


@dataclass(frozen=True)
class ProviderCallPlan:
    """Immutable, secret-free, single-call dispatch plan frozen from a ready request."""

    schema_version: int
    allowed: bool
    refusal_category: str
    refusal_reason: str
    provider: str
    model: str
    endpoint: str
    adapter_revision: str
    price_revision: str
    credential_revision: str
    request_id: str
    attempt_id: str
    request_digest: str
    max_calls: int
    max_input_tokens: int
    max_output_and_thinking_tokens: int
    max_usd: float
    input_tokens: int
    input_usd_per_million_tokens: str
    output_usd_per_million_tokens: str
    worst_case_usd: str
    system_prompt: str
    user_prompt: str
    plan_digest: str


@dataclass(frozen=True)
class ProviderStreamEvent:
    """One normalized provider stream event."""

    sequence: int
    kind: str
    text: str = ""
    usage: ProviderUsage | None = None
    finish_reason: str = ""
    error_category: str = ""


@dataclass(frozen=True)
class ObservedProviderResult:
    """Actual provider, model, usage, finish, outcome and cost of one call.

    ``answer_draft`` is an unvalidated draft that is populated only for a
    ``complete`` outcome; TP15/TP18 validate it and TP20 owns persistence.
    """

    schema_version: int
    outcome: str
    request_id: str
    attempt_id: str
    request_digest: str
    provider: str
    requested_model: str
    actual_model: str
    adapter_revision: str
    price_revision: str
    credential_revision: str
    finish_reason: str
    usage: ProviderUsage | None
    actual_cost_usd: str
    cap_breached: bool
    error_category: str
    answer_draft: str
    thought_summary: str
    event_count: int
    http_calls: int
    validated: bool = False


@dataclass(frozen=True)
class GateEvidence:
    """One PASS gate reference with its artifact digest."""

    verdict: str
    artifact_sha256: str
    reference: str


@dataclass(frozen=True)
class RealArticleEvidence:
    """Evidence bound to a saved complete real SourceUnit article."""

    evidence_kind: str
    article_id: str
    version_id: str
    source_kind: str
    unit_scope: str
    content_sha256: str
    coverage_manifest_sha256: str
    complete_body: bool
    verdict: str
    artifact_sha256: str
    reference: str


@dataclass(frozen=True)
class ApprovalEvent:
    """TP44 approval event bound to one Settings revision."""

    review_stage: str
    verdict: str
    reviewed_settings_revision: int
    approval_ref: str
    report_sha256: str


@dataclass(frozen=True)
class AdmissionEvidence:
    """Evidence for admitting one exact provider/model/version/API/capability tuple."""

    provider: str
    model: str
    model_version: str
    api_endpoint: str
    approval_ref: str
    approval_event: ApprovalEvent | None
    reviewed_settings_revision: int
    reviewed_bindings: dict
    real_article: RealArticleEvidence | None
    price: GateEvidence | None = None
    capability: GateEvidence | None = None
    adapter: GateEvidence | None = None
    budget: GateEvidence | None = None
    grounding: GateEvidence | None = None
    citation: GateEvidence | None = None
    pi: GateEvidence | None = None
    insufficiency: GateEvidence | None = None
    evaluation_reference: str = ""


@dataclass(frozen=True)
class AdmissionDecision:
    """Admission outcome; never writes Settings or enables a call by itself."""

    schema_version: int
    status: str
    provider: str
    model: str
    reasons: tuple[str, ...]
    stale_gates: tuple[str, ...]
    reusable_gates: tuple[str, ...]
    review: dict | None = field(default=None)

    @property
    def approved(self) -> bool:
        return self.status == "approved"
