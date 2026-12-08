"""Fixture-only acceptance tests for TP20 / AC-TP20 durable chat events, Stop, timeout and retry.

Every test uses temporary stores, ``httpx.MockTransport`` and canned SSE bytes. No live
network, SDK, LLM call, environment key read or local model is used; a socket guard fails
the suite if any socket connection or DNS lookup is attempted.
"""

import asyncio
import ast
from dataclasses import replace
import inspect
import json
import logging
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import grounded_chat
from src.chat import (
    ChatAttemptRecord,
    ChatEventError,
    ChatEventRecord,
    ChatTurn,
    GroundedChatRequest,
    LateEventRejected,
    RetrievedPassage,
    build_chat_answer_validator,
    compute_request_digest,
    parse_cited_answer,
    plan_provider_call,
    read_chat_conversation,
    reconcile_interrupted_attempts,
    record_event,
    retry_chat_attempt,
    run_chat_attempt,
    snapshot_chat_settings,
    start_chat_attempt,
    stop_chat_attempt,
)
from src.chat.provider_contracts import ProviderPrice
from src.evidence_contracts import (
    AcquisitionRecipe,
    BlockRelation,
    CompletionCheck,
    CompletionEvidence,
    DateEvidence,
    PublicationProvenance,
    SourceBlock,
    SourceLocator,
    build_source_unit,
)
from src.generation import (
    T57_CATEGORIES,
    AtomicVerificationResult,
    CitationRef,
    ClaimUnit,
    T57Case,
    evaluate_t57_cases,
)
from src.provider_keys import ResolvedProviderCredential
from src.state_store import StateStore, StoreIntegrityError

import hashlib

GEMINI_KEY = "AIzaSyTP20FixtureKey0123456789abcdef"
THOUGHT = "Plan the answer"
DRAFT_MARKER = "ZEBRA-DRAFT-MARKER"


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_unit(article_id, publisher, url, blocks):
    source_blocks = tuple(
        SourceBlock(
            bid, kind, text, SourceLocator("html", {"selector": f"p:nth-of-type({i + 1})"}),
            relations=(BlockRelation("qualifies", qualifies),) if qualifies else (),
        )
        for i, (bid, kind, text, qualifies) in enumerate(blocks)
    )
    body = "\n".join(b.text for b in source_blocks)
    raw = f"<html><body>{body}</body></html>".encode("utf-8")
    date = DateEvidence("publisher_publication", "known", "2026-10-06", "meta:date", "day", "",
                        publisher, (), "")
    checks = tuple(CompletionCheck(cid, "passed", f"ref:{cid}:ok")
                   for cid in ("identity", "body_boundary", "continuation", "structure"))
    return build_source_unit(
        article_id=article_id, source_kind="publisher_article", unit_scope="single_html_article",
        publication=PublicationProvenance(publisher, url, (date,)),
        acquisition=AcquisitionRecipe(
            mode="controlled_http", client="controlled-http-fixture", configuration_revision="cfg-v1",
            raw_representation_sha256=hashlib.sha256(raw).hexdigest(), decoding="utf-8",
            safe_header_evidence="content-type=text/html", extraction_policy_revision="extract-v1",
            members=()),
        completion=CompletionEvidence(
            decision_id=f"dec-{article_id}", profile_revision="profile-v1", confirmed_complete=True,
            represented_body_sha256=_sha(body), declared_scope="single_html_article",
            required_member_ids=(), observed_member_ids=(), checks=checks),
        blocks=source_blocks,
    )


UNIT_A = _make_unit("art-pinedb", "Alder Labs", "https://alder.example.com/pinedb", [
    ("b1", "paragraph", "PineDB uses tiered compaction.", None),
    ("b2", "qualification", "Benchmark excluded multi-region writes.", "b1"),
])
UNIT_B = _make_unit("art-other", "Birch Press", "https://birch.example.com/other", [
    ("b1", "paragraph", "OakStore batches writes into segments.", None),
])
PID = UNIT_A.passages[0].passage_id
PID_CAVEAT = UNIT_A.passages[1].passage_id
PID_B = UNIT_B.passages[0].passage_id


def _cite_full(unit, index):
    p = unit.passages[index]
    return CitationRef(unit.article_id, unit.version_id, p.passage_id, 0, len(p.text), p.text)


def _strict_verifier(ctx):
    claim = ctx.claim
    cited_text = " ".join(b.text for b in ctx.cited_blocks)
    if "impossible_claim" in claim.claim_text.lower():
        return AtomicVerificationResult(claim.claim_id, "insufficient", (), reason="unsupported")
    if "conflict_claim" in claim.claim_text.lower():
        return AtomicVerificationResult(claim.claim_id, "contradicted", (), reason="contradicted")
    spans = tuple(ref.quoted_span for ref in claim.citations)
    if not all(s in cited_text for s in spans):
        return AtomicVerificationResult(claim.claim_id, "insufficient", (), reason="span_not_found")
    return AtomicVerificationResult(claim.claim_id, "supported", spans, reason="supported_by_exact_span")


def _frozen_t57_receipt():
    """Synthetic fixture stand-in for a human-frozen T57 receipt (fixture only)."""
    a, b = UNIT_A, UNIT_B
    cite_a, cite_b = _cite_full(a, 0), _cite_full(b, 0)
    cases = []
    for idx, cat in enumerate(sorted(T57_CATEGORIES)):
        cid = f"t57-{idx}"
        if cat == "supported":
            c = ClaimUnit(cid, a.passages[0].text, "fact", (cite_a,), (), a.publication.publisher)
            unc = ClaimUnit(f"{cid}-u", "Caveat: " + a.passages[1].text, "interpretation",
                            (_cite_full(a, 1),), (a.blocks[1].block_id,), a.publication.publisher)
            cases.append(T57Case(cid, cat, True, "supported", (a,), (c,), (a.passages[0].text,),
                                 uncertainty_claims=(unc,)))
        elif cat == "unsupported":
            c = ClaimUnit(cid, "impossible_claim without basis", "fact", (cite_a,), (), a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (a,), (c,), ("impossible_claim without basis",)))
        elif cat == "wrongly_attributed":
            c = ClaimUnit(cid, a.passages[0].text, "fact", (cite_a,), (), "Wrong Publisher")
            cases.append(T57Case(cid, cat, False, "contradicted", (a,), (c,), (a.passages[0].text,)))
        elif cat == "qualification_losing":
            c = ClaimUnit(cid, a.passages[0].text, "fact", (cite_a,), (), a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (a,), (c,), (a.passages[0].text,)))
        elif cat == "conflicting":
            c = ClaimUnit(cid, "conflict_claim contradicts source", "fact", (cite_b,), (), b.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (b,), (c,), ("conflict_claim contradicts source",)))
        elif cat == "irrelevant_citation":
            bad = CitationRef(a.article_id, a.version_id, "missing:passage", 0, 4, "none")
            c = ClaimUnit(cid, a.passages[0].text, "fact", (bad,), (), a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (a,), (c,), (a.passages[0].text,)))
        elif cat == "unstated_assumption":
            c = ClaimUnit(cid, "99ms latency achieved universally", "fact", (cite_a,), (), a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (a,), (c,), ("99ms latency achieved universally",)))
    return evaluate_t57_cases("t57-synth-tp20", tuple(cases), _strict_verifier, is_human_frozen_gold=True)


T57 = _frozen_t57_receipt()


def _settings_payload():
    return {
        "revision": 3, "registry_revision": 2,
        "config": {"max_episodes_retained": 14, "cron_schedule": "0 7 * * *",
                   "timezone_id": "Asia/Singapore", "chat_provider": "gemini",
                   "chat_model": "gemini-3.6-flash"},
        "selected_model_status": "approved", "approved_chat_available": True,
        "model_registry": [{
            "provider": "gemini", "model": "gemini-3.6-flash", "approval_status": "approved",
            "status": "approved", "reason": "current_reviewed_evidence",
            "current_bindings": {"price_revision": "price-rev-1"},
            "budget": {"max_calls": 1, "max_input_tokens": 20000,
                       "max_output_and_thinking_tokens": 2048, "max_usd": 0.05},
        }],
        "provider_credentials": {
            "gemini": {"source": "managed", "status": "configured", "credential_revision": "cred-rev-7"},
        },
    }


