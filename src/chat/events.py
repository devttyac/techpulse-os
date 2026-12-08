"""TP20 durable chat stream events, Stop, stall timeout, retry and restart reconciliation.

Implements Design C09 steps 5-8 / C14 and AC-TP20 on top of the TP19 provider runner:
- ``start_chat_attempt`` saves the request-start attempt (state ``running``, generation 1)
  and its first event in one transaction. An idempotency-key replay returns the stored
  attempt and never authorizes a second provider call.
- ``run_chat_attempt`` runs exactly one provider call. Application events record only
  actual stages. Each event is written durably before any caller delivery. A stalled,
  stopped, broken or late stream can never overwrite a newer or terminal state: every
  terminal write is a generation compare-and-set and a missed write raises
  ``LateEventRejected``.
- ``answer_delta`` text is held in memory only (inside the provider result) and is never
  persisted or forwarded to a callback. It becomes retained text only after the C06
  validator returns a ``validated`` answer whose digests verify (``SEC-TP19-06``).
- ``thought_summary`` is stored as bounded plain text in a separately labelled provider
  summary event. It is never citation support and never feeds the explanation.
- A durable-write failure fails the attempt closed (``persistence_unavailable``), cancels
  upstream and persists no answer.
- Retry is explicit and manual: a new attempt identity, one non-terminal attempt per
  request, no automatic retry. Restart reconciliation marks stale running attempts
  ``interrupted`` without any provider call.

No route, key store, setting or legacy function is touched here.
"""

import asyncio
import contextlib
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import inspect
import json
import logging
import math
import re
import sqlite3
import threading

from src.chat.contracts import (
    CHAT_SCHEMA_VERSION,
    ChatTurn,
    GroundedChatRequest,
    ValidatedChatAnswer,
)
from src.chat.event_contracts import (
    BROKEN_STREAM_OUTCOMES,
    MAX_PROVIDER_SUMMARY_CHARS,
    ChatAttemptRecord,
    ChatAttemptStart,
    ChatConversationView,
    ChatEventError,
    ChatEventRecord,
    ChatRetryResult,
    ChatTerminalState,
    LateEventRejected,
)
from src.chat.provider_contracts import ProviderCallPlan
from src.chat.providers import (
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TOTAL_TIMEOUT_SECONDS,
    run_provider_call,
)
from src.chat.requests import (
    compute_answer_digest,
    compute_request_digest,
    reject_legacy_chat_context,
    retry_grounded_chat_request,
    validate_grounded_chat_answer,
)
from src.generation.support_contracts import CitationRef, ClaimUnit, T57EvaluationReceipt
from src.state_store import ChatStateConflict, StoreIntegrityError


logger = logging.getLogger("techpulse.chat.events")

POLL_SECONDS = 0.05
MAX_ANSWER_SENTENCES = 100
MAX_DRAFT_CHARS = 200_000
MAX_UNCERTAINTY_CLAIMS = 20

_SECRET_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{20,}"
    r"|(?<![A-Za-z0-9])sk-[0-9A-Za-z_-]{16,}"
    r"|(?<![A-Za-z0-9])Bearer\s+[A-Za-z0-9._~+/=-]{16,}"
)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MARKER = re.compile(r"\[([^\[\]\s]+)\]")
_BULLET_PREFIX = re.compile(r"^\s*(?:[-*•]|\d+[.)]|\(\d+\))(?:\s+|$)")
_INLINE_BULLET = re.compile(r"(?<=\s)(?:•|\(\d+\)|\d+\))\s+")
_SENTENCE = re.compile(
    r"\S.*?(?:(?:[.!?](?=(?:\s*\[[^\[\]\s]+\])*(?:\s|$))|[。！？…]+)(?:\s*\[[^\[\]\s]+\])*|$)"
)
_REASON_UNSAFE = re.compile(r"[^A-Za-z0-9_:.;,=/ -]")
_STORE_FAILURES = (sqlite3.Error, StoreIntegrityError, OSError)


