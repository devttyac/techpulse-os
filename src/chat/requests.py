"""TP18 request-start freeze, budget enforcement, retry preservation, and grounding gate.

Implements Design C09 (steps 1, 5, 6 validation boundary, 8 retry boundary)
and AC-TP18 negative regressions:
- Captures immutable SettingsSnapshotBinding at request start (no mid-flight
  mutation; fails closed on unapproved model or disabled/missing/unreadable
  credential with zero legacy env fallback and zero secret exposure).
- Enforces the 20,000 input-token complete-evidence cap before dispatch
  (input_budget_exceeded without silent truncation or headline substitution).
- Preserves original episode_id, question, and completed_history on retry with
  new attempt_id/attempt_number and client_idempotency_key deduplication.
- Enforces T57EvaluationReceipt + TP15 validate_grounded_claims() and
  AnswerExplanation on ValidatedChatAnswer (rejecting unvalidated output).
- Rejects legacy story_manifest v1, rss_summaries, takeaways/full_articles,
  ep-142 defaults, CONCEPT_EXPANSIONS, and live-source fetch attempts.
"""

from dataclasses import asdict, replace
import hashlib
import json
import math
import re
from typing import Callable

from src.chat.contracts import (
    ALLOWED_CHAT_PROVIDERS,
    ALLOWED_CREDENTIAL_SOURCES,
    ALLOWED_CREDENTIAL_STATUSES,
    ALLOWED_MODEL_STATUSES,
    CHAT_SCHEMA_VERSION,
    MAX_CHAT_CALLS,
    MAX_CHAT_INPUT_TOKENS,
    MAX_CHAT_OUTPUT_AND_THINKING_TOKENS,
    MAX_CHAT_USD,
    SECRET_FIELD_MARKERS,
    ChatTurn,
    GroundedChatRequest,
    RetrievedPassage,
    SettingsSnapshotBinding,
    ValidatedChatAnswer,
)
from src.chat.retrieval import (
    SemanticScorer,
    _is_valid_same_episode_completed_turn,
    _valid_episode_id,
    load_episode_evidence_units,
    resolve_followup_references,
    retrieve_episode_passages,
)
from src.evidence_contracts import SourceUnit, validate_source_unit
from src.generation.briefing import _check_scope_fidelity, _validate_t57_gate
from src.generation.support_contracts import (
    SUPPORT_SCHEMA_VERSION,
    AnswerExplanation,
    CitationRef,
    ClaimUnit,
    T57EvaluationReceipt,
    ValidatedSupportMap,
)
from src.generation.support_validator import ClaimVerifier, validate_grounded_claims
from src.settings import SettingsIntegrityError
from src.state_store import StoreIntegrityError


TokenCounter = Callable[[str], int]

_UNSAFE_SYNTAX_RE = re.compile(r"(?:<\s*script\b|javascript\s*:|\x00)", re.IGNORECASE)
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_SECRET_VALUE_RE = re.compile(r"(?:^AIza[0-9A-Za-z_-]{10,}|^sk-[0-9A-Za-z_-]{10,}|^Bearer\s+\S+)")
_ALLOWED_KEY_NAMED_METADATA = frozenset({
    "credential_source",
    "credential_status",
    "credential_revision",
    "key_revision",
    "client_idempotency_key",
    "api_endpoint",
})
_LEGACY_MODELS = frozenset({
    "rss-selected-evidence",
    "rss-summary-evidence",
    "rss-evidence-guard",
})
_LEGACY_CONTENT_BASES = frozenset({
    "rss_summaries",
    "rss_excerpts",
    "generic_card",
    "concept_expansions",
})
_DEFAULT_SUBSTITUTE_FIELDS = frozenset({
    "default_episode_id",
    "fallback_episode",
    "substituted_episode_id",
})


def _canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _nonempty_safe_str(value: object) -> bool:
    return (
        type(value) is str
        and bool(value.strip())
        and "\x00" not in value
        and not _UNSAFE_SYNTAX_RE.search(value)
    )


def _has_secret_leak(obj: object) -> bool:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if type(k) is str:
                kl = k.lower()
                if kl not in _ALLOWED_KEY_NAMED_METADATA and (
                    kl in SECRET_FIELD_MARKERS or "secret" in kl or "api_key" in kl or "plaintext" in kl
                ):
                    return True
            if _has_secret_leak(v):
                return True
    elif isinstance(obj, (list, tuple)):
        return any(_has_secret_leak(item) for item in obj)
    elif type(obj) is str:
        if _SECRET_VALUE_RE.search(obj.strip()):
            return True
    return False


def compute_settings_binding_digest(binding: SettingsSnapshotBinding) -> str:
    return _canonical_digest({
        "schema_version": binding.schema_version,
        "settings_revision": binding.settings_revision,
        "registry_revision": binding.registry_revision,
        "chat_provider": binding.chat_provider,
        "chat_model": binding.chat_model,
        "selected_model_status": binding.selected_model_status,
        "model_reason": binding.model_reason,
        "approved_chat_available": binding.approved_chat_available,
        "credential_source": binding.credential_source,
        "credential_status": binding.credential_status,
        "credential_revision": binding.credential_revision,
        "max_calls": binding.max_calls,
        "max_input_tokens": binding.max_input_tokens,
        "max_output_and_thinking_tokens": binding.max_output_and_thinking_tokens,
        "max_usd": binding.max_usd,
        "price_revision": binding.price_revision,
    })