def _passage(unit, index):
    p = unit.passages[index]
    block = unit.blocks[index]
    caveats = tuple(b for b in unit.blocks if b.kind == "qualification")
    return RetrievedPassage(
        passage_id=p.passage_id, article_id=unit.article_id, version_id=unit.version_id,
        source_kind="html", unit_scope="article", publisher=unit.publication.publisher,
        source_url=unit.publication.source_url, block_id=block.block_id, block_kind=block.kind,
        text=p.text, source_locator=block.source_locator, locator_summary="paragraph",
        score=1.0, adjacent_blocks=(), qualifying_blocks=caveats, whole_article_caveats=caveats,
    )


def _request(request_id="req-1", attempt_number=1, episode_id="ep-200", key=None,
             question="How does PineDB compact?", passages=None, bound=None):
    snapshot = snapshot_chat_settings(_settings_payload())
    req = GroundedChatRequest(
        schema_version=1, request_id=request_id,
        attempt_id=f"{request_id}:attempt-{attempt_number}", attempt_number=attempt_number,
        client_idempotency_key=key or f"idem-{request_id}-{attempt_number}", episode_id=episode_id,
        question=question, resolved_query=question,
        completed_history=(ChatTurn("t1", episode_id, "Earlier?", "Earlier answer.", True),),
        settings_snapshot=snapshot,
        bound_unit_versions=bound or ((UNIT_A.article_id, UNIT_A.version_id),),
        passages=passages if passages is not None else (_passage(UNIT_A, 0),),
        estimated_input_tokens=500, max_input_tokens=20000, max_output_and_thinking_tokens=2048,
        max_calls=1, max_usd=0.05, status="ready", dispatch_allowed=True, blocking_reason="",
        preserved_question=question,
    )
    return replace(req, request_digest=compute_request_digest(req))


def _credential():
    return ResolvedProviderCredential(
        provider="gemini", source="managed", status="configured", available=True,
        credential_revision="cred-rev-7", key_version="kv-1", reason=None, api_key=GEMINI_KEY)


PRICE = ProviderPrice("price-rev-1", "0.30", "2.50", True)
VALIDATOR = build_chat_answer_validator(
    units=(UNIT_A,), claim_verifier=_strict_verifier, t57_receipt=T57)


def _sse(chunk):
    return f"data: {json.dumps(chunk)}\r\n\r\n".encode("utf-8")


def _chunks(text=(f"PineDB uses tiered compaction ", f"[{PID}]."), finish="STOP", thought=THOUGHT,
            model="gemini-3.6-flash", out_tokens=40):
    first = {"candidates": [{"content": {"role": "model", "parts": [
        {"text": thought, "thought": True, "thoughtSignature": "SIGNATURE-DROPPED"}]}}],
        "modelVersion": model}
    second = {"candidates": [{"content": {"role": "model", "parts": [{"text": text[0]}]}}],
              "modelVersion": model}
    last = {"candidates": [{"content": {"role": "model", "parts": [{"text": text[1]}]}}],
            "modelVersion": model}
    if finish:
        last["candidates"][0]["finishReason"] = finish
    last["usageMetadata"] = {"promptTokenCount": 1200, "candidatesTokenCount": out_tokens,
                             "thoughtsTokenCount": 60, "totalTokenCount": 1300}
    return [_sse(first), _sse(second), _sse(last)]


class _Stream(httpx.AsyncByteStream):
    """Scripted SSE body: bytes, ('wait', event), ('sleep', seconds) or ('raise', exc)."""

    def __init__(self, steps):
        self.steps = steps

    async def __aiter__(self):
        for step in self.steps:
            if isinstance(step, bytes):
                yield step
            elif step[0] == "wait":
                await step[1].wait()
            elif step[0] == "sleep":
                await asyncio.sleep(step[1])
            elif step[0] == "raise":
                raise step[1]


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo"):
            guard = patch(target, side_effect=AssertionError(f"Unexpected network access: {target}"))
            guard.start()
            self.addCleanup(guard.stop)
        for target in ("src.grounded_chat.call_gemini_llm", "urllib.request.urlopen"):
            guard = patch(target, side_effect=AssertionError(f"Unexpected external call: {target}"))
            guard.start()
            self.addCleanup(guard.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-chat-events-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "retained"
        self.store = StateStore.create(self.root)
        self.addCleanup(lambda: self.store.close())
        self.http_requests = []
        self.log_lines = []
        handler = logging.Handler()
        handler.emit = lambda record: self.log_lines.append(record.getMessage())
        logging.getLogger("techpulse").addHandler(handler)
        self.addCleanup(logging.getLogger("techpulse").removeHandler, handler)

    def transport(self, steps=None, status=200, exc=None):
        def handler(request):
            self.http_requests.append(request)
            if exc is not None:
                raise exc("fixture transport failure", request=request)
            if status != 200:
                return httpx.Response(status, content=b"{}")
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=_Stream(steps if steps is not None else _chunks()))
        return httpx.MockTransport(handler)

    def plan(self, request):
        plan = plan_provider_call(request, _credential(), PRICE)
        self.assertTrue(plan.allowed, plan.refusal_reason)
        return plan

    async def run_attempt(self, request=None, *, steps=None, status=200, exc=None, validator=None,
                          events=None, **kwargs):
        request = request or _request()
        kwargs.setdefault("poll_seconds", 0.02)
        return await run_chat_attempt(
            self.store, request, self.plan(request), _credential(), validator or VALIDATOR,
            transport=self.transport(steps, status, exc),
            on_event=(events.append if events is not None else None), **kwargs)

    def stages(self, attempt_id):
        return [e["stage"] for e in self.store.read_chat_events(attempt_id)]

    def db_bytes(self):
        return (self.root / "state.sqlite3").read_bytes()

    def tamper(self, root, sql, params=()):
        with sqlite3.connect(root / "state.sqlite3") as db:
            db.execute(sql, params)