# --- small helpers -------------------------------------------------------------


def _instant(clock) -> str:
    value = clock() if clock is not None else datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ChatEventError("invalid_clock")
    return value.astimezone(timezone.utc).isoformat()


def _credential_secrets(credential: object) -> tuple[str, ...]:
    raw = getattr(credential, "api_key", None)
    if type(raw) is not str:
        return ()
    clean = raw.strip()
    if len(clean) < 8:
        return ()
    candidates = [clean]
    if raw != clean and len(raw) >= 8:
        candidates.append(raw)
    if len(clean) >= 20:
        candidates.append(clean[:16])
    return tuple(dict.fromkeys(sorted(candidates, key=len, reverse=True)))


def _has_secret(text: str, secret_values: tuple[str, ...] = ()) -> bool:
    if _SECRET_TOKEN.search(text):
        return True
    return any(secret in text for secret in secret_values)


def _redact_secrets(text: str, secret_values: tuple[str, ...] = ()) -> str:
    for secret in secret_values:
        if secret in text:
            text = text.replace(secret, "[redacted]")
    return _SECRET_TOKEN.sub("[redacted]", text)


def _safe_reason(value: object, limit: int = 160, secret_values: tuple[str, ...] = ()) -> str:
    raw = str(value)
    if _has_secret(raw, secret_values):
        return "redacted"
    text = _REASON_UNSAFE.sub("_", raw)[:limit]
    return "redacted" if _has_secret(text, secret_values) else text


def _positive(value: object, code: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ChatEventError(code)
    return value


def _store_call(function, *args, secret_values: tuple[str, ...] = (), **kwargs):
    """Call a store method, mapping storage failures to sanitized ``ChatEventError`` codes."""
    try:
        return function(*args, **kwargs)
    except ChatEventError:
        raise
    except ChatStateConflict as exc:
        raise ChatEventError(_safe_reason(exc, 80, secret_values=secret_values)) from exc
    except ValueError as exc:
        raise ChatEventError("invalid_chat_value") from exc
    except _STORE_FAILURES as exc:
        raise ChatEventError("persistence_unavailable") from exc


def _attempt(row: dict) -> ChatAttemptRecord:
    return ChatAttemptRecord(**row)


def _event(row: dict) -> ChatEventRecord:
    return ChatEventRecord(**row)


def _current(store, attempt_id: str) -> ChatAttemptRecord:
    rows = _store_call(store.read_chat_attempts, attempt_id=attempt_id)
    if not rows:
        raise ChatEventError("unknown_attempt")
    return _attempt(rows[0])


def _is_running(store, attempt_id: str, generation: int) -> bool:
    rows = _store_call(store.read_chat_attempts, attempt_id=attempt_id)
    return bool(rows) and rows[0]["state"] == "running" and rows[0]["generation"] == generation


def _bounded_summary(text: object, secret_values: tuple[str, ...] = ()) -> str | None:
    if not isinstance(text, str):
        return None
    cleaned = _redact_secrets(_CONTROL.sub("", text), secret_values).strip()
    if not cleaned:
        return None
    return cleaned[:MAX_PROVIDER_SUMMARY_CHARS]


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)


# --- attempt start / event write ---------------------------------------------------