def compute_request_digest(req: GroundedChatRequest) -> str:
    return _canonical_digest({
        "schema_version": req.schema_version,
        "request_id": req.request_id,
        "attempt_id": req.attempt_id,
        "attempt_number": req.attempt_number,
        "client_idempotency_key": req.client_idempotency_key,
        "episode_id": req.episode_id,
        "question": req.question,
        "resolved_query": req.resolved_query,
        "completed_history": [asdict(t) for t in req.completed_history],
        "settings_snapshot_digest": req.settings_snapshot.binding_digest if req.settings_snapshot else None,
        "bound_unit_versions": [list(pair) for pair in req.bound_unit_versions],
        "passage_ids": [p.passage_id for p in req.passages],
        "estimated_input_tokens": req.estimated_input_tokens,
        "max_input_tokens": req.max_input_tokens,
        "max_output_and_thinking_tokens": req.max_output_and_thinking_tokens,
        "max_calls": req.max_calls,
        "max_usd": req.max_usd,
        "status": req.status,
        "dispatch_allowed": req.dispatch_allowed,
        "blocking_reason": req.blocking_reason,
        "preserved_question": req.preserved_question,
        "deduplicated_retry": req.deduplicated_retry,
    })


def compute_answer_digest(ans: ValidatedChatAnswer) -> str:
    return _canonical_digest({
        "schema_version": ans.schema_version,
        "status": ans.status,
        "request_id": ans.request_id,
        "attempt_id": ans.attempt_id,
        "attempt_number": ans.attempt_number,
        "episode_id": ans.episode_id,
        "answer_text": ans.answer_text,
        "claims": [asdict(c) for c in ans.claims],
        "support_map_digest": ans.support_map.support_map_digest if ans.support_map else None,
        "explanation": asdict(ans.explanation) if ans.explanation else None,
        "t57_receipt_digest": ans.t57_receipt_digest,
        "bound_unit_versions": [list(pair) for pair in ans.bound_unit_versions],
        "cited_passages": list(ans.cited_passages),
        "failure_reason": ans.failure_reason,
    })


def _fail_closed_snapshot(
    *,
    settings_revision: int = 0,
    registry_revision: int = 0,
    chat_provider: str = "gemini",
    chat_model: str = "gemini-3.6-flash",
    selected_model_status: str = "unavailable",
    model_reason: str = "settings_unavailable",
    credential_source: str = "unreadable",
    credential_status: str = "unreadable",
    credential_revision: str = "unreadable",
    price_revision: str | None = None,
) -> SettingsSnapshotBinding:
    binding = SettingsSnapshotBinding(
        schema_version=CHAT_SCHEMA_VERSION,
        settings_revision=settings_revision,
        registry_revision=registry_revision,
        chat_provider=chat_provider,
        chat_model=chat_model,
        selected_model_status=selected_model_status,
        model_reason=model_reason,
        approved_chat_available=False,
        credential_source=credential_source,
        credential_status=credential_status,
        credential_revision=credential_revision,
        max_calls=MAX_CHAT_CALLS,
        max_input_tokens=MAX_CHAT_INPUT_TOKENS,
        max_output_and_thinking_tokens=MAX_CHAT_OUTPUT_AND_THINKING_TOKENS,
        max_usd=MAX_CHAT_USD,
        price_revision=price_revision,
        binding_digest="",
    )
    return replace(binding, binding_digest=compute_settings_binding_digest(binding))