class StorageAndSchemaTests(_Base):
    async def test_schema_v6_is_created_and_survives_restart(self):
        self.assertEqual(self.store.schema_version(), 6)
        tables = {r[0] for r in self.store._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"chat_attempts", "chat_events"} <= tables)
        self.store.close()
        with StateStore.open(self.root) as reopened:
            self.assertEqual(reopened.schema_version(), 6)
            self.assertEqual(reopened.read_chat_attempts(), [])
        self.store = StateStore.open(self.root)

    async def test_v5_to_v6_migration_preserves_data_and_rolls_back_cleanly(self):
        self.store.put_artifact("art-1", "article", b"retained body", {})
        self.store.close()
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            db.execute("DROP TABLE chat_events")
            db.execute("DROP TABLE chat_attempts")
            db.execute("PRAGMA user_version = 5")
        with StateStore.open(self.root) as migrated:
            self.assertEqual(migrated.schema_version(), 6)
            self.assertEqual(migrated.read_artifact("art-1")[0], b"retained body")
            self.assertEqual(migrated.read_chat_attempts(), [])
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            db.execute("DROP TABLE chat_events")
            db.execute("DROP TABLE chat_attempts")
            db.execute("CREATE TABLE chat_events (obstruction TEXT)")
            db.execute("PRAGMA user_version = 5")
        with self.assertRaises(StoreIntegrityError):
            StateStore.open(self.root)
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertIsNone(db.execute(
                "SELECT name FROM sqlite_master WHERE name = 'chat_attempts'").fetchone())
        self.store = StateStore.create(Path(self.tmp.name) / "fresh")

    async def test_v5_store_with_existing_valid_chat_tables_migrates_by_version_bump_only(self):
        record = await self.run_attempt()
        self.store.close()
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            db.execute("DROP INDEX chat_attempts_one_running_per_request")
            db.execute("PRAGMA user_version = 5")
        with StateStore.open(self.root) as migrated:
            self.assertEqual(migrated.schema_version(), 6)
            self.assertEqual(migrated.read_chat_attempts(attempt_id=record.attempt_id)[0]["state"], "complete")
            index = migrated._db.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'chat_attempts_one_running_per_request'").fetchone()
            self.assertIsNotNone(index)
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            db.execute("DROP TABLE chat_events")
            db.execute("CREATE TABLE chat_events (obstruction TEXT)")
            db.execute("PRAGMA user_version = 5")
        with self.assertRaises(StoreIntegrityError):  # both tables present but one is incompatible
            StateStore.open(self.root)
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)
        self.store = StateStore.create(Path(self.tmp.name) / "fresh")

    async def test_schema_shape_corruption_fails_closed_on_open(self):
        self.store.close()
        with sqlite3.connect(self.root / "state.sqlite3") as db:
            db.execute("DROP TABLE chat_events")
            db.execute("CREATE TABLE chat_events (sequence INTEGER PRIMARY KEY)")
        with self.assertRaises(StoreIntegrityError):
            StateStore.open(self.root)
        self.store = StateStore.create(Path(self.tmp.name) / "fresh")

    async def test_tampered_chat_state_fails_closed_on_open(self):
        tampers = {
            "digest": ("UPDATE chat_attempts SET answer_digest = ?", ("b" * 64,)),
            "event_gap": ("DELETE FROM chat_events WHERE sequence = 2", ()),
            "generation": ("UPDATE chat_attempts SET generation = 5", ()),
            "terminal_event": ("DELETE FROM chat_events WHERE stage = 'terminal'", ()),
        }
        for name, (sql, params) in tampers.items():
            with self.subTest(name):
                root = Path(self.tmp.name) / f"tamper-{name}"
                store = StateStore.create(root)
                request = _request()
                plan = plan_provider_call(request, _credential(), PRICE)
                record = await run_chat_attempt(
                    store, request, plan, _credential(), VALIDATOR,
                    transport=self.transport(), poll_seconds=0.02)
                self.assertEqual(record.state, "complete")
                store.close()
                self.tamper(root, sql, params)
                with self.assertRaises(StoreIntegrityError):
                    StateStore.open(root)

    async def test_schema_check_rejects_complete_row_without_result(self):
        request = _request()
        record = await self.run_attempt(request, status=401)
        self.assertEqual(record.state, "failed")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store._db.execute(
                "UPDATE chat_attempts SET state = 'complete' WHERE attempt_id = ?", (record.attempt_id,))
        self.store._db.rollback()

    async def test_running_row_forced_terminal_without_event_fails_closed(self):
        start = start_chat_attempt(self.store, _request())
        self.store.close()
        self.tamper(self.root, "UPDATE chat_attempts SET state='failed', generation=2, "
                    "terminal_reason='x', terminal_at_utc='2026-12-07T00:00:00+00:00' "
                    "WHERE attempt_id = ?", (start.attempt.attempt_id,))
        with self.assertRaises(StoreIntegrityError):
            StateStore.open(self.root)
        self.store = StateStore.create(Path(self.tmp.name) / "fresh")

    async def test_concurrent_stop_and_complete_leave_exactly_one_terminal_state(self):
        for i in range(15):
            request = _request(request_id=f"race-{i}")
            aid = start_chat_attempt(self.store, request).attempt.attempt_id
            answer = json.dumps({"status": "validated", "answer_digest": "a" * 64, "attempt_id": aid,
                                 "request_id": request.request_id, "episode_id": request.episode_id,
                                 "answer_text": "x"})
            results, barrier = {}, threading.Barrier(2)
            now = "2026-12-07T00:00:00+00:00"

            def finisher():
                with StateStore.open(self.root) as other:
                    barrier.wait()
                    results["finish"] = other.finish_chat_attempt(
                        aid, 1, answer_json=answer, answer_digest="a" * 64, finish_reason="STOP",
                        actual_provider="gemini", actual_model="m", usage_json="{}",
                        actual_cost_usd="0.001", observed_at_utc=now)

            def stopper():
                with StateStore.open(self.root) as other:
                    barrier.wait()
                    results["stop"] = other.mark_chat_terminal(aid, "cancelled", "user_stop", now)

            threads = [threading.Thread(target=finisher), threading.Thread(target=stopper)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(sorted([results["finish"], results["stop"]]), [False, True])
            terminal = [e for e in self.store.read_chat_events(aid) if e["stage"] == "terminal"]
            self.assertEqual(len(terminal), 1)
            row = self.store.read_chat_attempts(attempt_id=aid)[0]
            self.assertEqual(row["state"], "complete" if results["finish"] else "cancelled")
            self.assertEqual(terminal[0]["status"], row["state"])
        self.store.close()
        self.store = StateStore.open(self.root)


class StartEventAndReplayTests(_Base):
    async def test_start_requires_ready_verified_request(self):
        good = _request()
        with self.assertRaises(ChatEventError) as ctx:
            start_chat_attempt(self.store, replace(good, question="Tampered?"))
        self.assertEqual(ctx.exception.code, "request_digest_mismatch")
        blocked = replace(good, status="dispatch_blocked", dispatch_allowed=False)
        blocked = replace(blocked, request_digest=compute_request_digest(blocked))
        with self.assertRaises(ChatEventError) as ctx:
            start_chat_attempt(self.store, blocked)
        self.assertEqual(ctx.exception.code, "request_not_dispatchable")
        with self.assertRaises(ChatEventError):
            start_chat_attempt(self.store, "not-a-request")
        keyed = _request(question="my key AIzaSyAAAAAAAAAAAAAAAAAAAA leaked")
        with self.assertRaises(ChatEventError) as ctx:
            start_chat_attempt(self.store, keyed)
        self.assertEqual(ctx.exception.code, "secret_like_value")
        self.assertEqual(self.store.read_chat_attempts(), [])

    async def test_start_saves_running_attempt_with_first_event_and_dedups_replay(self):
        request = _request()
        first = start_chat_attempt(self.store, request)
        self.assertTrue(first.created)
        self.assertEqual((first.attempt.state, first.attempt.generation), ("running", 1))
        self.assertEqual(first.attempt.question, request.question)
        self.assertEqual(self.stages(first.attempt.attempt_id), ["request_saved"])
        replay = start_chat_attempt(self.store, request)
        self.assertFalse(replay.created)
        self.assertEqual(replay.attempt, first.attempt)
        self.assertEqual(len(self.store.read_chat_attempts()), 1)
        conflicting = _request(request_id="req-other", key=request.client_idempotency_key)
        with self.assertRaises(ChatEventError) as ctx:
            start_chat_attempt(self.store, conflicting)
        self.assertEqual(ctx.exception.code, "idempotency_key_conflict")

    async def test_replayed_run_never_dispatches_a_second_provider_call(self):
        request = _request()
        first = await self.run_attempt(request)
        self.assertEqual(first.state, "complete")
        self.assertEqual(len(self.http_requests), 1)
        again = await self.run_attempt(request)
        self.assertEqual(again, first)
        self.assertEqual(len(self.http_requests), 1)

    async def test_record_event_is_monotonic_deduplicated_and_rejects_late_or_forbidden_writes(self):
        request = _request()
        attempt = start_chat_attempt(self.store, request).attempt
        aid = attempt.attempt_id
        second = record_event(self.store, aid, 1, 2, stage="evidence_loaded", reason="passages:1")
        self.assertEqual(second.sequence, 2)
        again = record_event(self.store, aid, 1, 2, stage="evidence_loaded", reason="passages:1")
        self.assertEqual(again, second)
        with self.assertRaises(ChatEventError) as ctx:
            record_event(self.store, aid, 1, 2, stage="provider_started")
        self.assertEqual(ctx.exception.code, "event_sequence_conflict")
        with self.assertRaises(ChatEventError) as ctx:
            record_event(self.store, aid, 1, 9, stage="provider_started")
        self.assertEqual(ctx.exception.code, "event_sequence_gap")
        for bad in ({"stage": "answer_delta"}, {"stage": "terminal"},
                    {"stage": "provider_started", "text": "answer text"},
                    {"stage": "provider_summary", "kind": "provider_summary", "text": "x" * 2001},
                    {"stage": "provider_summary", "kind": "provider_summary", "text": "AIzaSyAAAAAAAAAAAAAAAAAAAA"},
                    {"stage": "provider_started", "reason": "bad reason \n newline"}):
            with self.subTest(bad):
                with self.assertRaises(ChatEventError):
                    record_event(self.store, aid, 1, 3, **bad)
        stop_chat_attempt(self.store, aid)
        with self.assertRaises(LateEventRejected):
            record_event(self.store, aid, 1, 3, stage="provider_started")
        self.assertEqual(len(self.store.read_chat_events(aid)), 3)  # request_saved, evidence_loaded, terminal

    async def test_stall_timeout_argument_is_validated_before_any_write(self):
        for bad in (0, -1, float("nan"), float("inf"), True, "5"):
            with self.subTest(bad):
                with self.assertRaises(ChatEventError):
                    await self.run_attempt(stall_timeout_seconds=bad)
        self.assertEqual(self.store.read_chat_attempts(), [])
        self.assertEqual(self.http_requests, [])


class NormalPathTests(_Base):
    async def test_validated_answer_persists_with_ordered_events_and_provider_result(self):
        delivered = []
        request = _request()
        record = await self.run_attempt(request, events=delivered)
        self.assertEqual(record.state, "complete")
        self.assertEqual(record.terminal_reason, "validated")
        self.assertEqual(record.generation, 2)
        self.assertEqual(record.finish_reason, "STOP")
        self.assertEqual((record.actual_provider, record.actual_model), ("gemini", "gemini-3.6-flash"))
        self.assertEqual(json.loads(record.usage_json)["input_tokens"], 1200)
        self.assertTrue(record.actual_cost_usd)
        answer = json.loads(record.answer_json)
        self.assertEqual(answer["status"], "validated")
        self.assertEqual(answer["answer_text"], "PineDB uses tiered compaction.")
        self.assertEqual(answer["episode_id"], "ep-200")
        self.assertEqual(answer["cited_passages"], [PID])
        self.assertFalse(answer["explanation"]["derived_from_thought_summary"])
        self.assertEqual(self.stages(record.attempt_id), [
            "request_saved", "evidence_loaded", "provider_started", "provider_finished",
            "provider_summary", "validation_started", "terminal"])
        self.assertEqual([e.stage for e in delivered],
                         self.stages(record.attempt_id))  # every event delivered after storage
        self.assertTrue(all(isinstance(e, ChatEventRecord) for e in delivered))
        self.assertEqual([e.sequence for e in delivered], list(range(1, 8)))
        self.assertEqual(len(self.http_requests), 1)

    async def test_provider_summary_is_bounded_labelled_text_that_never_feeds_the_answer(self):
        thought = ("Reasoning about " + "T" * 5000 + f" with key {GEMINI_KEY}")
        record = await self.run_attempt(steps=_chunks(thought=thought))
        self.assertEqual(record.state, "complete")
        summaries = [e for e in self.store.read_chat_events(record.attempt_id) if e["kind"] == "provider_summary"]
        self.assertEqual(len(summaries), 1)
        self.assertLessEqual(len(summaries[0]["text"]), 2000)
        self.assertNotIn(GEMINI_KEY, summaries[0]["text"])
        self.assertEqual(summaries[0]["stage"], "provider_summary")
        self.assertNotIn("Reasoning about", record.answer_json)
        answer = json.loads(record.answer_json)
        self.assertFalse(answer["explanation"]["derived_from_thought_summary"])
        self.assertNotIn(GEMINI_KEY.encode(), self.db_bytes())

    async def test_conversation_reads_completed_turns_and_open_attempts_in_order(self):
        failed = await self.run_attempt(_request(request_id="req-f", episode_id="ep-200"), status=401)
        done = await self.run_attempt(_request(request_id="req-ok", episode_id="ep-200",
                                               question="Second question?"))
        self.assertEqual((failed.state, done.state), ("failed", "complete"))
        view = read_chat_conversation(self.store, "ep-200")
        self.assertTrue(view.history_complete)
        self.assertEqual([t.turn_id for t in view.completed_turns], [done.attempt_id])
        turn = view.completed_turns[0]
        self.assertTrue(turn.completed)
        self.assertEqual((turn.question, turn.answer), ("Second question?", "PineDB uses tiered compaction."))
        self.assertEqual(turn.cited_article_ids, (UNIT_A.article_id,))
        self.assertEqual([a.attempt_id for a in view.open_attempts], [failed.attempt_id])
        self.assertEqual(view.open_attempts[0].question, "How does PineDB compact?")
        self.assertEqual([aid for aid, _ in view.events], [failed.attempt_id, done.attempt_id])
        for _, events in view.events:
            self.assertEqual([e.sequence for e in events], list(range(1, len(events) + 1)))

    async def test_event_gap_shows_history_incomplete_instead_of_inventing_steps(self):
        record = await self.run_attempt()
        self.assertTrue(read_chat_conversation(self.store, "ep-200").history_complete)
        self.tamper(self.root, "DELETE FROM chat_events WHERE attempt_id = ? AND sequence = 3",
                    (record.attempt_id,))
        view = read_chat_conversation(self.store, "ep-200")
        self.assertFalse(view.history_complete)
        self.assertEqual([e.sequence for e in view.events[0][1]], [1, 2, 4, 5, 6, 7])

    async def test_two_episodes_never_share_events_or_history(self):
        a = await self.run_attempt(_request(request_id="req-a", episode_id="ep-A", key="same-key"))
        b = await self.run_attempt(_request(request_id="req-b", episode_id="ep-B", key="same-key"))
        self.assertEqual((a.state, b.state), ("complete", "complete"))
        view_a = read_chat_conversation(self.store, "ep-A")
        view_b = read_chat_conversation(self.store, "ep-B")
        self.assertEqual([aid for aid, _ in view_a.events], [a.attempt_id])
        self.assertEqual([aid for aid, _ in view_b.events], [b.attempt_id])
        self.assertTrue(all(t.episode_id == "ep-A" for t in view_a.completed_turns))
        self.assertTrue(all(e.attempt_id == b.attempt_id for _, ev in view_b.events for e in ev))


class StopTimeoutAndLateEventTests(_Base):
    async def _start_blocked(self, steps, **kwargs):
        started = asyncio.Event()

        def on_event(event):
            if event.stage == "provider_started":
                started.set()

        request = kwargs.pop("request", None) or _request()
        task = asyncio.ensure_future(run_chat_attempt(
            self.store, request, self.plan(request), _credential(), VALIDATOR,
            transport=self.transport(steps), on_event=on_event, **kwargs))
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.sleep(0.1)
        return request, task

    async def test_stop_then_late_complete_is_rejected_and_never_overwrites_cancelled(self):
        gate = asyncio.Event()
        chunks = _chunks()
        request, task = await self._start_blocked(
            [chunks[0], ("wait", gate), chunks[1], chunks[2]], poll_seconds=5)
        stopped = stop_chat_attempt(self.store, request.attempt_id)  # provider is not told
        self.assertEqual((stopped.state, stopped.terminal_reason), ("cancelled", "user_stop"))
        gate.set()  # the stream now completes late
        final = await asyncio.wait_for(task, 5)
        self.assertEqual((final.state, final.terminal_reason), ("cancelled", "user_stop"))
        self.assertIsNone(final.answer_json)
        stages = self.stages(request.attempt_id)
        self.assertEqual(stages.count("terminal"), 1)
        self.assertEqual(stages[-1], "terminal")
        self.assertNotIn("validation_started", stages)
        with self.assertRaises(LateEventRejected):
            record_event(self.store, request.attempt_id, 1, 99, stage="provider_finished")
        late_answer = json.dumps({
            "status": "validated", "answer_digest": "a" * 64, "attempt_id": request.attempt_id,
            "request_id": request.request_id, "episode_id": request.episode_id, "answer_text": "late"})
        self.assertFalse(self.store.finish_chat_attempt(
            request.attempt_id, 1, answer_json=late_answer, answer_digest="a" * 64,
            finish_reason="STOP", actual_provider="gemini", actual_model="m", usage_json="{}",
            actual_cost_usd="0.1", observed_at_utc="2026-12-07T00:00:00+00:00"))
        self.assertFalse(self.store.mark_chat_terminal(
            request.attempt_id, "failed", "late", "2026-12-07T00:00:00+00:00", expected_generation=1))
        self.assertEqual(self.store.read_chat_attempts(attempt_id=request.attempt_id)[0]["state"], "cancelled")

    async def test_stop_cancels_a_silently_stalled_provider_promptly(self):
        cancel = threading.Event()
        never = asyncio.Event()
        chunks = _chunks()
        request, task = await self._start_blocked(
            [chunks[0], ("wait", never)], cancel_event=cancel, poll_seconds=0.02,
            timeout_seconds=30, stall_timeout_seconds=30)
        stopped = stop_chat_attempt(self.store, request.attempt_id, cancel_event=cancel)
        self.assertEqual(stopped.state, "cancelled")
        self.assertTrue(cancel.is_set())
        final = await asyncio.wait_for(task, 5)
        self.assertEqual(final.state, "cancelled")
        self.assertIsNone(final.answer_json)
        again = stop_chat_attempt(self.store, request.attempt_id)  # terminal: unchanged
        self.assertEqual(again, final)

    async def test_stall_marks_timeout_first_then_cancels_and_late_complete_is_rejected(self):
        chunks = _chunks()
        request, task = await self._start_blocked(
            [chunks[0], ("sleep", 0.6), chunks[1], chunks[2]],
            stall_timeout_seconds=0.15, timeout_seconds=30, poll_seconds=0.02)
        final = await asyncio.wait_for(task, 5)
        self.assertEqual((final.state, final.terminal_reason), ("timeout", "stall_timeout"))
        self.assertNotEqual(final.state, "cancelled")  # Stop and timeout are separate terminals
        self.assertIsNone(final.answer_json)
        await asyncio.sleep(0.8)  # the stream's late completion window
        row = self.store.read_chat_attempts(attempt_id=request.attempt_id)[0]
        self.assertEqual((row["state"], row["answer_json"]), ("timeout", None))
        stages = self.stages(request.attempt_id)
        self.assertEqual(stages.count("terminal"), 1)
        self.assertNotIn("provider_finished", stages)
        with self.assertRaises(LateEventRejected):
            record_event(self.store, request.attempt_id, 1, 99, stage="provider_finished")

    async def test_total_timeout_is_enforced_by_the_watchdog(self):
        chunks = _chunks()

        async def ticking():
            for _ in range(200):
                await asyncio.sleep(0.02)
                yield chunks[0]

        class Ticker(httpx.AsyncByteStream):
            async def __aiter__(self):
                async for piece in ticking():
                    yield piece

        def handler(request):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Ticker())

        request = _request()
        final = await run_chat_attempt(
            self.store, request, self.plan(request), _credential(), VALIDATOR,
            transport=httpx.MockTransport(handler), stall_timeout_seconds=30,
            total_timeout_seconds=0.3, timeout_seconds=30, poll_seconds=0.02)
        self.assertEqual((final.state, final.terminal_reason), ("timeout", "total_timeout"))

    async def test_caller_cancel_event_without_stop_marks_cancelled_once(self):
        cancel = threading.Event()
        never = asyncio.Event()
        chunks = _chunks()
        request, task = await self._start_blocked(
            [chunks[0], ("wait", never)], cancel_event=cancel, poll_seconds=0.02,
            timeout_seconds=30, stall_timeout_seconds=30)
        cancel.set()
        final = await asyncio.wait_for(task, 5)
        self.assertEqual((final.state, final.terminal_reason), ("cancelled", "cancel_requested"))
        self.assertEqual(self.stages(request.attempt_id).count("terminal"), 1)