def start_chat_attempt(store, request, *, clock=None) -> ChatAttemptStart:
    """Persist one running attempt for a ready, digest-verified request.

    A replay of the same episode and idempotency key returns the stored attempt with
    ``created=False``; callers must not dispatch a provider call for a replay.
    """
    if not isinstance(request, GroundedChatRequest):
        raise ChatEventError("invalid_request")
    if request.request_digest != compute_request_digest(request):
        raise ChatEventError("request_digest_mismatch")
    if request.status != "ready" or request.dispatch_allowed is not True:
        raise ChatEventError("request_not_dispatchable")
    snapshot = request.settings_snapshot
    if snapshot is None or type(request.episode_id) is not str or not request.episode_id:
        raise ChatEventError("request_not_bound")
    if type(request.question) is not str or _SECRET_TOKEN.search(request.question):
        raise ChatEventError("secret_like_value")
    created, row = _store_call(store.begin_chat_attempt, {
        "attempt_id": request.attempt_id,
        "request_id": request.request_id,
        "attempt_number": request.attempt_number,
        "episode_id": request.episode_id,
        "client_idempotency_key": request.client_idempotency_key,
        "request_digest": request.request_digest,
        "question": request.question,
        "settings_revision": snapshot.settings_revision,
        "registry_revision": snapshot.registry_revision,
        "credential_revision": snapshot.credential_revision,
        "created_at_utc": _instant(clock),
    })
    return ChatAttemptStart(attempt=_attempt(row), created=created)


def record_event(store, attempt_id, generation, sequence, *, stage, status="ok", reason="",
                 kind="application_event", text=None, clock=None) -> ChatEventRecord:
    """Durably write one ordered event under the generation compare-and-set.

    Raises ``LateEventRejected`` (and writes nothing) once the attempt is terminal or its
    generation has moved on. An identical repeated delivery is deduplicated.
    """
    outcome = _store_call(store.append_chat_event, attempt_id, generation, sequence, kind,
                          stage, status, reason, text, _instant(clock))
    if outcome == "late":
        raise LateEventRejected()
    for row in _store_call(store.read_chat_events, attempt_id):
        if row["sequence"] == sequence:
            return _event(row)
    raise ChatEventError("event_not_retained")


# --- C06 claim parsing and validation wiring ----------------------------------------


@dataclass(frozen=True)
class ParsedCitedAnswer:
    """Deterministic parse of a cited draft; claims are structured, never model-asserted."""

    valid: bool
    failure_reason: str
    answer_text: str
    claims: tuple[ClaimUnit, ...]
    output_sentences: tuple[str, ...]


def _parse_failure(reason: str) -> ParsedCitedAnswer:
    return ParsedCitedAnswer(False, reason, "", (), ())


def parse_cited_answer(draft: object, request: object) -> ParsedCitedAnswer:
    """Split a cited draft into sentences and map ``[passage_id]`` markers to citations.

    Every sentence must cite at least one passage that belongs to the request's own
    retrieved passages. An uncited, foreign-cited or marker-only sentence fails closed;
    nothing here judges support (the injected verifier and T57 gate do).
    """
    if not isinstance(request, GroundedChatRequest):
        return _parse_failure("invalid_chat_request")
    if type(draft) is not str or not draft.strip() or "\x00" in draft or len(draft) > MAX_DRAFT_CHARS:
        return _parse_failure("unsafe_or_empty_draft")
    passages = {}
    for passage in request.passages:
        passages.setdefault(passage.passage_id, passage)
    claims, sentences = [], []
    for raw_line in re.split(r"[\r\n]+", draft):
        if not raw_line.strip():
            continue
        for chunk in _INLINE_BULLET.split(raw_line):
            segment = _BULLET_PREFIX.sub("", chunk).strip()
            if not segment:
                return _parse_failure("empty_sentence")
            for match in _SENTENCE.finditer(" ".join(segment.split())):
                raw = match.group(0)
                ids = tuple(dict.fromkeys(_MARKER.findall(raw)))
                text = " ".join(_MARKER.sub("", raw).split())
                text = re.sub(r"\s+([.!?,;:。！？…])", r"\1", text)
                if not any(ch.isalnum() for ch in text):
                    return _parse_failure("empty_sentence")
                if not ids:
                    return _parse_failure("uncited_sentence")
                if any(passage_id not in passages for passage_id in ids):
                    return _parse_failure("foreign_citation")
                cited = [passages[passage_id] for passage_id in ids]
                if any(not passage.text for passage in cited):
                    return _parse_failure("empty_cited_passage")
                refs = tuple(CitationRef(p.article_id, p.version_id, p.passage_id, 0, len(p.text), p.text)
                             for p in cited)
                claims.append(ClaimUnit(
                    claim_id=f"c-{len(claims) + 1}",
                    claim_text=text,
                    claim_type="fact",
                    citations=refs,
                    caveat_block_ids=(),
                    publisher_attribution=cited[0].publisher,
                    cross_article_relation=len({p.article_id for p in cited}) > 1,
                ))
                sentences.append(text)
                if len(sentences) > MAX_ANSWER_SENTENCES:
                    return _parse_failure("too_many_sentences")
    if not claims:
        return _parse_failure("no_sentences")
    return ParsedCitedAnswer(True, "", " ".join(sentences), tuple(claims), tuple(sentences))