def snapshot_chat_settings(
    settings_source: object,
    *,
    credential_override: dict | None = None,
    price_revision: str | None = None,
) -> SettingsSnapshotBinding:
    """Capture an immutable nonsecret Settings, registry, credential, and budget snapshot."""
    if credential_override is not None and (
        not isinstance(credential_override, dict) or _has_secret_leak(credential_override)
    ):
        return _fail_closed_snapshot(
            model_reason="invalid_or_secret_bearing_credential_override",
            credential_source="unreadable",
            credential_status="invalid",
            credential_revision="invalid",
        )

    payload: object = settings_source
    if hasattr(settings_source, "read") and callable(getattr(settings_source, "read")):
        try:
            payload = settings_source.read()
        except (SettingsIntegrityError, StoreIntegrityError, OSError, ValueError, TypeError, AttributeError):
            return _fail_closed_snapshot(model_reason="settings_read_failed")

    if not isinstance(payload, dict):
        return _fail_closed_snapshot(model_reason="settings_payload_invalid")

    if _has_secret_leak(payload):
        return _fail_closed_snapshot(
            model_reason="secret_bearing_settings_payload_rejected",
            credential_source="unreadable",
            credential_status="invalid",
            credential_revision="invalid",
        )

    settings_rev = payload.get("revision")
    registry_rev = payload.get("registry_revision")
    config = payload.get("config")
    if (
        type(settings_rev) is not int
        or settings_rev < 1
        or type(registry_rev) is not int
        or registry_rev < 1
        or not isinstance(config, dict)
    ):
        return _fail_closed_snapshot(model_reason="settings_revision_or_config_invalid")

    chat_provider = config.get("chat_provider")
    chat_model = config.get("chat_model")
    if type(chat_provider) is not str or chat_provider not in ALLOWED_CHAT_PROVIDERS:
        return _fail_closed_snapshot(
            settings_revision=settings_rev,
            registry_revision=registry_rev,
            chat_provider=str(chat_provider) if type(chat_provider) is str else "unknown",
            chat_model=str(chat_model) if type(chat_model) is str else "unknown",
            model_reason="unsupported_chat_provider",
        )
    if not _nonempty_safe_str(chat_model):
        return _fail_closed_snapshot(
            settings_revision=settings_rev,
            registry_revision=registry_rev,
            chat_provider=chat_provider,
            chat_model="unknown",
            model_reason="invalid_chat_model",
        )

    selected_status = payload.get("selected_model_status", "disabled")
    if type(selected_status) is not str or selected_status not in ALLOWED_MODEL_STATUSES:
        selected_status = "unavailable"
    approved_flag = payload.get("approved_chat_available", False)
    if type(approved_flag) is not bool:
        approved_flag = False

    model_reason = "unapproved"
    resolved_price_rev: str | None = None
    max_calls = MAX_CHAT_CALLS
    max_input = MAX_CHAT_INPUT_TOKENS
    max_output = MAX_CHAT_OUTPUT_AND_THINKING_TOKENS
    max_usd = MAX_CHAT_USD
    budget_valid = True

    registry = payload.get("model_registry")
    matched_entry = None
    if isinstance(registry, list):
        for entry in registry:
            if (
                isinstance(entry, dict)
                and entry.get("provider") == chat_provider
                and entry.get("model") == chat_model
            ):
                matched_entry = entry
                break

    if matched_entry is None:
        approved_flag = False
        selected_status = "disabled"
        model_reason = "unapproved"
        budget_valid = False
    else:
        if type(matched_entry.get("reason")) is str and matched_entry["reason"].strip():
            model_reason = matched_entry["reason"].strip()
        entry_status = matched_entry.get("status")
        entry_approval = matched_entry.get("approval_status")
        if entry_status != "approved" or entry_approval != "approved":
            approved_flag = False
            if selected_status == "approved":
                selected_status = entry_status if entry_status in ALLOWED_MODEL_STATUSES else "disabled"
                model_reason = "registry_entry_not_approved"

        bindings = matched_entry.get("current_bindings")
        cand_price = bindings.get("price_revision") if isinstance(bindings, dict) else None
        if not isinstance(bindings, dict) or not _nonempty_safe_str(cand_price):
            resolved_price_rev = None
            approved_flag = False
            if model_reason == "unapproved" or entry_status == "approved":
                model_reason = "price_revision_missing_or_unverified"
        elif price_revision is not None and (
            not _nonempty_safe_str(price_revision) or price_revision.strip() != cand_price.strip()
        ):
            resolved_price_rev = None
            approved_flag = False
            model_reason = "price_revision_mismatch"
        else:
            resolved_price_rev = cand_price.strip()

        budget = matched_entry.get("budget")
        if not isinstance(budget, dict):
            budget_valid = False
            approved_flag = False
            model_reason = "invalid_model_budget_ceiling"
        else:
            bc = budget.get("max_calls")
            bi = budget.get("max_input_tokens")
            bo = budget.get("max_output_and_thinking_tokens")
            bu = budget.get("max_usd")
            if (
                type(bc) is not int
                or type(bi) is not int
                or type(bo) is not int
                or type(bu) not in (int, float)
                or type(bu) is bool
                or not math.isfinite(bu)
                or bc != MAX_CHAT_CALLS
                or bi != MAX_CHAT_INPUT_TOKENS
                or bo != MAX_CHAT_OUTPUT_AND_THINKING_TOKENS
                or float(bu) != MAX_CHAT_USD
            ):
                budget_valid = False
                approved_flag = False
                model_reason = "invalid_model_budget_ceiling"

    creds = payload.get("provider_credentials")
    cred_info = {}
    if credential_override is not None:
        cred_info = credential_override
    elif isinstance(creds, dict) and isinstance(creds.get(chat_provider), dict):
        cred_info = creds[chat_provider]

    cred_source = cred_info.get("source", "unconfigured")
    cred_status = cred_info.get("status", "missing")
    if type(cred_source) is not str or cred_source not in ALLOWED_CREDENTIAL_SOURCES:
        cred_source = "unreadable"
    if type(cred_status) is not str or cred_status not in ALLOWED_CREDENTIAL_STATUSES:
        cred_status = "unreadable"

    raw_cred_rev = cred_info.get("credential_revision")
    if _nonempty_safe_str(raw_cred_rev):
        cred_rev = raw_cred_rev.strip()
    else:
        cred_rev = f"{chat_provider}:{cred_source}:{cred_status}:rev-{settings_rev}"

    if not budget_valid:
        approved_flag = False

    binding = SettingsSnapshotBinding(
        schema_version=CHAT_SCHEMA_VERSION,
        settings_revision=settings_rev,
        registry_revision=registry_rev,
        chat_provider=chat_provider,
        chat_model=chat_model,
        selected_model_status=selected_status,
        model_reason=model_reason,
        approved_chat_available=approved_flag,
        credential_source=cred_source,
        credential_status=cred_status,
        credential_revision=cred_rev,
        max_calls=max_calls,
        max_input_tokens=max_input,
        max_output_and_thinking_tokens=max_output,
        max_usd=max_usd,
        price_revision=resolved_price_rev,
        binding_digest="",
    )
    return replace(binding, binding_digest=compute_settings_binding_digest(binding))


def _evaluate_dispatch_gate(snapshot: object) -> tuple[bool, str]:
    if not isinstance(snapshot, SettingsSnapshotBinding):
        return False, "missing_settings_snapshot"
    if snapshot.binding_digest != compute_settings_binding_digest(snapshot):
        return False, "settings_snapshot_digest_mismatch"
    if snapshot.chat_provider not in ALLOWED_CHAT_PROVIDERS:
        return False, "unsupported_chat_provider"
    if not _nonempty_safe_str(snapshot.chat_model):
        return False, "invalid_chat_model"
    if (
        type(snapshot.max_calls) is not int
        or type(snapshot.max_input_tokens) is not int
        or type(snapshot.max_output_and_thinking_tokens) is not int
        or type(snapshot.max_usd) not in (int, float)
        or type(snapshot.max_usd) is bool
        or not math.isfinite(snapshot.max_usd)
        or snapshot.max_calls != MAX_CHAT_CALLS
        or snapshot.max_input_tokens != MAX_CHAT_INPUT_TOKENS
        or snapshot.max_output_and_thinking_tokens != MAX_CHAT_OUTPUT_AND_THINKING_TOKENS
        or float(snapshot.max_usd) != MAX_CHAT_USD
    ):
        return False, "invalid_budget_bounds"
    if snapshot.selected_model_status != "approved" or snapshot.approved_chat_available is not True:
        return False, f"model_not_approved:{snapshot.selected_model_status}:{snapshot.model_reason}"
    if not _nonempty_safe_str(snapshot.price_revision):
        return False, "price_revision_missing_or_unverified"
    if snapshot.credential_source not in ("managed", "environment", "keygate"):
        return False, f"credential_blocked:{snapshot.credential_source}:{snapshot.credential_status}"
    if snapshot.credential_status not in ("configured", "present_unverified"):
        return False, f"credential_blocked:{snapshot.credential_source}:{snapshot.credential_status}"
    if not _nonempty_safe_str(snapshot.credential_revision):
        return False, "credential_revision_missing"
    return True, ""