class BrokenAndInvalidOutputTests(_Base):
    async def assert_failed(self, record, reason, state="failed"):
        self.assertEqual((record.state, record.terminal_reason), (state, reason))
        self.assertIsNone(record.answer_json)
        self.assertIsNone(record.answer_digest)
        self.assertEqual(self.stages(record.attempt_id)[-1], "terminal")
        self.assertEqual(read_chat_conversation(self.store, record.episode_id).completed_turns, ())

    async def test_broken_or_limit_stopped_streams_never_claim_completion(self):
        chunks = _chunks()
        cases = {
            "transport_break": (dict(steps=[chunks[0], chunks[1], ("raise", httpx.ReadError("broke"))]),
                                "broken_stream:transport_failure", "failed"),
            "no_finish": (dict(steps=_chunks(finish=None)), "broken_stream:incomplete_stream", "failed"),
            "max_tokens": (dict(steps=_chunks(finish="MAX_TOKENS")), "broken_stream:output_cap_reached", "failed"),
            "cap_breach": (dict(steps=_chunks(out_tokens=3000)), "broken_stream:cap_breached", "failed"),
            "model_mismatch": (dict(steps=_chunks(model="gemini-3.6-flash-lite")),
                               "broken_stream:model_mismatch", "failed"),
            "abnormal": (dict(steps=_chunks(finish="SAFETY")), "broken_stream:abnormal_finish", "failed"),
            "auth": (dict(status=401), "auth_failure", "failed"),
            "quota": (dict(status=429), "quota_failure", "failed"),
            "provider_http": (dict(status=500), "provider_failure", "failed"),
            "provider_timeout": (dict(status=504), "provider_timeout", "timeout"),
        }
        for index, (name, (kwargs, reason, state)) in enumerate(cases.items()):
            with self.subTest(name):
                request = _request(request_id=f"req-broken-{index}")
                record = await self.run_attempt(request, **kwargs)
                await self.assert_failed(record, reason, state)
                self.assertIn("provider_finished", self.stages(record.attempt_id))

    async def test_validation_failure_persists_no_answer_text_and_no_draft(self):
        cases = {
            "uncited": (f"{DRAFT_MARKER} claims things here.", "validation_failed:uncited_sentence"),
            "foreign": (f"{DRAFT_MARKER} cited elsewhere [nope].", "validation_failed:foreign_citation"),
            "unsupported": (f"impossible_claim {DRAFT_MARKER} [{PID}].",
                            "validation_failed:c-1:verdict_insufficient"),
            "numeric": (f"{DRAFT_MARKER} uses 5 tiers [{PID}].",
                        "validation_failed:c-1:numeric_or_unit_mismatch"),
        }
        for index, (name, (draft, reason)) in enumerate(cases.items()):
            with self.subTest(name):
                delivered = []
                request = _request(request_id=f"req-val-{index}")
                record = await self.run_attempt(
                    request, steps=_chunks(text=(draft, "")), events=delivered)
                await self.assert_failed(record, reason)
                self.assertNotIn(DRAFT_MARKER.encode(), self.db_bytes())
                self.assertFalse(any(DRAFT_MARKER in (e.text or "") or DRAFT_MARKER in e.reason
                                     for e in delivered))

    async def test_answer_delta_text_is_never_forwarded_or_persisted_before_validation(self):
        delivered = []
        draft_a, draft_b = f"{DRAFT_MARKER}-PART-ONE ", "uncited ending."
        record = await self.run_attempt(steps=_chunks(text=(draft_a, draft_b)), events=delivered)
        self.assertEqual(record.state, "failed")
        self.assertNotIn(b"PART-ONE", self.db_bytes())
        self.assertFalse(any("PART-ONE" in repr(e) for e in delivered))
        # A validated answer's text is retained only after C06 validation passes.
        ok = await self.run_attempt(_request(request_id="req-ok"), events=delivered)
        self.assertEqual(ok.state, "complete")
        self.assertFalse(any("tiered compaction" in repr(e) for e in delivered))

    async def test_validator_exceptions_and_invalid_results_fail_without_persisting(self):
        def exploding(request, draft):
            raise RuntimeError(f"boom {draft}")

        record = await self.run_attempt(_request(request_id="req-x1"), validator=exploding)
        await self.assert_failed(record, "validator_error")
        record = await self.run_attempt(_request(request_id="req-x2"), validator=lambda r, d: "not-answer")
        await self.assert_failed(record, "validator_invalid_result")

        def forged(request, draft):
            answer = VALIDATOR(request, draft)
            return replace(answer, answer_text="Forged prose that was never validated.")

        record = await self.run_attempt(_request(request_id="req-x3"), validator=forged)
        await self.assert_failed(record, "validation_failed:unverified_answer")
        self.assertNotIn(b"Forged prose", self.db_bytes())

    async def test_plan_for_another_request_is_refused_before_dispatch(self):
        request = _request(request_id="req-plan")
        other_plan = self.plan(_request(request_id="req-other-plan"))
        record = await run_chat_attempt(
            self.store, request, other_plan, _credential(), VALIDATOR,
            transport=self.transport(), poll_seconds=0.02)
        await self.assert_failed(record, "plan_mismatch")
        self.assertEqual(self.http_requests, [])