def _failed_answer(request: GroundedChatRequest, reason: str, receipt: object) -> ValidatedChatAnswer:
    digest = (receipt.receipt_digest if isinstance(receipt, T57EvaluationReceipt)
              and type(receipt.receipt_digest) is str else "")
    answer = ValidatedChatAnswer(
        schema_version=CHAT_SCHEMA_VERSION, status="validation_failed",
        request_id=request.request_id, attempt_id=request.attempt_id,
        attempt_number=request.attempt_number, episode_id=request.episode_id or "",
        answer_text="", claims=(), support_map=None, explanation=None,
        t57_receipt_digest=digest, bound_unit_versions=request.bound_unit_versions,
        cited_passages=(), failure_reason=reason, answer_digest="",
    )
    return replace(answer, answer_digest=compute_answer_digest(answer))


def _uncertainty_claims(claims, units) -> tuple[ClaimUnit, ...]:
    cited = {(ref.article_id, ref.version_id) for claim in claims for ref in claim.citations}
    out: list[ClaimUnit] = []
    for unit in units:
        if (unit.article_id, unit.version_id) not in cited:
            continue
        for block in unit.blocks:
            if block.kind != "qualification" and not any(
                    relation.relation == "qualifies" for relation in block.relations):
                continue
            passage = next((p for p in unit.passages if p.block_id == block.block_id), None)
            if passage is None or not passage.text or len(out) >= MAX_UNCERTAINTY_CLAIMS:
                continue
            out.append(ClaimUnit(
                claim_id=f"u-{len(out) + 1}",
                claim_text="Caveat: " + passage.text,
                claim_type="interpretation",
                citations=(CitationRef(unit.article_id, unit.version_id, passage.passage_id,
                                       0, len(passage.text), passage.text),),
                caveat_block_ids=(block.block_id,),
                publisher_attribution=unit.publication.publisher,
            ))
    return tuple(out)


def build_chat_answer_validator(*, units, claim_verifier, t57_receipt):
    """Return ``validator(request, draft) -> ValidatedChatAnswer`` wrapping C06 validation.

    The ``ClaimVerifier`` and ``T57EvaluationReceipt`` are injected; TP20 supplies no model
    verifier and always requires a human-frozen T57 receipt.
    """
    frozen_units = tuple(units)

    def validator(request, draft):
        parsed = parse_cited_answer(draft, request)
        if not parsed.valid:
            return _failed_answer(request, parsed.failure_reason, t57_receipt)
        return validate_grounded_chat_answer(
            request=request,
            units=frozen_units,
            answer_text=parsed.answer_text,
            claims=parsed.claims,
            output_sentences=parsed.output_sentences,
            claim_verifier=claim_verifier,
            t57_receipt=t57_receipt,
            uncertainty_claims=_uncertainty_claims(parsed.claims, frozen_units),
            require_human_frozen_t57=True,
        )

    return validator


# --- running one attempt ------------------------------------------------------------