def _estimate_request_input_tokens(
    units: tuple[SourceUnit, ...],
    resolved_query: str,
    completed_history: tuple[ChatTurn, ...],
    *,
    token_counter: TokenCounter | None = None,
) -> tuple[int | None, str]:
    parts: list[str] = [resolved_query]
    for turn in completed_history:
        parts.append(turn.question)
        parts.append(turn.answer)
    for unit in units:
        parts.append(f"{unit.article_id} {unit.version_id} {unit.publication.publisher}")
        for blk in unit.blocks:
            parts.append(blk.text)
    combined = "\n".join(parts)

    if token_counter is not None:
        if not callable(token_counter):
            return None, "invalid_token_counter"
        try:
            counted = token_counter(combined)
        except Exception:
            return None, "token_counter_failed"
        if type(counted) is not int or counted < 0:
            return None, "invalid_token_count"
        return counted, ""

    words = len(combined.split())
    utf8_chunks = (len(combined.encode("utf-8")) + 3) // 4
    return max(1, words, utf8_chunks) + 32, ""


def _finalize_request(req: GroundedChatRequest) -> GroundedChatRequest:
    return replace(req, request_digest=compute_request_digest(req))


def build_grounded_chat_request(
    *,
    request_id: object,
    episode_id: object,
    question: object,
    state_store: object,
    evidence_store: object,
    settings_source: object,
    completed_history: tuple[ChatTurn, ...] | list[ChatTurn] = (),
    attempt_id: object = None,
    attempt_number: int = 1,
    client_idempotency_key: object = None,
    top_k: int = 5,
    semantic_scorer: SemanticScorer | None = None,
    credential_override: dict | None = None,
    price_revision: str | None = None,
    candidate_units: tuple | list = (),
    token_counter: TokenCounter | None = None,
) -> GroundedChatRequest:
    """Build an immutable request-start grounded chat request with all C09 guards."""
    snapshot = snapshot_chat_settings(
        settings_source,
        credential_override=credential_override,
        price_revision=price_revision,
    )
    preserved_q = question.strip() if type(question) is str and "\x00" not in question else ""
    ep_id = _valid_episode_id(episode_id)

    def _reject(
        status: str,
        reason: str,
        *,
        req_id: str,
        att_id: str,
        att_num: int,
        idem_key: str,
        resolved_q: str = "",
        history: tuple[ChatTurn, ...] = (),
        bound_versions: tuple[tuple[str, str], ...] = (),
        passages: tuple[RetrievedPassage, ...] = (),
        est_tokens: int = 0,
    ) -> GroundedChatRequest:
        return _finalize_request(
            GroundedChatRequest(
                schema_version=CHAT_SCHEMA_VERSION,
                request_id=req_id,
                attempt_id=att_id,
                attempt_number=att_num,
                client_idempotency_key=idem_key,
                episode_id=ep_id,
                question=preserved_q,
                resolved_query=resolved_q or preserved_q,
                completed_history=history,
                settings_snapshot=snapshot,
                bound_unit_versions=bound_versions,
                passages=passages,
                estimated_input_tokens=est_tokens,
                max_input_tokens=MAX_CHAT_INPUT_TOKENS,
                max_output_and_thinking_tokens=MAX_CHAT_OUTPUT_AND_THINKING_TOKENS,
                max_calls=MAX_CHAT_CALLS,
                max_usd=MAX_CHAT_USD,
                status=status,
                dispatch_allowed=False,
                blocking_reason=reason,
                preserved_question=preserved_q,
                deduplicated_retry=False,
                request_digest="",
            )
        )

    valid_att_num = attempt_number if (type(attempt_number) is int and attempt_number >= 1) else 1
    safe_req_id = request_id.strip() if _nonempty_safe_str(request_id) else "invalid-request"
    safe_att_id = (
        attempt_id.strip()
        if _nonempty_safe_str(attempt_id)
        else (f"{safe_req_id}:attempt-{valid_att_num}" if attempt_id is None else "invalid-attempt")
    )
    safe_idem = (
        client_idempotency_key.strip()
        if _nonempty_safe_str(client_idempotency_key)
        else (f"idem:{safe_req_id}:{valid_att_num}" if client_idempotency_key is None else "invalid-idem")
    )

    if not _nonempty_safe_str(request_id):
        return _reject("invalid_request", "invalid_request_id", req_id=safe_req_id, att_id=safe_att_id, att_num=valid_att_num, idem_key=safe_idem)
    if type(attempt_number) is not int or attempt_number < 1:
        return _reject("invalid_request", "invalid_attempt_number", req_id=safe_req_id, att_id=safe_att_id, att_num=valid_att_num, idem_key=safe_idem)
    if attempt_id is not None and not _nonempty_safe_str(attempt_id):
        return _reject("invalid_request", "invalid_attempt_id", req_id=safe_req_id, att_id=safe_att_id, att_num=valid_att_num, idem_key=safe_idem)
    if client_idempotency_key is not None and not _nonempty_safe_str(client_idempotency_key):
        return _reject("invalid_request", "invalid_client_idempotency_key", req_id=safe_req_id, att_id=safe_att_id, att_num=valid_att_num, idem_key=safe_idem)
    if type(top_k) is not int or top_k < 1:
        return _reject("invalid_request", "invalid_top_k", req_id=safe_req_id, att_id=safe_att_id, att_num=valid_att_num, idem_key=safe_idem)
    if type(question) is not str or not question.strip() or "\x00" in question:
        return _reject("invalid_request", "empty_or_invalid_question", req_id=safe_req_id, att_id=safe_att_id, att_num=valid_att_num, idem_key=safe_idem)
    if not isinstance(completed_history, (tuple, list)):
        return _reject("invalid_request", "invalid_history_container", req_id=safe_req_id, att_id=safe_att_id, att_num=valid_att_num, idem_key=safe_idem)
    for item in completed_history:
        if not isinstance(item, ChatTurn) or type(item.completed) is not bool or type(item.turn_index) is not int:
            return _reject("invalid_request", "invalid_chat_turn", req_id=safe_req_id, att_id=safe_att_id, att_num=valid_att_num, idem_key=safe_idem)

    same_ep_history = tuple(
        item for item in completed_history
        if ep_id is not None and _is_valid_same_episode_completed_turn(item, ep_id)
    )

    load_result = load_episode_evidence_units(
        state_store,
        evidence_store,
        episode_id,
        question=preserved_q,
        candidate_units=candidate_units,
    )
    if load_result.status != "loaded":
        return _reject(
            "grounding_unavailable",
            load_result.reason,
            req_id=safe_req_id,
            att_id=safe_att_id,
            att_num=valid_att_num,
            idem_key=safe_idem,
            history=same_ep_history,
        )

    assert ep_id is not None
    ref_result = resolve_followup_references(preserved_q, ep_id, same_ep_history)
    if ref_result.status == "clarification_required":
        return _reject(
            "clarification_required",
            ref_result.clarification_prompt or "clarification_required",
            req_id=safe_req_id,
            att_id=safe_att_id,
            att_num=valid_att_num,
            idem_key=safe_idem,
            resolved_q=ref_result.resolved_query,
            history=same_ep_history,
            bound_versions=load_result.unit_versions,
        )

    retrieval = retrieve_episode_passages(
        load_result.units,
        ref_result.resolved_query,
        top_k=top_k,
        semantic_scorer=semantic_scorer,
        episode_id=ep_id,
        reference_resolution=ref_result,
    )
    if retrieval.status != "ok":
        return _reject(
            retrieval.status,
            retrieval.reason,
            req_id=safe_req_id,
            att_id=safe_att_id,
            att_num=valid_att_num,
            idem_key=safe_idem,
            resolved_q=ref_result.resolved_query,
            history=same_ep_history,
            bound_versions=load_result.unit_versions,
        )

    est_tokens, tok_err = _estimate_request_input_tokens(
        load_result.units,
        ref_result.resolved_query,
        same_ep_history,
        token_counter=token_counter,
    )
    if est_tokens is None:
        return _reject(
            "invalid_request",
            tok_err,
            req_id=safe_req_id,
            att_id=safe_att_id,
            att_num=valid_att_num,
            idem_key=safe_idem,
            resolved_q=ref_result.resolved_query,
            history=same_ep_history,
            bound_versions=load_result.unit_versions,
            passages=retrieval.passages,
        )

    if est_tokens > MAX_CHAT_INPUT_TOKENS:
        return _reject(
            "input_budget_exceeded",
            f"input_tokens_exceed_{MAX_CHAT_INPUT_TOKENS}_cap",
            req_id=safe_req_id,
            att_id=safe_att_id,
            att_num=valid_att_num,
            idem_key=safe_idem,
            resolved_q=ref_result.resolved_query,
            history=same_ep_history,
            bound_versions=load_result.unit_versions,
            passages=retrieval.passages,
            est_tokens=est_tokens,
        )

    dispatch_ok, gate_reason = _evaluate_dispatch_gate(snapshot)
    if not dispatch_ok:
        return _reject(
            "dispatch_blocked",
            gate_reason,
            req_id=safe_req_id,
            att_id=safe_att_id,
            att_num=valid_att_num,
            idem_key=safe_idem,
            resolved_q=ref_result.resolved_query,
            history=same_ep_history,
            bound_versions=load_result.unit_versions,
            passages=retrieval.passages,
            est_tokens=est_tokens,
        )

    return _finalize_request(
        GroundedChatRequest(
            schema_version=CHAT_SCHEMA_VERSION,
            request_id=safe_req_id,
            attempt_id=safe_att_id,
            attempt_number=valid_att_num,
            client_idempotency_key=safe_idem,
            episode_id=ep_id,
            question=preserved_q,
            resolved_query=ref_result.resolved_query,
            completed_history=same_ep_history,
            settings_snapshot=snapshot,
            bound_unit_versions=load_result.unit_versions,
            passages=retrieval.passages,
            estimated_input_tokens=est_tokens,
            max_input_tokens=MAX_CHAT_INPUT_TOKENS,
            max_output_and_thinking_tokens=MAX_CHAT_OUTPUT_AND_THINKING_TOKENS,
            max_calls=MAX_CHAT_CALLS,
            max_usd=MAX_CHAT_USD,
            status="ready",
            dispatch_allowed=True,
            blocking_reason="",
            preserved_question=preserved_q,
            deduplicated_retry=False,
            request_digest="",
        )
    )