class ParserTests(unittest.TestCase):
    def test_parse_maps_markers_to_request_passages_and_normalizes_sentences(self):
        request = _request(passages=(_passage(UNIT_A, 0), _passage(UNIT_B, 0)))
        parsed = parse_cited_answer(
            f"PineDB uses tiered compaction [{PID}]. OakStore batches writes [{PID_B}] [{PID}].", request)
        self.assertTrue(parsed.valid, parsed.failure_reason)
        self.assertEqual(parsed.output_sentences,
                         ("PineDB uses tiered compaction.", "OakStore batches writes."))
        self.assertEqual(parsed.answer_text, "PineDB uses tiered compaction. OakStore batches writes.")
        first, second = parsed.claims
        self.assertEqual(first.citations[0].passage_id, PID)
        self.assertEqual(first.citations[0].quoted_span, UNIT_A.passages[0].text)
        self.assertFalse(first.cross_article_relation)
        self.assertTrue(second.cross_article_relation)
        self.assertEqual(second.publisher_attribution, "Birch Press")

    def test_parse_fails_closed_on_uncited_foreign_or_unsafe_drafts(self):
        request = _request()
        cases = {
            "": "unsafe_or_empty_draft",
            "   ": "unsafe_or_empty_draft",
            "x\x00y": "unsafe_or_empty_draft",
            "No citation here.": "uncited_sentence",
            f"Cited [{PID}]. Uncited second.": "uncited_sentence",
            "Foreign [not-a-passage].": "foreign_citation",
            f"[{PID}]": "empty_sentence",
            ('A [' + PID + ']. ') * 101: "too_many_sentences",
        }
        for draft, reason in cases.items():
            with self.subTest(draft[:20]):
                parsed = parse_cited_answer(draft, request)
                self.assertFalse(parsed.valid)
                self.assertEqual(parsed.failure_reason, reason)
                self.assertEqual((parsed.claims, parsed.output_sentences), ((), ()))
        self.assertEqual(parse_cited_answer(None, request).failure_reason, "unsafe_or_empty_draft")
        self.assertEqual(parse_cited_answer("x [a]", "not-a-request").failure_reason, "invalid_chat_request")

    def test_parser_never_forms_claims_from_user_history_or_other_passages(self):
        request = _request()
        parsed = parse_cited_answer(f"Earlier answer [{PID_B}].", request)  # PID_B is not in this request
        self.assertFalse(parsed.valid)
        self.assertEqual(parsed.failure_reason, "foreign_citation")

    def test_parse_splits_newlines_bullets_and_unicode_terminators(self):
        request = _request(passages=(_passage(UNIT_A, 0), _passage(UNIT_B, 0)))
        uncited_cases = [
            f"Fact A is true。 Unsupported claim B is also true; Fact C is true [{PID}].",
            f"- bullet one\n- bullet two [{PID}].",
            f"* bullet one\n* bullet two [{PID}].",
            f"1. item one\n2. item two [{PID}].",
            f"(1) first (2) second [{PID}].",
            f"Wait… Other [{PID}]!",
            f"First claim？Second claim [{PID}]？",
            f"First claim！Second claim [{PID}]！",
        ]
        for draft in uncited_cases:
            with self.subTest(draft=draft):
                parsed = parse_cited_answer(draft, request)
                self.assertFalse(parsed.valid)
                self.assertEqual(parsed.failure_reason, "uncited_sentence")
                self.assertEqual((parsed.claims, parsed.output_sentences), ((), ()))

        self.assertEqual(parse_cited_answer(f"-\n- bullet [{PID}].", request).failure_reason, "empty_sentence")

        valid_cases = [
            (
                f"- PineDB uses tiered compaction [{PID}].\n- OakStore batches writes [{PID_B}].",
                ("PineDB uses tiered compaction.", "OakStore batches writes."),
            ),
            (
                f"1. PineDB uses tiered compaction [{PID}]\n2. OakStore batches writes [{PID_B}]",
                ("PineDB uses tiered compaction", "OakStore batches writes"),
            ),
            (
                f"PineDB uses tiered compaction [{PID}]。OakStore batches writes [{PID_B}]！",
                ("PineDB uses tiered compaction。", "OakStore batches writes！"),
            ),
            (
                f"分层压缩 [{PID}]。分批写入 [{PID_B}]？",
                ("分层压缩。", "分批写入？"),
            ),
        ]
        for draft, expected_sentences in valid_cases:
            with self.subTest(valid=draft):
                parsed = parse_cited_answer(draft, request)
                self.assertTrue(parsed.valid, parsed.failure_reason)
                self.assertEqual(parsed.output_sentences, expected_sentences)
                self.assertEqual(len(parsed.claims), 2)
                self.assertEqual(parsed.claims[0].citations[0].passage_id, PID)
                self.assertEqual(parsed.claims[1].citations[0].passage_id, PID_B)