def _terminal_for(outcome: str) -> ChatTerminalState:
    if outcome == "cancelled":
        return ChatTerminalState("cancelled", "cancel_requested")
    if outcome == "timeout":
        return ChatTerminalState("timeout", "provider_timeout")
    if outcome in BROKEN_STREAM_OUTCOMES:
        return ChatTerminalState("failed", f"broken_stream:{outcome}")
    if outcome in ("auth_failure", "quota_failure", "provider_failure", "preflight_refused"):
        return ChatTerminalState("failed", outcome)
    return ChatTerminalState("failed", "unknown_outcome")


def _observed_fields(result) -> dict:
    return {
        "finish_reason": result.finish_reason or None,
        "actual_provider": result.provider or None,
        "actual_model": result.actual_model or None,
        "usage_json": _json(asdict(result.usage)) if result.usage is not None else None,
        "actual_cost_usd": result.actual_cost_usd or None,
    }


def _validated(request, answer, secret_values: tuple[str, ...] = ()) -> tuple[ValidatedChatAnswer | None, str]:
    if not isinstance(answer, ValidatedChatAnswer):
        return None, "validator_invalid_result"
    if answer.status != "validated":
        return None, f"validation_failed:{_safe_reason(answer.failure_reason, 120, secret_values=secret_values)}"
    if (answer.request_id != request.request_id or answer.attempt_id != request.attempt_id
            or answer.episode_id != request.episode_id or not answer.answer_text.strip()
            or answer.answer_digest != compute_answer_digest(answer)
            or reject_legacy_chat_context(answer)[0] is not True):
        return None, "validation_failed:unverified_answer"
    return answer, ""


class _AttemptRun:
    def __init__(self, store, attempt, clock, on_event, secrets: tuple[str, ...] = ()):
        self.store = store
        self.attempt_id = attempt.attempt_id
        self.generation = attempt.generation
        self.sequence = 1
        self.clock = clock
        self.on_event = on_event
        self.secrets = secrets

    async def deliver(self, record):
        if self.on_event is None:
            return
        try:
            outcome = self.on_event(record)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:
            logger.warning("chat event delivery failed stage=%s", record.stage)

    async def emit(self, stage, *, status="ok", reason="", kind="application_event", text=None):
        safe_reason = _safe_reason(reason, secret_values=self.secrets) if reason else ""
        record = record_event(self.store, self.attempt_id, self.generation, self.sequence + 1,
                              stage=stage, status=status, reason=safe_reason, kind=kind,
                              text=text, clock=self.clock)
        self.sequence = record.sequence
        await self.deliver(record)

    def mark(self, state, reason, **observed) -> bool:
        safe_reason = _safe_reason(reason, secret_values=self.secrets) or "failed"
        return _store_call(self.store.mark_chat_terminal, self.attempt_id, state, safe_reason,
                           _instant(self.clock), expected_generation=self.generation,
                           secret_values=self.secrets, **observed)

    async def deliver_terminal(self):
        events = _store_call(self.store.read_chat_events, self.attempt_id)
        if events and events[-1]["stage"] == "terminal":
            await self.deliver(_event(events[-1]))


async def _abort(task) -> None:
    task.cancel()
    await asyncio.wait({task})
    if not task.cancelled():
        task.exception()