def retry_grounded_chat_request(
    prior_request: object,
    *,
    new_attempt_id: object,
    settings_source: object = None,
    client_idempotency_key: object = None,
    existing_attempts: tuple | list = (),
    credential_override: dict | None = None,
    price_revision: str | None = None,
) -> GroundedChatRequest:
    """Create a manual retry request preserving episode_id, question, and history."""
    if not isinstance(prior_request, GroundedChatRequest):
        return _finalize_request(
            GroundedChatRequest(
                schema_version=CHAT_SCHEMA_VERSION,
                request_id="invalid-request",
                attempt_id="invalid-attempt",
                attempt_number=1,
                client_idempotency_key="invalid-idem",
                episode_id=None,
                question="",
                resolved_query="",
                completed_history=(),
                settings_snapshot=None,
                bound_unit_versions=(),
                passages=(),
                estimated_input_tokens=0,
                max_input_tokens=MAX_CHAT_INPUT_TOKENS,
                max_output_and_thinking_tokens=MAX_CHAT_OUTPUT_AND_THINKING_TOKENS,
                max_calls=MAX_CHAT_CALLS,
                max_usd=MAX_CHAT_USD,
                status="invalid_request",
                dispatch_allowed=False,
                blocking_reason="invalid_prior_request",
                preserved_question="",
                deduplicated_retry=False,
                request_digest="",
            )
        )

    if (
        type(prior_request.attempt_number) is not int
        or prior_request.attempt_number < 1
        or prior_request.request_digest != compute_request_digest(prior_request)
        or (
            prior_request.settings_snapshot is not None
            and prior_request.settings_snapshot.binding_digest
            != compute_settings_binding_digest(prior_request.settings_snapshot)
        )
    ):
        return _finalize_request(
            replace(
                prior_request,
                status="invalid_request",
                dispatch_allowed=False,
                blocking_reason="tampered_or_invalid_prior_request",
                deduplicated_retry=False,
                request_digest="",
            )
        )

    next_attempt_num = prior_request.attempt_number + 1
    if not _nonempty_safe_str(new_attempt_id) or new_attempt_id.strip() == prior_request.attempt_id:
        return _finalize_request(
            replace(
                prior_request,
                status="invalid_request",
                dispatch_allowed=False,
                blocking_reason="invalid_retry_attempt_id",
                deduplicated_retry=False,
                request_digest="",
            )
        )
    att_id = new_attempt_id.strip()

    if client_idempotency_key is None:
        idem_key = f"idem:{prior_request.request_id}:{next_attempt_num}"
    elif _nonempty_safe_str(client_idempotency_key):
        idem_key = client_idempotency_key.strip()
    else:
        return _finalize_request(
            replace(
                prior_request,
                attempt_id=att_id,
                attempt_number=next_attempt_num,
                status="invalid_request",
                dispatch_allowed=False,
                blocking_reason="invalid_client_idempotency_key",
                deduplicated_retry=False,
                request_digest="",
            )
        )

    if isinstance(existing_attempts, (tuple, list)):
        for existing in existing_attempts:
            if isinstance(existing, GroundedChatRequest) and existing.request_id == prior_request.request_id:
                if existing.client_idempotency_key == idem_key or existing.attempt_id == att_id:
                    return _finalize_request(
                        replace(
                            existing,
                            deduplicated_retry=True,
                            dispatch_allowed=False,
                            blocking_reason="duplicate_client_idempotency_key",
                            request_digest="",
                        )
                    )
            elif (
                isinstance(existing, tuple)
                and len(existing) == 2
                and (existing[0] == att_id or existing[1] == idem_key)
            ):
                return _finalize_request(
                    replace(
                        prior_request,
                        attempt_id=att_id,
                        attempt_number=next_attempt_num,
                        client_idempotency_key=idem_key,
                        deduplicated_retry=True,
                        dispatch_allowed=False,
                        blocking_reason="duplicate_client_idempotency_key",
                        request_digest="",
                    )
                )

    snapshot = (
        snapshot_chat_settings(
            settings_source,
            credential_override=credential_override,
            price_revision=price_revision,
        )
        if settings_source is not None
        else prior_request.settings_snapshot
    )

    if prior_request.status in ("grounding_unavailable", "insufficient_support", "clarification_required", "invalid_request"):
        status = prior_request.status
        dispatch_ok = False
        reason = prior_request.blocking_reason
    elif prior_request.estimated_input_tokens > MAX_CHAT_INPUT_TOKENS:
        status = "input_budget_exceeded"
        dispatch_ok = False
        reason = f"input_tokens_exceed_{MAX_CHAT_INPUT_TOKENS}_cap"
    else:
        dispatch_ok, gate_reason = _evaluate_dispatch_gate(snapshot)
        status = "ready" if dispatch_ok else "dispatch_blocked"
        reason = "" if dispatch_ok else gate_reason

    return _finalize_request(
        GroundedChatRequest(
            schema_version=CHAT_SCHEMA_VERSION,
            request_id=prior_request.request_id,
            attempt_id=att_id,
            attempt_number=next_attempt_num,
            client_idempotency_key=idem_key,
            episode_id=prior_request.episode_id,
            question=prior_request.question,
            resolved_query=prior_request.resolved_query,
            completed_history=prior_request.completed_history,
            settings_snapshot=snapshot,
            bound_unit_versions=prior_request.bound_unit_versions,
            passages=prior_request.passages,
            estimated_input_tokens=prior_request.estimated_input_tokens,
            max_input_tokens=MAX_CHAT_INPUT_TOKENS,
            max_output_and_thinking_tokens=MAX_CHAT_OUTPUT_AND_THINKING_TOKENS,
            max_calls=MAX_CHAT_CALLS,
            max_usd=MAX_CHAT_USD,
            status=status,
            dispatch_allowed=dispatch_ok,
            blocking_reason=reason,
            preserved_question=prior_request.preserved_question,
            deduplicated_retry=False,
            request_digest="",
        )
    )