class RetryAndReconcileTests(_Base):
    async def test_manual_retry_keeps_episode_question_and_history_and_dedups_by_key(self):
        request = _request()
        failed = await self.run_attempt(request, status=401)
        self.assertEqual(failed.state, "failed")
        result = retry_chat_attempt(self.store, failed.attempt_id, "req-1:attempt-2", prior_request=request)
        self.assertFalse(result.deduplicated)
        retry = result.request
        self.assertEqual((retry.episode_id, retry.question, retry.completed_history),
                         (request.episode_id, request.question, request.completed_history))
        self.assertEqual((retry.attempt_id, retry.attempt_number), ("req-1:attempt-2", 2))
        self.assertNotEqual(retry.client_idempotency_key, request.client_idempotency_key)
        self.assertEqual(len(self.store.read_chat_attempts()), 1)  # nothing is dispatched or stored yet
        done = await self.run_attempt(retry)
        self.assertEqual(done.state, "complete")
        self.assertEqual(done.attempt_number, 2)
        self.assertEqual(len(self.http_requests), 2)
        replay = retry_chat_attempt(self.store, failed.attempt_id, "req-1:attempt-2", prior_request=request)
        self.assertTrue(replay.deduplicated)
        self.assertEqual(replay.attempt, done)
        self.assertEqual(len(self.store.read_chat_attempts()), 2)
        view = read_chat_conversation(self.store, "ep-200")
        self.assertEqual([t.question for t in view.completed_turns], [request.question])
        self.assertEqual([a.attempt_id for a in view.open_attempts], [failed.attempt_id])

    async def test_retry_is_refused_for_complete_running_unknown_superseded_or_mismatched(self):
        request = _request()
        done = await self.run_attempt(request)
        with self.assertRaises(ChatEventError) as ctx:
            retry_chat_attempt(self.store, done.attempt_id, "x", prior_request=request)
        self.assertEqual(ctx.exception.code, "retry_of_completed_attempt")
        with self.assertRaises(ChatEventError) as ctx:
            retry_chat_attempt(self.store, "missing", "x", prior_request=request)
        self.assertEqual(ctx.exception.code, "unknown_attempt")

        r2 = _request(request_id="req-2")
        failed = await self.run_attempt(r2, status=500)
        with self.assertRaises(ChatEventError) as ctx:
            retry_chat_attempt(self.store, failed.attempt_id, "req-2:attempt-2",
                               prior_request=replace(r2, question="Different?"))
        self.assertEqual(ctx.exception.code, "prior_request_mismatch")
        second = retry_chat_attempt(self.store, failed.attempt_id, "req-2:attempt-2", prior_request=r2).request
        start_chat_attempt(self.store, second)  # attempt 2 is now running
        with self.assertRaises(ChatEventError) as ctx:
            retry_chat_attempt(self.store, failed.attempt_id, "req-2:attempt-3",
                               prior_request=r2, client_idempotency_key="other-key")
        self.assertEqual(ctx.exception.code, "attempt_already_running")
        with self.assertRaises(ChatEventError) as ctx:
            retry_chat_attempt(self.store, second.attempt_id, "req-2:attempt-3", prior_request=second)
        self.assertEqual(ctx.exception.code, "retry_of_running_attempt")
        with self.assertRaises(ChatEventError) as ctx:  # one non-terminal attempt per request
            start_chat_attempt(self.store, _request(request_id="req-2", attempt_number=3))
        self.assertEqual(ctx.exception.code, "attempt_already_running")
        stop_chat_attempt(self.store, second.attempt_id)
        with self.assertRaises(ChatEventError) as ctx:
            retry_chat_attempt(self.store, failed.attempt_id, "req-2:attempt-3",
                               prior_request=r2, client_idempotency_key="other-key")
        self.assertEqual(ctx.exception.code, "retry_of_superseded_attempt")

    async def test_retry_blocked_by_settings_returns_reason_without_storing_or_dispatching(self):
        request = _request()
        failed = await self.run_attempt(request, status=500)
        broken = _settings_payload()
        broken["approved_chat_available"] = False
        result = retry_chat_attempt(self.store, failed.attempt_id, "req-1:attempt-2",
                                    prior_request=request, settings_source=broken)
        self.assertFalse(result.request.dispatch_allowed)
        self.assertTrue(result.blocking_reason)
        self.assertIsNone(result.attempt)
        self.assertEqual(len(self.store.read_chat_attempts()), 1)
        self.assertEqual(read_chat_conversation(self.store, "ep-200").open_attempts[0].question, request.question)

    async def test_restart_reconciles_running_attempts_to_interrupted_without_provider_call(self):
        request = _request()
        started = start_chat_attempt(self.store, request).attempt
        self.assertEqual(started.state, "running")
        self.store.close()
        self.store = StateStore.open(self.root)
        interrupted = reconcile_interrupted_attempts(self.store)
        self.assertEqual([(a.attempt_id, a.state, a.terminal_reason) for a in interrupted],
                         [(started.attempt_id, "interrupted", "process_restart")])
        self.assertEqual(self.http_requests, [])
        self.assertEqual(reconcile_interrupted_attempts(self.store), ())
        row = self.store.read_chat_attempts(attempt_id=started.attempt_id)[0]
        self.assertEqual(row["question"], request.question)
        self.assertEqual(self.stages(started.attempt_id), ["request_saved", "terminal"])
        self.store.close()
        self.store = StateStore.open(self.root)  # reopens and verifies
        retry = retry_chat_attempt(self.store, started.attempt_id, "req-1:attempt-2", prior_request=request)
        self.assertEqual(retry.request.question, request.question)