async def _drive(run, request, plan, credential, validator, *, transport, timeout_seconds,
                 total_timeout_seconds, stall_timeout_seconds, cancel, poll_seconds):
    store, attempt_id = run.store, run.attempt_id
    await run.emit("evidence_loaded", reason=f"passages:{len(request.passages)}")
    if (not isinstance(plan, ProviderCallPlan) or plan.allowed is not True
            or plan.attempt_id != request.attempt_id or plan.request_id != request.request_id
            or plan.request_digest != request.request_digest):
        if not run.mark("failed", "plan_mismatch"):
            raise LateEventRejected()
        return
    await run.emit("provider_started")

    loop = asyncio.get_running_loop()
    started = progress = loop.time()

    def on_provider_event(event):
        # Answer and thought text stay inside the provider runner's memory buffers. The
        # only durable work here is the liveness check that aborts a stopped stream.
        nonlocal progress
        progress = loop.time()
        if not _is_running(store, attempt_id, run.generation):
            raise LateEventRejected()

    task = asyncio.ensure_future(run_provider_call(
        plan, credential, on_event=on_provider_event, transport=transport,
        timeout_seconds=timeout_seconds, total_timeout_seconds=total_timeout_seconds,
        cancel_event=cancel))
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll_seconds)
            if done:
                break
            now = loop.time()
            if now - progress >= stall_timeout_seconds or now - started >= total_timeout_seconds:
                reason = "stall_timeout" if now - progress >= stall_timeout_seconds else "total_timeout"
                run.mark("timeout", reason)  # CAS first; a miss means another writer won
                cancel.set()
                await _abort(task)
                return
            if cancel.is_set() or not _is_running(store, attempt_id, run.generation):
                cancel.set()
                if _is_running(store, attempt_id, run.generation):
                    run.mark("cancelled", "cancel_requested")
                await _abort(task)
                return
    except BaseException:
        cancel.set()
        if not task.done():
            await _abort(task)
        raise

    try:
        result = task.result()
    except LateEventRejected:
        cancel.set()
        return
    except _STORE_FAILURES as exc:
        raise ChatEventError("persistence_unavailable") from exc

    complete = result.outcome == "complete"
    await run.emit("provider_finished", status="ok" if complete else "failed",
                   reason=_safe_reason(result.outcome, 60, secret_values=run.secrets))
    observed = _observed_fields(result)
    if not complete:
        terminal = _terminal_for(result.outcome)
        if not run.mark(terminal.state, terminal.reason, **observed):
            raise LateEventRejected()
        return

    summary = _bounded_summary(result.thought_summary, secret_values=run.secrets)
    if summary is not None:
        await run.emit("provider_summary", kind="provider_summary", text=summary)
    await run.emit("validation_started")
    try:
        answer, failure = _validated(request, validator(request, result.answer_draft),
                                     secret_values=run.secrets)
    except Exception:
        answer, failure = None, "validator_error"
    answer_json = None
    if answer is not None:
        answer_json = _json(asdict(answer))
        if _has_secret(answer_json, run.secrets):
            answer, failure = None, "validation_failed:secret_like_content"
    if answer is None:
        if not run.mark("failed", failure, **observed):
            raise LateEventRejected()
        return
    finished = _store_call(
        store.finish_chat_attempt, attempt_id, run.generation, answer_json=answer_json,
        answer_digest=answer.answer_digest, observed_at_utc=_instant(run.clock), **observed)
    if not finished:
        raise LateEventRejected()


async def run_chat_attempt(store, request, plan, credential, validator, *, transport=None,
                           timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
                           total_timeout_seconds=DEFAULT_TOTAL_TIMEOUT_SECONDS,
                           stall_timeout_seconds=None, cancel_event=None, on_event=None,
                           clock=None, poll_seconds=POLL_SECONDS) -> ChatAttemptRecord:
    """Run exactly one provider call for a request and return the final attempt record.

    ``stall_timeout_seconds`` is an injected per-call watchdog (default: the provider's
    per-read timeout); it adds no Settings key. ``on_event`` receives only durable
    ``ChatEventRecord`` values after they are stored; it never sees answer text.
    """
    stall = _positive(timeout_seconds if stall_timeout_seconds is None else stall_timeout_seconds,
                      "invalid_stall_timeout")
    _positive(timeout_seconds, "invalid_timeout")
    _positive(total_timeout_seconds, "invalid_timeout")
    _positive(poll_seconds, "invalid_poll")
    if not callable(validator):
        raise ChatEventError("missing_validator")
    secrets = _credential_secrets(credential)
    if (isinstance(request, GroundedChatRequest)
            and request.request_digest == compute_request_digest(request)
            and request.status == "ready" and request.dispatch_allowed is True
            and type(request.question) is str and _has_secret(request.question, secrets)):
        raise ChatEventError("secret_like_value")
    start = start_chat_attempt(store, request, clock=clock)
    if not start.created:
        return start.attempt  # replay: no second provider call
    cancel = cancel_event if cancel_event is not None else threading.Event()
    run = _AttemptRun(store, start.attempt, clock, on_event, secrets=secrets)
    first = _store_call(store.read_chat_events, run.attempt_id)
    if first:
        await run.deliver(_event(first[0]))
    try:
        await _drive(run, request, plan, credential, validator, transport=transport,
                     timeout_seconds=timeout_seconds, total_timeout_seconds=total_timeout_seconds,
                     stall_timeout_seconds=stall, cancel=cancel, poll_seconds=poll_seconds)
    except LateEventRejected:
        cancel.set()
    except asyncio.CancelledError:
        cancel.set()
        with contextlib.suppress(Exception):
            run.mark("cancelled", "caller_cancelled")
        raise
    except ChatEventError as exc:
        cancel.set()
        return _fail_closed(store, run, exc.code, clock)
    except Exception:
        cancel.set()
        logger.exception("chat attempt failed unexpectedly")
        return _fail_closed(store, run, "internal_error", clock)
    record = _current(store, run.attempt_id)
    if record.terminal:
        await run.deliver_terminal()
    return record