def validate_grounded_chat_answer(
    *,
    request: object,
    units: tuple[SourceUnit, ...] | list[SourceUnit],
    answer_text: object,
    claims: tuple[ClaimUnit, ...] | list[ClaimUnit],
    output_sentences: tuple[str, ...] | list[str],
    claim_verifier: ClaimVerifier,
    t57_receipt: object,
    interpretation_claims: tuple[ClaimUnit, ...] = (),
    uncertainty_claims: tuple[ClaimUnit, ...] = (),
    require_human_frozen_t57: bool = False,
    thought_summary: object = None,
    explanation_derived_from_thought_summary: bool = False,
) -> ValidatedChatAnswer:
    """Validate draft chat answer via T57 gate + TP15 support validation before completion."""
    req_id = request.request_id if isinstance(request, GroundedChatRequest) and _nonempty_safe_str(request.request_id) else "unknown"
    att_id = request.attempt_id if isinstance(request, GroundedChatRequest) and _nonempty_safe_str(request.attempt_id) else "unknown"
    att_num = request.attempt_number if isinstance(request, GroundedChatRequest) and type(request.attempt_number) is int and request.attempt_number >= 1 else 1
    ep_id = request.episode_id if isinstance(request, GroundedChatRequest) and type(request.episode_id) is str else ""
    bound_versions = request.bound_unit_versions if isinstance(request, GroundedChatRequest) and type(request.bound_unit_versions) is tuple else ()

    def _fail(reason: str, *, support_map: ValidatedSupportMap | None = None) -> ValidatedChatAnswer:
        t57_dig = (
            t57_receipt.receipt_digest
            if isinstance(t57_receipt, T57EvaluationReceipt) and type(t57_receipt.receipt_digest) is str
            else ""
        )
        ans = ValidatedChatAnswer(
            schema_version=CHAT_SCHEMA_VERSION,
            status="validation_failed",
            request_id=req_id,
            attempt_id=att_id,
            attempt_number=att_num,
            episode_id=ep_id,
            answer_text="",
            claims=(),
            support_map=support_map,
            explanation=None,
            t57_receipt_digest=t57_dig,
            bound_unit_versions=bound_versions,
            cited_passages=(),
            failure_reason=reason,
            answer_digest="",
        )
        return replace(ans, answer_digest=compute_answer_digest(ans))

    # Upfront strict bool checks
    if type(require_human_frozen_t57) is not bool:
        return _fail("invalid_require_human_frozen_t57")
    if type(explanation_derived_from_thought_summary) is not bool:
        return _fail("invalid_thought_summary_flag")
    if explanation_derived_from_thought_summary:
        return _fail("explanation_cannot_derive_from_thought_summary")
    if thought_summary is not None and not _nonempty_safe_str(thought_summary):
        return _fail("invalid_thought_summary")

    if not isinstance(request, GroundedChatRequest):
        return _fail("invalid_chat_request")
    if (
        type(request.attempt_number) is not int
        or request.attempt_number < 1
        or request.request_digest != compute_request_digest(request)
    ):
        return _fail("tampered_or_invalid_request_digest")
    if not _valid_episode_id(request.episode_id):
        return _fail("missing_or_invalid_episode_id")
    if request.status != "ready" or request.dispatch_allowed is not True:
        return _fail(f"request_not_dispatch_ready:{request.status}")
    gate_ok, gate_reason = _evaluate_dispatch_gate(request.settings_snapshot)
    if not gate_ok:
        return _fail(gate_reason)

    t57_ok, t57_reason = _validate_t57_gate(
        t57_receipt, require_human_frozen_t57=require_human_frozen_t57
    )
    if not t57_ok:
        return _fail(t57_reason)

    if not _nonempty_safe_str(answer_text):
        return _fail("unsafe_or_empty_answer_text")
    assert type(answer_text) is str
    if not isinstance(claims, (tuple, list)) or not claims:
        return _fail("unvalidated_nonempty_output_without_claims")
    if not isinstance(output_sentences, (tuple, list)) or not output_sentences:
        return _fail("unvalidated_nonempty_output_without_sentences")
    if any(not _nonempty_safe_str(s) for s in output_sentences):
        return _fail("unsafe_or_empty_output_sentence")
    if " ".join(answer_text.split()) != " ".join(s.strip() for s in output_sentences):
        return _fail("answer_text_contains_unvalidated_or_mismatched_sentences")

    if not isinstance(units, (tuple, list)) or not units:
        return _fail("missing_bound_source_units")
    validated_units: list[SourceUnit] = []
    unit_map: dict[tuple[str, str], SourceUnit] = {}
    for item in units:
        if not isinstance(item, SourceUnit):
            return _fail("invalid_source_unit")
        try:
            u = validate_source_unit(item)
        except ValueError:
            return _fail("invalid_source_unit")
        key = (u.article_id, u.version_id)
        if key in unit_map:
            return _fail("duplicate_source_unit")
        unit_map[key] = u
        validated_units.append(u)

    if set(unit_map.keys()) != set(request.bound_unit_versions):
        return _fail("bound_unit_version_mismatch")

    for unit in validated_units:
        scope_err = _check_scope_fidelity(unit, answer_text, "answer_text")
        if scope_err:
            return _fail(scope_err)

    for group_label, claim_seq in (
        ("claims", claims),
        ("interpretation_claims", interpretation_claims),
        ("uncertainty_claims", uncertainty_claims),
    ):
        if not isinstance(claim_seq, (tuple, list)):
            return _fail(f"invalid_{group_label}_container")
        for c in claim_seq:
            if not isinstance(c, ClaimUnit) or type(c.citations) is not tuple or not c.citations:
                return _fail(f"invalid_claim_in_{group_label}")
            for unit in validated_units:
                scope_err = _check_scope_fidelity(unit, c.claim_text, c.claim_id or group_label)
                if scope_err:
                    return _fail(scope_err)
            for ref in c.citations:
                if not isinstance(ref, CitationRef):
                    return _fail("invalid_citation_ref")
                if (ref.article_id, ref.version_id) not in unit_map:
                    return _fail("citation_outside_bound_episode_units")

    support_map = validate_grounded_claims(
        tuple(validated_units),
        tuple(claims),
        tuple(s.strip() for s in output_sentences),
        claim_verifier,
        interpretation_claims=tuple(interpretation_claims),
        uncertainty_claims=tuple(uncertainty_claims),
    )
    if not support_map.valid or support_map.withheld or support_map.explanation is None:
        reason = ";".join(support_map.failure_reasons) if support_map.failure_reasons else "support_validation_failed"
        return _fail(reason, support_map=support_map)

    exp = support_map.explanation
    if (
        not isinstance(exp, AnswerExplanation)
        or not exp.evidence_support
        or not _nonempty_safe_str(exp.interpretation)
        or not _nonempty_safe_str(exp.uncertainty)
        or exp.derived_from_thought_summary is not False
    ):
        return _fail("invalid_answer_explanation", support_map=support_map)

    cited_passages = tuple(
        dict.fromkeys(
            ref.passage_id
            for c in support_map.claims
            for ref in c.citations
        )
    )
    assert isinstance(t57_receipt, T57EvaluationReceipt)
    ans = ValidatedChatAnswer(
        schema_version=CHAT_SCHEMA_VERSION,
        status="validated",
        request_id=request.request_id,
        attempt_id=request.attempt_id,
        attempt_number=request.attempt_number,
        episode_id=request.episode_id,
        answer_text=answer_text.strip(),
        claims=support_map.claims,
        support_map=support_map,
        explanation=exp,
        t57_receipt_digest=t57_receipt.receipt_digest,
        bound_unit_versions=request.bound_unit_versions,
        cited_passages=cited_passages,
        failure_reason="",
        answer_digest="",
    )
    return replace(ans, answer_digest=compute_answer_digest(ans))