class PersistenceFailureAndSecretTests(_Base):
    async def test_event_write_failure_mid_stream_fails_closed_and_cancels_upstream(self):
        original = self.store.append_chat_event
        cancel = threading.Event()

        def flaky(attempt_id, generation, sequence, kind, stage, *args):
            if stage == "provider_finished":
                raise sqlite3.OperationalError("disk I/O error")
            return original(attempt_id, generation, sequence, kind, stage, *args)

        self.store.append_chat_event = flaky
        delivered = []
        record = await self.run_attempt(cancel_event=cancel, events=delivered)
        self.assertEqual((record.state, record.terminal_reason), ("failed", "persistence_unavailable"))
        self.assertIsNone(record.answer_json)
        self.assertTrue(cancel.is_set())
        self.assertNotIn(b"tiered compaction", self.db_bytes())
        self.assertNotIn("validation_started", self.stages(record.attempt_id))
        self.assertFalse(any("tiered" in repr(e) for e in delivered))

    async def test_liveness_read_failure_mid_stream_fails_closed(self):
        original = self.store.read_chat_attempts
        calls = {"n": 0}

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 3:  # the first provider-event liveness check
                raise sqlite3.OperationalError("database is locked")
            return original(**kwargs)

        self.store.read_chat_attempts = flaky
        record = await self.run_attempt()
        self.assertEqual((record.state, record.terminal_reason), ("failed", "persistence_unavailable"))
        self.assertIsNone(record.answer_json)

    async def test_watchdog_liveness_read_failure_maps_to_persistence_unavailable(self):
        original = self.store.read_chat_attempts
        never = asyncio.Event()
        stalled_in_watchdog = False
        cancel = threading.Event()
        chunks = _chunks()

        def on_event(event):
            nonlocal stalled_in_watchdog
            if event.stage == "provider_started":
                stalled_in_watchdog = True

        raised_once = False

        def flaky(**kwargs):
            nonlocal raised_once
            # Fail once the provider stream is waiting inside the watchdog poll loop.
            if stalled_in_watchdog and not raised_once:
                # Skip the immediate on_provider_event for chunks[0]; fail on watchdog poll.
                flaky.polls += 1
                if flaky.polls >= 3:
                    raised_once = True
                    raise sqlite3.OperationalError("database is locked")
            return original(**kwargs)

        flaky.polls = 0
        self.store.read_chat_attempts = flaky
        request = _request()
        record = await run_chat_attempt(
            self.store, request, self.plan(request), _credential(), VALIDATOR,
            transport=self.transport(steps=[chunks[0], ("wait", never)]),
            on_event=on_event, cancel_event=cancel,
            timeout_seconds=30, stall_timeout_seconds=30, poll_seconds=0.02)
        self.assertTrue(raised_once)
        self.assertEqual((record.state, record.terminal_reason), ("failed", "persistence_unavailable"))
        self.assertIsNone(record.answer_json)
        self.assertTrue(cancel.is_set())

    async def test_unrecoverable_store_leaves_running_attempt_for_reconciliation(self):
        original = self.store.append_chat_event

        def flaky(attempt_id, generation, sequence, kind, stage, *args):
            if stage == "provider_started":
                raise sqlite3.OperationalError("disk I/O error")
            return original(attempt_id, generation, sequence, kind, stage, *args)

        self.store.append_chat_event = flaky
        self.store.mark_chat_terminal = lambda *a, **k: (_ for _ in ()).throw(
            sqlite3.OperationalError("disk I/O error"))
        request = _request()
        with self.assertRaises(ChatEventError) as ctx:
            await self.run_attempt(request)
        self.assertEqual(ctx.exception.code, "persistence_unavailable")
        self.assertEqual(self.http_requests, [])
        self.assertEqual(self.store.read_chat_attempts()[0]["state"], "running")
        del self.store.mark_chat_terminal
        interrupted = reconcile_interrupted_attempts(self.store)
        self.assertEqual([a.state for a in interrupted], ["interrupted"])

    async def test_secrets_never_reach_attempts_events_errors_repr_logs_or_database(self):
        delivered = []
        record = await self.run_attempt(events=delivered)
        failed = await self.run_attempt(_request(request_id="req-f"), status=401)
        try:
            start_chat_attempt(self.store, _request(question=f"leak {GEMINI_KEY}"))
        except ChatEventError as exc:
            error_text = f"{exc!r} {exc}"
        surfaces = [repr(record), repr(failed), error_text, " ".join(self.log_lines),
                    " ".join(repr(e) for e in delivered)]
        for row in self.store.read_chat_attempts():
            surfaces.append(json.dumps(row, default=str))
        for attempt_id in (record.attempt_id, failed.attempt_id):
            surfaces.append(json.dumps(self.store.read_chat_events(attempt_id)))
        for surface in surfaces:
            self.assertNotIn(GEMINI_KEY, surface)
        self.assertNotIn(GEMINI_KEY.encode(), self.db_bytes())
        for table in ("chat_attempts", "chat_events"):
            columns = [r[1].lower() for r in self.store._db.execute(f"PRAGMA table_info({table})")]
            self.assertFalse([c for c in columns if any(
                m in c for m in ("key_value", "api_key", "secret", "token", "password", "authorization",
                                 "answer_delta", "raw_reason", "thought_signature"))])

    async def test_secret_like_evidence_in_a_validated_answer_is_not_retained(self):
        # Source evidence that itself carries a key-like value must not be retained in an answer.
        leak = "AIzaSyLEAK0123456789abcdefABCD"
        unit = _make_unit("art-leak", "Cedar Docs", "https://cedar.example.com/leak", [
            ("b1", "paragraph", f"The leaked token {leak} was rotated.", None)])
        request = _request(passages=(_passage(unit, 0),), bound=((unit.article_id, unit.version_id),))
        validator = build_chat_answer_validator(
            units=(unit,), claim_verifier=_strict_verifier, t57_receipt=T57)
        self.assertEqual(validator(request, f"The leaked token {leak} was rotated [{unit.passages[0].passage_id}].").status,
                         "validated")
        record = await self.run_attempt(
            request, validator=validator,
            steps=_chunks(text=(f"The leaked token {leak} was rotated ", f"[{unit.passages[0].passage_id}].")))
        self.assertEqual((record.state, record.terminal_reason),
                         ("failed", "validation_failed:secret_like_content"))
        self.assertIsNone(record.answer_json)
        self.assertNotIn(leak.encode(), self.db_bytes())

    async def test_hyphenated_prose_and_bearer_phrase_pass_while_real_tokens_fail(self):
        prose = "The task-specific-fine-tuning risk-adjusted-return and Bearer of news apply to disk-backed-storage."
        unit = _make_unit("art-prose", "Cedar Docs", "https://cedar.example.com/prose", [
            ("b1", "paragraph", prose, None)])
        pid = unit.passages[0].passage_id
        question = "What is the task-specific-fine-tuning risk-adjusted-return for Bearer of news?"
        request = _request(request_id="req-prose", question=question,
                           passages=(_passage(unit, 0),), bound=((unit.article_id, unit.version_id),))
        validator = build_chat_answer_validator(units=(unit,), claim_verifier=_strict_verifier, t57_receipt=T57)
        thought = "Review task-specific-fine-tuning, risk-adjusted-return, and Bearer of news."
        record = await self.run_attempt(
            request, validator=validator,
            steps=_chunks(text=(prose + " ", f"[{pid}]"), thought=thought))
        self.assertEqual(record.state, "complete")
        self.assertEqual(record.question, question)
        self.assertEqual(json.loads(record.answer_json)["answer_text"], prose)
        summaries = [e["text"] for e in self.store.read_chat_events(record.attempt_id) if e["kind"] == "provider_summary"]
        self.assertEqual(summaries, [thought])

        for bad_secret in (
            "sk-proj-0123456789abcdef",
            "AIzaSyAAAAAAAAAAAAAAAAAAAA",
            "Bearer abcdefghijklmnop1234",
        ):
            with self.subTest(secret=bad_secret[:10]):
                with self.assertRaises(ChatEventError) as ctx:
                    start_chat_attempt(self.store, _request(request_id=f"req-sec-{bad_secret[:6]}",
                                                            question=f"Explain {bad_secret}"))
                self.assertEqual(ctx.exception.code, "secret_like_value")

        # Real token in thought summary is still redacted while prose survives.
        redacted_thought = "Check task-specific-fine-tuning and sk-proj-0123456789abcdef and Bearer abcdefghijklmnop1234."
        r2 = await self.run_attempt(
            _request(request_id="req-redact-summary", question=question,
                     passages=(_passage(unit, 0),), bound=((unit.article_id, unit.version_id),)),
            validator=validator,
            steps=_chunks(text=(prose + " ", f"[{pid}]"), thought=redacted_thought))
        self.assertEqual(r2.state, "complete")
        s2 = [e["text"] for e in self.store.read_chat_events(r2.attempt_id) if e["kind"] == "provider_summary"][0]
        self.assertIn("task-specific-fine-tuning", s2)
        self.assertNotIn("sk-proj-0123456789abcdef", s2)
        self.assertNotIn("abcdefghijklmnop1234", s2)

    async def test_nonstandard_credential_api_key_is_caught_and_redacted(self):
        custom_key = "vault-custom-nonstandard-token-99"
        custom_cred = ResolvedProviderCredential(
            provider="gemini", source="managed", status="configured", available=True,
            credential_revision="cred-rev-7", key_version="kv-1", reason=None, api_key=custom_key)

        bad_q = _request(request_id="req-custom-q", question=f"Why is {custom_key} here?")
        with self.assertRaises(ChatEventError) as ctx:
            await run_chat_attempt(
                self.store, bad_q, self.plan(bad_q), custom_cred, VALIDATOR,
                transport=self.transport(), poll_seconds=0.02)
        self.assertEqual(ctx.exception.code, "secret_like_value")
        self.assertEqual(self.store.read_chat_attempts(request_id="req-custom-q"), [])

        # Custom key (and its long prefix) in thought summary is redacted without leaking.
        req_sum = _request(request_id="req-custom-sum")
        r_sum = await run_chat_attempt(
            self.store, req_sum, self.plan(req_sum), custom_cred, VALIDATOR,
            transport=self.transport(steps=_chunks(thought=f"Saw {custom_key} and {custom_key[:16]}")),
            poll_seconds=0.02)
        self.assertEqual(r_sum.state, "complete")
        sum_text = [e["text"] for e in self.store.read_chat_events(r_sum.attempt_id) if e["kind"] == "provider_summary"][0]
        self.assertNotIn(custom_key, sum_text)
        self.assertNotIn(custom_key[:16], sum_text)
        self.assertNotIn(custom_key.encode(), self.db_bytes())

        # Custom key in validated answer fails closed with no answer persisted.
        unit = _make_unit("art-custom", "Cedar Docs", "https://cedar.example.com/custom", [
            ("b1", "paragraph", f"Rotated {custom_key} safely.", None)])
        pid = unit.passages[0].passage_id
        req_ans = _request(request_id="req-custom-ans", passages=(_passage(unit, 0),),
                           bound=((unit.article_id, unit.version_id),))
        val = build_chat_answer_validator(units=(unit,), claim_verifier=_strict_verifier, t57_receipt=T57)
        r_ans = await run_chat_attempt(
            self.store, req_ans, self.plan(req_ans), custom_cred, val,
            transport=self.transport(steps=_chunks(text=(f"Rotated {custom_key} ", f"safely [{pid}]."))),
            poll_seconds=0.02)
        self.assertEqual((r_ans.state, r_ans.terminal_reason),
                         ("failed", "validation_failed:secret_like_content"))
        self.assertIsNone(r_ans.answer_json)
        self.assertNotIn(custom_key.encode(), self.db_bytes())


