"""TP19 model-admission gate.

Decides whether one exact provider/model/version/API/capability tuple may be
offered for chat. The gate is pure: it never writes Settings, never enables a
call and never reads the environment. It returns an ``AdmissionDecision`` and,
only when every gate passes, a ``Settings.record_model_approval``-compatible
review dict for TP44 to persist.

Rules enforced (Design C11/C15, AC-TP19):
- ``real_article`` evidence must be ``real_saved_complete_article`` bound to a
  saved SourceUnit article/version/content sha256 and the complete-body coverage
  manifest. The saved SourceUnit is mandatory: it is rebuilt with
  ``validate_source_unit`` and must be confirmed complete, so claimed digests are
  verified rather than self-attested. Every evidence reference must carry the
  ``tp44:`` provenance scheme, and an alphanumeric-normalized deny rejects
  synthetic, probe or fixture evidence (including any separator variant of the
  F05 Gemini validation reference); that evidence never admits a pair.
- exact model/version/API/capability, a current price revision, and PASS refs for
  price, capability, adapter, cost-cap (budget), grounding, citation, PI and
  insufficiency behaviour are all required.
- OpenRouter needs its own approval reference and bindings; Gemini evidence is
  never reused for it.
- A binding change stales only the gates that depend on that binding; unaffected
  gates stay reusable.
"""

import re

from src.chat.contracts import ALLOWED_CHAT_PROVIDERS
from src.evidence_contracts import validate_source_unit
from src.chat.provider_contracts import (
    ADMISSION_GATES,
    PROVIDER_CONTRACT_VERSION,
    AdmissionDecision,
    AdmissionEvidence,
    ApprovalEvent,
    GateEvidence,
    RealArticleEvidence,
)
from src.settings import MODEL_BINDINGS


ADAPTER_REVISIONS = {
    "gemini": "tp19-direct-gemini-sse-v1",
    "openrouter": "tp19-openrouter-sse-v1",
}
GEMINI_MODEL = "gemini-3.6-flash"
REAL_ARTICLE_KIND = "real_saved_complete_article"

# Binding that stales each gate (insufficiency follows the grounding binding).
GATE_BINDINGS = {
    "real_article": ("real_article_revision",),
    "price": ("price_revision",),
    "capability": ("capability_revision", "api_endpoint", "model_version"),
    "adapter": ("adapter_revision",),
    "budget": ("budget_revision",),
    "grounding": ("grounding_revision",),
    "citation": ("citation_revision",),
    "pi": ("pi_revision",),
    "insufficiency": ("grounding_revision",),
}