def _fail_closed(store, run, code: str, clock) -> ChatAttemptRecord:
    """Mark the attempt failed after a storage or internal fault; persist no answer."""
    reason = _safe_reason(code, 80, secret_values=run.secrets) or "internal_error"
    try:
        run.mark("failed", reason)
        return _current(store, run.attempt_id)
    except Exception as exc:
        raise ChatEventError("persistence_unavailable") from exc


# --- Stop, retry, reconciliation, read ----------------------------------------------


def stop_chat_attempt(store, attempt_id, *, cancel_event=None, clock=None) -> ChatAttemptRecord:
    """Mark ``running -> cancelled`` first, then request provider cancellation.

    Cancellation is a request only; it does not promise that provider work or billing stops.
    A terminal attempt is returned unchanged.
    """
    record = _current(store, attempt_id)
    if record.state == "running":
        _store_call(store.mark_chat_terminal, attempt_id, "cancelled", "user_stop", _instant(clock))
        record = _current(store, attempt_id)
    if cancel_event is not None and record.state == "cancelled":
        cancel_event.set()
    return record


def reconcile_interrupted_attempts(store, *, clock=None) -> tuple[ChatAttemptRecord, ...]:
    """Mark stale running attempts ``interrupted`` at start-up; no provider call or retry."""
    ids = _store_call(store.reconcile_interrupted_chat_attempts, _instant(clock))
    return tuple(_current(store, attempt_id) for attempt_id in ids)