def _verify_support_map_digest(support_map: ValidatedSupportMap) -> bool:
    if (
        not isinstance(support_map, ValidatedSupportMap)
        or type(support_map.schema_version) is not int
        or support_map.schema_version != SUPPORT_SCHEMA_VERSION
        or support_map.valid is not True
        or support_map.withheld is not False
        or not isinstance(support_map.explanation, AnswerExplanation)
    ):
        return False
    core = {
        "schema_version": support_map.schema_version,
        "valid": True,
        "withheld": False,
        "bound_unit_versions": [list(pair) for pair in support_map.bound_unit_versions],
        "claims": [asdict(c) for c in support_map.claims],
        "verdicts": [asdict(v) for v in support_map.verdicts],
        "group_accounting": [asdict(g) for g in support_map.group_accounting],
        "explanation": asdict(support_map.explanation),
    }
    return support_map.support_map_digest == _canonical_digest(core)


def reject_legacy_chat_context(payload: object) -> tuple[bool, str]:
    """Fail-closed guard rejecting legacy excerpt/ep-142/CONCEPT_EXPANSIONS/live-fetch chat payloads."""
    if isinstance(payload, GroundedChatRequest):
        if (
            type(payload.attempt_number) is not int
            or payload.attempt_number < 1
            or payload.request_digest != compute_request_digest(payload)
        ):
            return False, "tampered_grounded_chat_request"
        if not _valid_episode_id(payload.episode_id):
            return False, "missing_or_invalid_episode_id"
        if not payload.bound_unit_versions or not payload.passages:
            return False, "missing_bound_episode_passages"
        if payload.status != "ready" or payload.dispatch_allowed is not True:
            return False, f"request_not_dispatch_ready:{payload.status}"
        gate_ok, gate_reason = _evaluate_dispatch_gate(payload.settings_snapshot)
        if not gate_ok:
            return False, gate_reason
        return True, "verified_grounded_chat_request"

    if isinstance(payload, ValidatedChatAnswer):
        if (
            type(payload.attempt_number) is not int
            or payload.attempt_number < 1
            or payload.answer_digest != compute_answer_digest(payload)
        ):
            return False, "tampered_validated_chat_answer"
        if payload.status != "validated":
            return False, f"unvalidated_chat_answer:{payload.failure_reason or payload.status}"
        if not _valid_episode_id(payload.episode_id):
            return False, "missing_or_invalid_episode_id"
        if not _nonempty_safe_str(payload.answer_text) or not payload.bound_unit_versions or not payload.cited_passages:
            return False, "incomplete_validated_chat_answer"
        if not _SHA256_RE.fullmatch(payload.t57_receipt_digest or ""):
            return False, "missing_t57_receipt_digest"
        if not isinstance(payload.support_map, ValidatedSupportMap) or not _verify_support_map_digest(payload.support_map):
            return False, "invalid_or_tampered_support_map"
        if tuple(sorted(payload.bound_unit_versions)) != payload.support_map.bound_unit_versions:
            return False, "answer_support_map_version_mismatch"
        bound_set = set(payload.bound_unit_versions)
        for claim in payload.claims:
            if not isinstance(claim, ClaimUnit) or type(claim.citations) is not tuple or not claim.citations:
                return False, "ungrounded_claim_in_answer"
            if any(
                not isinstance(ref, CitationRef) or (ref.article_id, ref.version_id) not in bound_set
                for ref in claim.citations
            ):
                return False, "foreign_citation_in_validated_answer"
        exp = payload.explanation
        if (
            not isinstance(exp, AnswerExplanation)
            or not exp.evidence_support
            or not _nonempty_safe_str(exp.interpretation)
            or not _nonempty_safe_str(exp.uncertainty)
            or exp.derived_from_thought_summary is not False
        ):
            return False, "invalid_answer_explanation"
        return True, "verified_validated_chat_answer"

    if isinstance(payload, dict):
        keys = set(payload.keys())
        if _has_secret_leak(payload):
            return False, "secret_bearing_payload_rejected"
        if "story_manifest" in keys or payload.get("evidence_basis") == "rss_excerpts":
            return False, "legacy_story_manifest_v1_rejected"
        if payload.get("content_basis") in _LEGACY_CONTENT_BASES or payload.get("evidence_basis") in _LEGACY_CONTENT_BASES:
            return False, "legacy_rss_or_concept_expansion_rejected"
        if payload.get("model") in _LEGACY_MODELS:
            return False, "legacy_rss_chat_model_rejected"
        if "takeaways" in keys or "full_articles" in keys or "flashcards" in keys:
            return False, "legacy_takeaways_or_full_articles_map_rejected"
        if "concept_expansions" in keys or "CONCEPT_EXPANSIONS" in keys or payload.get("fallback_mode") == "CONCEPT_EXPANSIONS":
            return False, "legacy_concept_expansions_rejected"
        if (
            payload.get("live_fetch") is True
            or payload.get("fetch_live_url") is True
            or payload.get("live_url_fetch") is True
            or payload.get("live_fetch_attempted") is True
            or payload.get("google_search") is True
            or payload.get("search_tool") is True
        ):
            return False, "live_source_fetch_or_search_rejected"
        if keys & _DEFAULT_SUBSTITUTE_FIELDS or payload.get("substituted_to_ep142") is True:
            return False, "default_ep142_substitution_rejected"
        ep = payload.get("episode_id", payload.get("grounded_episode_id"))
        if _valid_episode_id(ep) is None:
            return False, "missing_episode_id_rejected"
        if "response" in keys or "answer_text" in keys:
            return False, "unvalidated_nonempty_response_rejected"
        return False, "unstructured_dict_cannot_satisfy_grounded_chat"

    return False, "invalid_chat_context_payload_type"