class BoundaryTests(unittest.TestCase):
    def test_chat_route_stays_503_and_main_is_not_wired_to_chat_events(self):
        source = (ROOT / "src" / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
            elif isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
        self.assertFalse([m for m in imported if m.startswith("src.chat")], imported)
        self.assertNotIn("chat.events", source)
        self.assertIn('raise HTTPException(status_code=503, detail="Chat model and adapter are not approved")',
                      source)

    def test_handoffs_are_thin_and_legacy_functions_remain(self):
        for name in ("start_episode_chat_attempt", "stop_episode_chat_attempt",
                     "retry_episode_chat_attempt", "read_episode_conversation"):
            self.assertTrue(callable(getattr(grounded_chat, name)), name)
        self.assertTrue(inspect.iscoroutinefunction(grounded_chat.run_episode_chat_attempt))
        self.assertTrue(inspect.iscoroutinefunction(grounded_chat.call_gemini_llm))
        self.assertTrue(inspect.iscoroutinefunction(grounded_chat.process_grounded_chat))

    def test_handoffs_reach_the_durable_runtime(self):
        with tempfile.TemporaryDirectory(prefix="techpulse-chat-handoff-") as tmp:
            with StateStore.create(Path(tmp) / "retained") as store:
                request = _request()
                started = grounded_chat.start_episode_chat_attempt(store, request)
                self.assertTrue(started.created)
                stopped = grounded_chat.stop_episode_chat_attempt(store, request.attempt_id)
                self.assertEqual(stopped.state, "cancelled")
                view = grounded_chat.read_episode_conversation(store, "ep-200")
                self.assertEqual([a.attempt_id for a in view.open_attempts], [request.attempt_id])
                retry = grounded_chat.retry_episode_chat_attempt(
                    store, request.attempt_id, "req-1:attempt-2", prior_request=request)
                self.assertEqual(retry.request.attempt_number, 2)

    def test_ci_compiles_and_runs_the_tp20_modules(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("src/chat/event_contracts.py src/chat/events.py", ci)
        self.assertIn("python tests/test_chat_events.py", ci)

    def test_contracts_hold_no_secret_or_answer_delta_field(self):
        from dataclasses import fields
        for cls in (ChatAttemptRecord, ChatEventRecord):
            names = [f.name.lower() for f in fields(cls)]
            self.assertFalse([n for n in names if any(
                m in n for m in ("api_key", "secret", "password", "token", "authorization", "delta"))])


if __name__ == "__main__":
    unittest.main(verbosity=2)