def retry_chat_attempt(store, prior_attempt_id, new_attempt_id, *, prior_request,
                       settings_source=None, client_idempotency_key=None,
                       credential_override=None, price_revision=None,
                       clock=None) -> ChatRetryResult:
    """Explicit manual retry of the latest failed, cancelled, timed-out or interrupted attempt.

    This builds the new request (new attempt identity, same episode, question and history)
    and refuses an unsafe retry. It does not dispatch: the new attempt is saved when
    ``run_chat_attempt`` starts it, so a replayed idempotency key returns the stored attempt
    here (``deduplicated=True``) and can never trigger a second provider call.
    """
    prior = _store_call(store.read_chat_attempts, attempt_id=prior_attempt_id)
    if not prior:
        raise ChatEventError("unknown_attempt")
    prior = prior[0]
    if prior["state"] == "complete":
        raise ChatEventError("retry_of_completed_attempt")
    if prior["state"] == "running":
        raise ChatEventError("retry_of_running_attempt")
    if (not isinstance(prior_request, GroundedChatRequest)
            or prior_request.attempt_id != prior["attempt_id"]
            or prior_request.request_id != prior["request_id"]
            or prior_request.episode_id != prior["episode_id"]
            or prior_request.question != prior["question"]
            or prior_request.request_digest != prior["request_digest"]):
        raise ChatEventError("prior_request_mismatch")
    siblings = _store_call(store.read_chat_attempts, request_id=prior["request_id"])
    if any(sibling["state"] == "running" for sibling in siblings):
        raise ChatEventError("attempt_already_running")
    episode_rows = _store_call(store.read_chat_attempts, episode_id=prior["episode_id"])
    key = (client_idempotency_key if client_idempotency_key is not None
           else f"idem:{prior['request_id']}:{prior['attempt_number'] + 1}")
    replay = next((row for row in episode_rows
                   if row["client_idempotency_key"] == key or row["attempt_id"] == new_attempt_id), None)
    if replay is not None:
        return ChatRetryResult(prior_request, _attempt(replay), True, "duplicate_client_idempotency_key")
    if any(sibling["attempt_number"] > prior["attempt_number"] for sibling in siblings):
        raise ChatEventError("retry_of_superseded_attempt")
    new_request = retry_grounded_chat_request(
        prior_request, new_attempt_id=new_attempt_id, settings_source=settings_source,
        client_idempotency_key=key,
        existing_attempts=tuple((row["attempt_id"], row["client_idempotency_key"]) for row in siblings),
        credential_override=credential_override, price_revision=price_revision)
    if new_request.status != "ready" or new_request.dispatch_allowed is not True:
        return ChatRetryResult(new_request, None, False, new_request.blocking_reason or new_request.status)
    return ChatRetryResult(new_request, None, False, "")


def _verified_turn(row: dict, index: int) -> ChatTurn | None:
    try:
        answer = json.loads(row["answer_json"])
    except (TypeError, ValueError):
        return None
    if (not isinstance(answer, dict) or answer.get("status") != "validated"
            or answer.get("answer_digest") != row["answer_digest"]
            or answer.get("attempt_id") != row["attempt_id"]
            or answer.get("episode_id") != row["episode_id"]
            or type(answer.get("answer_text")) is not str or not answer["answer_text"].strip()):
        return None
    refs = [ref for claim in answer.get("claims") or () if isinstance(claim, dict)
            for ref in claim.get("citations") or () if isinstance(ref, dict)]
    return ChatTurn(
        turn_id=row["attempt_id"], episode_id=row["episode_id"], question=row["question"],
        answer=answer["answer_text"], completed=True,
        cited_article_ids=tuple(sorted({r["article_id"] for r in refs if type(r.get("article_id")) is str})),
        cited_version_ids=tuple(sorted({r["version_id"] for r in refs if type(r.get("version_id")) is str})),
        turn_index=index,
    )


def read_chat_conversation(store, episode_id) -> ChatConversationView:
    """Read one episode's history: completed turns, preserved open attempts and ordered events.

    Event order is checked for contiguity; a gap or an unverifiable completed result shows
    ``history_complete=False`` rather than invented steps.
    """
    rows = _store_call(store.read_chat_attempts, episode_id=episode_id)
    turns, open_attempts, timelines = [], [], []
    complete_history = True
    for row in rows:
        events = _store_call(store.read_chat_events, row["attempt_id"])
        if ([event["sequence"] for event in events] != list(range(1, len(events) + 1))
                or (row["state"] != "running" and (not events or events[-1]["stage"] != "terminal"))):
            complete_history = False
        timelines.append((row["attempt_id"], tuple(_event(event) for event in events)))
        turn = _verified_turn(row, len(turns) + 1) if row["state"] == "complete" else None
        if turn is not None:
            turns.append(turn)
        else:
            if row["state"] == "complete":
                complete_history = False
            open_attempts.append(_attempt(row))
    return ChatConversationView(
        episode_id=episode_id, completed_turns=tuple(turns),
        open_attempts=tuple(open_attempts), events=tuple(timelines),
        history_complete=complete_history)