# Gates persisted by Settings.record_model_approval (insufficiency is gate-only).
_REVIEW_GATES = (
    "real_article", "price", "capability", "adapter",
    "budget", "grounding", "citation", "pi",
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_OPENROUTER_MODEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._:-]*\Z")
# Markers are matched against an alphanumeric-normalized, lower-cased value so that
# separator variants such as F05_Gemini_Model_Validation or F05-Gemini-Validation match.
_SYNTHETIC_MARKERS = (
    "synthetic", "fixture", "probe", "mock", "placeholder", "sample", "f05",
)
# Positive provenance: every evidence reference must be a TP44 review artifact.
REFERENCE_SCHEME = "tp44:"


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def _digest(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _synthetic(value: object) -> bool:
    if type(value) is not str:
        return False
    normalized = re.sub(r"[^a-z0-9]", "", value.lower())
    return any(marker in normalized for marker in _SYNTHETIC_MARKERS)


def _provenance_ok(reference: object) -> bool:
    return (
        _text(reference)
        and reference.startswith(REFERENCE_SCHEME)
        and len(reference) > len(REFERENCE_SCHEME)
        and not _synthetic(reference)
    )


def _valid_gate(gate: object) -> bool:
    return (
        isinstance(gate, GateEvidence)
        and gate.verdict == "PASS"
        and _digest(gate.artifact_sha256)
        and _provenance_ok(gate.reference)
    )


def _saved_unit_reasons(article: RealArticleEvidence, saved_unit: object | None) -> list[str]:
    """Bind real-article evidence to a rebuilt, saved, complete SourceUnit (mandatory)."""
    if saved_unit is None:
        return ["real_article_saved_unit_missing"]
    try:
        unit = validate_source_unit(saved_unit)
    except (ValueError, TypeError, KeyError, AttributeError):
        return ["real_article_saved_unit_invalid"]
    reasons: list[str] = []
    if (
        unit.article_id != article.article_id
        or unit.version_id != article.version_id
        or unit.normalized_sha256 != article.content_sha256
        or unit.source_kind != article.source_kind
        or unit.unit_scope != article.unit_scope
    ):
        reasons.append("real_article_saved_unit_mismatch")
    completion = unit.completion
    if completion.confirmed_complete is not True or completion.declared_scope != unit.unit_scope:
        reasons.append("real_article_saved_unit_not_complete")
    if completion.represented_body_sha256 != article.coverage_manifest_sha256:
        reasons.append("real_article_coverage_manifest_mismatch")
    return reasons


def _real_article_reasons(article: object, saved_unit: object | None) -> list[str]:
    if not isinstance(article, RealArticleEvidence):
        return ["real_article_evidence_missing"]
    reasons: list[str] = []
    if article.evidence_kind != REAL_ARTICLE_KIND:
        reasons.append("real_article_evidence_not_real_saved_complete_article")
    if _synthetic(article.evidence_kind) or _synthetic(article.reference):
        reasons.append("synthetic_only_evidence_rejected")
    elif _text(article.reference) and not _provenance_ok(article.reference):
        reasons.append("real_article_reference_not_tp44_provenance")
    if article.verdict != "PASS":
        reasons.append("real_article_verdict_not_pass")
    for label, value in (
        ("article_id", article.article_id),
        ("version_id", article.version_id),
        ("source_kind", article.source_kind),
        ("unit_scope", article.unit_scope),
        ("reference", article.reference),
    ):
        if not _text(value):
            reasons.append(f"real_article_{label}_missing")
    for label, value in (
        ("content_sha256", article.content_sha256),
        ("coverage_manifest_sha256", article.coverage_manifest_sha256),
        ("artifact_sha256", article.artifact_sha256),
    ):
        if not _digest(value):
            reasons.append(f"real_article_{label}_invalid")
    if article.complete_body is not True:
        reasons.append("real_article_partial_body")
    reasons.extend(_saved_unit_reasons(article, saved_unit))
    return reasons


def _approval_reasons(evidence: AdmissionEvidence) -> list[str]:
    event = evidence.approval_event
    if not _text(evidence.approval_ref) or not isinstance(event, ApprovalEvent):
        return ["approval_missing"]
    reasons: list[str] = []
    if (
        type(evidence.reviewed_settings_revision) is not int
        or evidence.reviewed_settings_revision < 1
    ):
        reasons.append("reviewed_settings_revision_invalid")
    if (
        event.review_stage != "TP44"
        or event.verdict != "PASS"
        or event.approval_ref != evidence.approval_ref
        or event.reviewed_settings_revision != evidence.reviewed_settings_revision
        or not _digest(event.report_sha256)
    ):
        reasons.append("approval_event_invalid")
    return reasons


def is_supported_model(provider: object, model: object) -> bool:
    """True when the exact provider/model pair is one TP19 can ever dispatch."""
    if provider not in ALLOWED_CHAT_PROVIDERS or not _text(model):
        return False
    if provider == "gemini":
        return model == GEMINI_MODEL
    return (
        _OPENROUTER_MODEL_RE.fullmatch(model) is not None
        and not model.startswith("openrouter/")
        and not model.endswith(":online")
        and "," not in model
    )


def _model_reasons(evidence: AdmissionEvidence) -> list[str]:
    if evidence.provider not in ALLOWED_CHAT_PROVIDERS:
        return ["unsupported_provider"]
    if not _text(evidence.model):
        return ["model_missing"]
    return [] if is_supported_model(evidence.provider, evidence.model) else ["unsupported_model"]


def evaluate_model_admission(
    evidence: object,
    runtime_bindings: object,
    *,
    saved_unit: object | None = None,
) -> AdmissionDecision:
    """Evaluate admission for one provider/model pair against current runtime bindings."""

    provider = evidence.provider if isinstance(evidence, AdmissionEvidence) else "unknown"
    model = evidence.model if isinstance(evidence, AdmissionEvidence) else "unknown"

    def _decision(status, reasons, stale=(), reusable=(), review=None):
        return AdmissionDecision(
            schema_version=PROVIDER_CONTRACT_VERSION,
            status=status,
            provider=provider if type(provider) is str else "unknown",
            model=model if type(model) is str else "unknown",
            reasons=tuple(dict.fromkeys(reasons)),
            stale_gates=tuple(stale),
            reusable_gates=tuple(reusable),
            review=review,
        )

    if not isinstance(evidence, AdmissionEvidence):
        return _decision("rejected", ["admission_evidence_missing"])

    reasons = _model_reasons(evidence)

    if (
        not isinstance(runtime_bindings, dict)
        or set(runtime_bindings) != MODEL_BINDINGS
    ):
        reasons.append("runtime_bindings_invalid")
        return _decision("rejected", reasons)
    for key in sorted(MODEL_BINDINGS):
        if not _text(runtime_bindings[key]):
            reasons.append(f"runtime_binding_unset:{key}")
    reviewed = evidence.reviewed_bindings
    if not isinstance(reviewed, dict) or set(reviewed) != MODEL_BINDINGS:
        reasons.append("reviewed_bindings_invalid")
        reviewed = {}
    else:
        for key in sorted(MODEL_BINDINGS):
            if not _text(reviewed[key]):
                reasons.append(f"reviewed_binding_unset:{key}")

    expected_adapter = ADAPTER_REVISIONS.get(evidence.provider)
    if expected_adapter is not None and runtime_bindings.get("adapter_revision") != expected_adapter:
        reasons.append("adapter_revision_not_current")

    reasons.extend(_approval_reasons(evidence))
    reasons.extend(_real_article_reasons(evidence.real_article, saved_unit))
    # A synthetic validation reference (for example F05, however separated) never
    # supports admission, whether or not other evidence is present.
    for supporting in (evidence.evaluation_reference, evidence.approval_ref):
        if _synthetic(supporting):
            reasons.append("synthetic_only_evidence_rejected")
    if reviewed and (
        evidence.api_endpoint != reviewed.get("api_endpoint")
        or evidence.model_version != reviewed.get("model_version")
    ):
        reasons.append("evidence_binding_inconsistent")

    gates: dict[str, object] = {"real_article": evidence.real_article}
    for gate in ADMISSION_GATES:
        if gate == "real_article":
            continue
        value = getattr(evidence, gate)
        gates[gate] = value
        if not _valid_gate(value):
            reasons.append(f"gate_missing_or_not_pass:{gate}")

    stale: list[str] = []
    reusable: list[str] = []
    if reviewed:
        for gate in ADMISSION_GATES:
            changed = any(
                reviewed.get(binding) != runtime_bindings.get(binding)
                for binding in GATE_BINDINGS[gate]
            )
            if changed:
                stale.append(gate)
            else:
                reusable.append(gate)

    if reasons:
        return _decision("rejected", reasons, stale, reusable)
    if stale:
        return _decision("stale", [f"binding_changed:{gate}" for gate in stale], stale, reusable)

    review: dict[str, object] = {
        "decision": "approved",
        "approval_ref": evidence.approval_ref,
        "approval_event": {
            "review_stage": evidence.approval_event.review_stage,
            "verdict": evidence.approval_event.verdict,
            "reviewed_settings_revision": evidence.approval_event.reviewed_settings_revision,
            "approval_ref": evidence.approval_event.approval_ref,
            "report_sha256": evidence.approval_event.report_sha256,
        },
        "reviewed_settings_revision": evidence.reviewed_settings_revision,
        "bindings": dict(runtime_bindings),
    }
    for gate in _REVIEW_GATES:
        item = gates[gate]
        review[f"{gate}_pass_ref"] = {
            "verdict": item.verdict,
            "artifact_sha256": item.artifact_sha256,
            "reference": item.reference,
        }
    return _decision("approved", [], (), reusable, review)
