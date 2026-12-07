"""Fixture-only acceptance tests for TP19 / AC-TP19 provider adapters, admission and budget.

Every test uses ``httpx.MockTransport`` and canned SSE bytes. No live network, SDK,
LLM call, environment key read or local model is used; a socket guard fails the
suite if any socket connection or DNS lookup is attempted.
"""

import ast
from dataclasses import asdict, fields, replace
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import grounded_chat
from src.chat import (
    ADAPTER_REVISIONS,
    ChatTurn,
    GroundedChatRequest,
    RetrievedPassage,
    compute_request_digest,
    evaluate_model_admission,
    iter_provider_events,
    plan_provider_call,
    run_provider_call,
    snapshot_chat_settings,
)
from src.chat.provider_contracts import (
    ADMISSION_GATES,
    ERROR_CATEGORIES,
    PROVIDER_EVENT_KINDS,
    PROVIDER_OUTCOMES,
    AdmissionDecision,
    AdmissionEvidence,
    ApprovalEvent,
    GateEvidence,
    ObservedProviderResult,
    ProviderPrice,
    RealArticleEvidence,
)
from src.chat.providers import compute_plan_digest
from src.evidence_contracts import (
    AcquisitionRecipe,
    CompletionCheck,
    CompletionEvidence,
    DateEvidence,
    PublicationProvenance,
    SourceBlock,
    SourceLocator,
    build_source_unit,
)
from src.provider_keys import ResolvedProviderCredential
from src import settings as settings_module
from src.settings import MODEL_BINDINGS, SettingsService

GEMINI_KEY = "AIzaSyTP19FixtureKey0123456789abcdef"
OPENROUTER_KEY = "sk-or-v1-tp19fixturekey0123456789abcdef"
SECRET_FIELD_NAMES = ("api_key", "secret", "password", "authorization", "bearer", "credential_value")
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    "gemini-3.6-flash:streamGenerateContent?alt=sse"
)
OPENROUTER_MODEL = "acme/chat-model-1"
SOURCE_DIR = ROOT / "src"

RUNTIME_BINDINGS = {
    "api_endpoint": "v1beta/models/gemini-3.6-flash",
    "model_version": "3.6-flash-07-2026",
    "price_revision": "price-rev-1",
    "capability_revision": "capability-rev-1",
    "adapter_revision": ADAPTER_REVISIONS["gemini"],
    "budget_revision": "direct-gemini-usd-0.05-20000-2048-one-call",
    "grounding_revision": "grounding-rev-1",
    "citation_revision": "citation-rev-1",
    "pi_revision": "pi-rev-1",
    "real_article_revision": "real-article-rev-1",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_html_unit(article_id, publisher, url, blocks):
    """Build a real, complete, validated SourceUnit (no store, no network)."""
    source_blocks = tuple(
        SourceBlock(bid, kind, text, SourceLocator("html", {"selector": f"p:nth-of-type({i + 1})"}))
        for i, (bid, kind, text, _qualifies) in enumerate(blocks)
    )
    body = "\n".join(b.text for b in source_blocks)
    raw = f"<html><body>{body}</body></html>".encode("utf-8")
    date = DateEvidence("publisher_publication", "known", "2026-10-06", "meta:date", "day", "",
                        publisher, (), "")
    checks = tuple(CompletionCheck(cid, "passed", f"ref:{cid}:ok")
                   for cid in ("identity", "body_boundary", "continuation", "structure"))
    unit = build_source_unit(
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
    return unit, raw, ()


SAVED_UNIT, _RAW, _MEMBERS = _make_html_unit(
    "art-pinedb", "Alder Labs", "https://alder.example.com/pinedb",
    [("b1", "paragraph", "PineDB uses tiered compaction.", None)],
)


def _settings_payload(provider="gemini", model="gemini-3.6-flash", cred_rev="cred-rev-7",
                      price_revision="price-rev-1"):
    return {
        "revision": 3,
        "registry_revision": 2,
        "config": {
            "max_episodes_retained": 14,
            "cron_schedule": "0 7 * * *",
            "timezone_id": "Asia/Singapore",
            "chat_provider": provider,
            "chat_model": model,
        },
        "selected_model_status": "approved",
        "approved_chat_available": True,
        "model_registry": [{
            "provider": provider,
            "model": model,
            "approval_status": "approved",
            "status": "approved",
            "reason": "current_reviewed_evidence",
            "current_bindings": {"price_revision": price_revision},
            "budget": {"max_calls": 1, "max_input_tokens": 20000,
                       "max_output_and_thinking_tokens": 2048, "max_usd": 0.05},
        }],
        "provider_credentials": {
            provider: {"source": "managed", "status": "configured", "credential_revision": cred_rev},
        },
    }


def _passage() -> RetrievedPassage:
    locator = SourceLocator("html", {"selector": "p:nth-of-type(1)"})
    block = SourceBlock("b1", "paragraph", "PineDB uses tiered compaction.", locator)
    caveat = SourceBlock("b2", "qualification", "Benchmark excluded multi-region writes.", locator)
    return RetrievedPassage(
        passage_id="p1", article_id="art-pinedb", version_id="v1", source_kind="html",
        unit_scope="article", publisher="Alder Labs", source_url="https://alder.example.com/pinedb",
        block_id="b1", block_kind="paragraph", text="PineDB uses tiered compaction.",
        source_locator=locator, locator_summary="paragraph 1", score=1.0,
        adjacent_blocks=(), qualifying_blocks=(caveat,), whole_article_caveats=(caveat,),
    )


def _request(provider="gemini", model="gemini-3.6-flash", cred_rev="cred-rev-7",
             price_revision="price-rev-1", est_tokens=500) -> GroundedChatRequest:
    snapshot = snapshot_chat_settings(_settings_payload(provider, model, cred_rev, price_revision))
    req = GroundedChatRequest(
        schema_version=1, request_id="req-1", attempt_id="req-1:attempt-1", attempt_number=1,
        client_idempotency_key="idem-1", episode_id="ep-200",
        question="How does PineDB compact?", resolved_query="How does PineDB compact?",
        completed_history=(ChatTurn("t1", "ep-200", "Earlier?", "Earlier answer.", True),),
        settings_snapshot=snapshot, bound_unit_versions=(("art-pinedb", "v1"),),
        passages=(_passage(),), estimated_input_tokens=est_tokens, max_input_tokens=20000,
        max_output_and_thinking_tokens=2048, max_calls=1, max_usd=0.05, status="ready",
        dispatch_allowed=True, blocking_reason="", preserved_question="How does PineDB compact?",
    )
    return replace(req, request_digest=compute_request_digest(req))


def _credential(provider="gemini", rev="cred-rev-7", source="managed", status="configured",
                available=True, key=GEMINI_KEY) -> ResolvedProviderCredential:
    return ResolvedProviderCredential(
        provider=provider, source=source, status=status, available=available,
        credential_revision=rev, key_version="kv-1", reason=None, api_key=key,
    )


def _price(revision="price-rev-1", in_rate="0.30", out_rate="2.50", verified=True) -> ProviderPrice:
    return ProviderPrice(revision, in_rate, out_rate, verified)


def _sse(*chunks, done=False) -> bytes:
    body = "".join(f"data: {json.dumps(c)}\r\n\r\n" for c in chunks)
    if done:
        body += "data: [DONE]\r\n\r\n"
    return body.encode("utf-8")


def _gemini_chunks(finish="STOP", usage=True, model="gemini-3.6-flash", text=("PineDB compacts [p1]", " in tiers.")):
    chunks = [
        {"candidates": [{"content": {"role": "model", "parts": [
            {"text": "Plan the answer", "thought": True, "thoughtSignature": "SIGNATURE-DROPPED"}]}}],
         "modelVersion": model},
        {"candidates": [{"content": {"role": "model", "parts": [{"text": text[0]}]}}], "modelVersion": model},
    ]
    last = {"candidates": [{"content": {"role": "model", "parts": [{"text": text[1]}]}}], "modelVersion": model}
    if finish:
        last["candidates"][0]["finishReason"] = finish
    if usage:
        last["usageMetadata"] = {"promptTokenCount": 1200, "candidatesTokenCount": 40,
                                 "thoughtsTokenCount": 60, "totalTokenCount": 1300}
    chunks.append(last)
    return chunks


def _openrouter_chunks(finish="stop", usage=True, model=OPENROUTER_MODEL):
    chunks = [
        {"id": "g1", "model": model, "choices": [{"delta": {"reasoning": "Plan"}}]},
        {"id": "g1", "model": model, "choices": [{"delta": {"content": "PineDB compacts [p1]"}}]},
        {"id": "g1", "model": model, "choices": [{"delta": {"content": " in tiers."}}]},
    ]
    if finish:
        chunks.append({"id": "g1", "model": model, "choices": [{"delta": {}, "finish_reason": finish}]})
    if usage:
        chunks.append({"id": "g1", "model": model, "choices": [],
                       "usage": {"prompt_tokens": 1200, "completion_tokens": 100,
                                 "completion_tokens_details": {"reasoning_tokens": 60}}})
    return chunks


class _BrokenStream(httpx.AsyncByteStream):
    def __init__(self, first: bytes):
        self.first = first

    async def __aiter__(self):
        yield self.first
        raise httpx.ReadError("stream broke")


def _gate(name: str) -> GateEvidence:
    return GateEvidence("PASS", _sha(name), f"tp44:{name}:2026-12-07")


def _real_article(**overrides) -> RealArticleEvidence:
    base = dict(
        evidence_kind="real_saved_complete_article", article_id=SAVED_UNIT.article_id,
        version_id=SAVED_UNIT.version_id, source_kind=SAVED_UNIT.source_kind,
        unit_scope=SAVED_UNIT.unit_scope, content_sha256=SAVED_UNIT.normalized_sha256,
        coverage_manifest_sha256=SAVED_UNIT.completion.represented_body_sha256,
        complete_body=True, verdict="PASS",
        artifact_sha256=_sha("real-article"), reference="tp44:real-article:2026-12-07",
    )
    base.update(overrides)
    return RealArticleEvidence(**base)


def _admit(evidence, bindings, **kwargs):
    """Admission with the real saved SourceUnit bound unless a test overrides it."""
    kwargs.setdefault("saved_unit", SAVED_UNIT)
    return evaluate_model_admission(evidence, bindings, **kwargs)


def _evidence(provider="gemini", model="gemini-3.6-flash", bindings=None, **overrides) -> AdmissionEvidence:
    bindings = dict(RUNTIME_BINDINGS if bindings is None else bindings)
    base = dict(
        provider=provider, model=model, model_version=bindings["model_version"],
        api_endpoint=bindings["api_endpoint"], approval_ref=f"tp44-approval-{provider}",
        approval_event=ApprovalEvent("TP44", "PASS", 3, f"tp44-approval-{provider}", _sha("report")),
        reviewed_settings_revision=3, reviewed_bindings=bindings, real_article=_real_article(),
        price=_gate("price"), capability=_gate("capability"), adapter=_gate("adapter"),
        budget=_gate("budget"), grounding=_gate("grounding"), citation=_gate("citation"),
        pi=_gate("pi"), insufficiency=_gate("insufficiency"),
        evaluation_reference="tp44:evaluation:2026-12-07",
    )
    base.update(overrides)
    return AdmissionEvidence(**base)


def _openrouter_bindings():
    bindings = dict(RUNTIME_BINDINGS)
    bindings.update(api_endpoint="api/v1/chat/completions", model_version="chat-model-1-2026-12",
                    adapter_revision=ADAPTER_REVISIONS["openrouter"],
                    budget_revision="openrouter-usd-0.05-20000-2048-one-call")
    return bindings


def _approved_openrouter_decision() -> AdmissionDecision:
    bindings = _openrouter_bindings()
    return _admit(
        _evidence("openrouter", OPENROUTER_MODEL, bindings), bindings)


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo"):
            guard = patch(target, side_effect=AssertionError(f"Unexpected network access: {target}"))
            guard.start()
            self.addCleanup(guard.stop)
        for target in (
            "src.grounded_chat.call_gemini_llm",
            "urllib.request.urlopen",
        ):
            guard = patch(target, side_effect=AssertionError(f"Unexpected external call: {target}"))
            guard.start()
            self.addCleanup(guard.stop)
        self.requests: list[httpx.Request] = []
        self.log_lines: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: self.log_lines.append(record.getMessage())
        logging.getLogger("techpulse").addHandler(handler)
        self.addCleanup(logging.getLogger("techpulse").removeHandler, handler)

    def transport(self, status=200, content=b"", stream=None, exc=None):
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if exc is not None:
                raise exc("fixture transport failure", request=request)
            headers = {"content-type": "text/event-stream"}
            if stream is not None:
                return httpx.Response(status, headers=headers, stream=stream)
            return httpx.Response(status, headers=headers, content=content)
        return httpx.MockTransport(handler)

    def gemini_plan(self, **kwargs):
        plan = plan_provider_call(_request(), _credential(), _price(), **kwargs)
        self.assertTrue(plan.allowed, plan.refusal_reason)
        return plan

    def openrouter_plan(self):
        plan = plan_provider_call(
            _request("openrouter", OPENROUTER_MODEL), _credential("openrouter", key=OPENROUTER_KEY),
            _price(), admission=_approved_openrouter_decision())
        self.assertTrue(plan.allowed, plan.refusal_reason)
        return plan

    async def run_gemini(self, content, status=200, **kwargs):
        return await run_provider_call(
            self.gemini_plan(), _credential(), transport=self.transport(status, content), **kwargs)

    def assert_no_secret(self, *objects):
        blob = "\n".join([repr(o) for o in objects] + [json.dumps(o, default=str) for o in objects]
                         + self.log_lines)
        for key in (GEMINI_KEY, OPENROUTER_KEY):
            self.assertNotIn(key, blob)


class TestGeminiAdapter(_Base):
    async def test_normal_path_request_shape_and_observed_result(self):
        events = []
        result = await self.run_gemini(_sse(*_gemini_chunks()), on_event=events.append)
        self.assertEqual(result.outcome, "complete")
        self.assertEqual(result.provider, "gemini")
        self.assertEqual(result.actual_model, "gemini-3.6-flash")
        self.assertEqual(result.finish_reason, "STOP")
        self.assertEqual((result.usage.input_tokens, result.usage.output_tokens, result.usage.thinking_tokens),
                         (1200, 100, 60))
        self.assertEqual(result.actual_cost_usd, "0.00061")
        self.assertFalse(result.cap_breached)
        self.assertFalse(result.validated)
        self.assertEqual(result.answer_draft, "PineDB compacts [p1] in tiers.")
        self.assertEqual(result.thought_summary, "Plan the answer")
        self.assertEqual(result.http_calls, 1)
        self.assertEqual(result.adapter_revision, ADAPTER_REVISIONS["gemini"])
        self.assertEqual(result.credential_revision, "cred-rev-7")
        self.assertEqual(result.price_revision, "price-rev-1")

        kinds = [e.kind for e in events]
        self.assertEqual(kinds, ["thought_summary", "answer_delta", "answer_delta", "usage", "finish"])
        self.assertTrue(set(kinds) <= PROVIDER_EVENT_KINDS)
        self.assertEqual([e.sequence for e in events], [1, 2, 3, 4, 5])
        for event in events:
            if event.kind == "thought_summary":
                self.assertEqual(event.text, "Plan the answer")
            if event.kind == "answer_delta":
                self.assertNotIn("Plan the answer", event.text)
        self.assertTrue(result.outcome in PROVIDER_OUTCOMES)

        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(str(request.url), GEMINI_URL)
        self.assertEqual(request.headers["x-goog-api-key"], GEMINI_KEY)
        self.assertNotIn(GEMINI_KEY, str(request.url))
        self.assertNotIn("key=", str(request.url))
        body = json.loads(request.content)
        self.assertNotIn("tools", body)
        self.assertNotIn("toolConfig", body)
        self.assertNotIn("google_search", json.dumps(body).lower())
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 2048)
        self.assertTrue(body["generationConfig"]["thinkingConfig"]["includeThoughts"])
        self.assertIn("evidence_passages", body["contents"][0]["parts"][0]["text"])
        self.assertNotIn("SIGNATURE-DROPPED", json.dumps(asdict(result)))
        self.assertNotIn(GEMINI_KEY, json.dumps(body))
        self.assert_no_secret(result, events, self.gemini_plan())

    async def test_unvalidated_draft_and_abnormal_finishes_never_complete(self):
        cases = [
            ("MAX_TOKENS", "output_cap_reached", "budget"),
            ("SAFETY", "abnormal_finish", "provider"),
            ("RECITATION", "abnormal_finish", "provider"),
            ("OTHER", "abnormal_finish", "provider"),
        ]
        for finish, outcome, category in cases:
            with self.subTest(finish=finish):
                result = await self.run_gemini(_sse(*_gemini_chunks(finish=finish)))
                self.assertEqual(result.outcome, outcome)
                self.assertEqual(result.error_category, category)
                self.assertEqual(result.answer_draft, "")
                self.assertEqual(result.finish_reason, finish)
        with self.subTest(case="no_finish"):
            result = await self.run_gemini(_sse(*_gemini_chunks(finish=None)))
            self.assertEqual(result.outcome, "incomplete_stream")
            self.assertEqual(result.answer_draft, "")
        with self.subTest(case="no_usage"):
            result = await self.run_gemini(_sse(*_gemini_chunks(usage=False)))
            self.assertEqual(result.outcome, "incomplete_stream")
        with self.subTest(case="empty_answer"):
            result = await self.run_gemini(_sse(*_gemini_chunks(text=("", ""))))
            self.assertEqual(result.outcome, "incomplete_stream")
        with self.subTest(case="prompt_blocked"):
            blocked = {"promptFeedback": {"blockReason": "SAFETY"}}
            result = await self.run_gemini(_sse(blocked))
            self.assertEqual(result.outcome, "abnormal_finish")

    async def test_cap_breach_and_model_mismatch_are_flagged_not_complete(self):
        for label, usage in (
            ("input", {"promptTokenCount": 20001, "candidatesTokenCount": 10, "thoughtsTokenCount": 0}),
            ("output", {"promptTokenCount": 100, "candidatesTokenCount": 2000, "thoughtsTokenCount": 49}),
        ):
            with self.subTest(label=label):
                chunks = _gemini_chunks()
                chunks[-1]["usageMetadata"] = usage
                result = await self.run_gemini(_sse(*chunks))
                self.assertEqual(result.outcome, "cap_breached")
                self.assertTrue(result.cap_breached)
                self.assertEqual(result.answer_draft, "")
        result = await self.run_gemini(_sse(*_gemini_chunks(model="gemini-9-other")))
        self.assertEqual(result.outcome, "model_mismatch")
        self.assertEqual(result.actual_model, "gemini-9-other")

    async def test_model_identity_is_exact_or_revision_suffix_only(self):
        for reported in ("gemini-3.6-flash", "gemini-3.6-flash-001", "gemini-3.6-flash-20261201",
                         "gemini-3.6-flash@latest"):
            with self.subTest(reported=reported):
                result = await self.run_gemini(_sse(*_gemini_chunks(model=reported)))
                self.assertEqual(result.outcome, "complete")
                self.assertEqual(result.actual_model, reported)
        for reported in ("gemini-3.6-flash-lite", "gemini-3.6-flash-10", "gemini-3.6-flash-preview",
                         "gemini-3.6-flashy", "gemini-3.6-flash-0011", "models/gemini-3.6-flash"):
            with self.subTest(reported=reported):
                result = await self.run_gemini(_sse(*_gemini_chunks(model=reported)))
                self.assertEqual(result.outcome, "model_mismatch")
                self.assertEqual(result.actual_model, reported)
                self.assertEqual(result.answer_draft, "")
        absent = await self.run_gemini(_sse(*_gemini_chunks(model=None)))
        self.assertEqual(absent.outcome, "incomplete_stream")
        self.assertEqual(absent.actual_model, "")
        self.assertEqual(absent.answer_draft, "")

    async def test_deeply_nested_sse_json_is_a_protocol_failure_not_an_exception(self):
        nested = b"data: " + b"[" * 200_000 + b"]" * 200_000 + b"\r\n\r\n"
        events = []
        result = await self.run_gemini(nested, on_event=events.append)
        self.assertEqual((result.outcome, result.error_category), ("protocol_failure", "protocol"))
        self.assertEqual([e.kind for e in events], ["error"])
        plan = self.openrouter_plan()
        result = await run_provider_call(
            plan, _credential("openrouter", key=OPENROUTER_KEY), transport=self.transport(content=nested))
        self.assertEqual(result.outcome, "protocol_failure")

    async def test_dispatch_rechecks_caps_and_worst_case_even_with_a_recomputed_digest(self):
        plan = self.gemini_plan()

        def forged(**changes):
            item = replace(plan, **changes)
            return replace(item, plan_digest=compute_plan_digest(item))

        for label, item in (
            ("max_usd", forged(max_usd=5.0)),
            ("max_input", forged(max_input_tokens=200000)),
            ("max_output", forged(max_output_and_thinking_tokens=65536)),
            ("max_calls", forged(max_calls=3)),
            ("input_tokens", forged(input_tokens=20001)),
            ("input_tokens_type", forged(input_tokens="10")),
            ("worst_case", forged(worst_case_usd="0.000001")),
            ("worst_case_garbage", forged(worst_case_usd="abc")),
            ("price_rate", forged(output_usd_per_million_tokens="0.01")),
            ("price_invalid", forged(input_usd_per_million_tokens="nan")),
            ("over_cap_price", forged(output_usd_per_million_tokens="30", worst_case_usd="0.0614")),
            ("adapter", forged(adapter_revision="adapter-forged")),
        ):
            with self.subTest(label=label):
                result = await run_provider_call(item, _credential(), transport=self.transport())
                self.assertEqual((result.outcome, result.http_calls), ("preflight_refused", 0))
        self.assertEqual(self.requests, [])
        ok = await run_provider_call(
            plan, _credential(), transport=self.transport(content=_sse(*_gemini_chunks())))
        self.assertEqual(ok.outcome, "complete")

    async def test_http_status_mapping_is_sanitized(self):
        for status, outcome, category in (
            (401, "auth_failure", "auth"), (403, "auth_failure", "auth"),
            (429, "quota_failure", "quota"), (500, "provider_failure", "provider"),
            (503, "provider_failure", "provider"), (400, "provider_failure", "provider"),
        ):
            with self.subTest(status=status):
                body = f'{{"error": "bad key {GEMINI_KEY} sent"}}'.encode()
                events = []
                result = await self.run_gemini(body, status=status, on_event=events.append)
                self.assertEqual((result.outcome, result.error_category), (outcome, category))
                self.assertEqual([e.kind for e in events], ["error"])
                self.assertEqual(events[0].error_category, category)
                self.assertTrue(category in ERROR_CATEGORIES)
                self.assert_no_secret(result, events)
                self.assertEqual(result.answer_draft, "")
        self.assertEqual(len(self.requests), 6)

    async def test_stream_errors_timeout_transport_and_midstream_error(self):
        plan = self.gemini_plan()
        timeout = await run_provider_call(plan, _credential(), transport=self.transport(exc=httpx.ReadTimeout))
        self.assertEqual((timeout.outcome, timeout.error_category), ("timeout", "timeout"))
        connect = await run_provider_call(plan, _credential(), transport=self.transport(exc=httpx.ConnectError))
        self.assertEqual((connect.outcome, connect.error_category), ("transport_failure", "transport"))
        broken = await run_provider_call(
            plan, _credential(),
            transport=self.transport(stream=_BrokenStream(_sse(*_gemini_chunks()[:2]))))
        self.assertEqual(broken.outcome, "transport_failure")
        self.assertEqual(broken.answer_draft, "")
        malformed = await run_provider_call(
            plan, _credential(), transport=self.transport(content=b"data: {not json\r\n\r\n"))
        self.assertEqual((malformed.outcome, malformed.error_category), ("protocol_failure", "protocol"))
        non_object = await run_provider_call(plan, _credential(), transport=self.transport(content=b"data: [1]\r\n\r\n"))
        self.assertEqual(non_object.outcome, "protocol_failure")
        quota = await run_provider_call(
            plan, _credential(),
            transport=self.transport(content=_sse(_gemini_chunks()[0], {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})))
        self.assertEqual((quota.outcome, quota.error_category), ("quota_failure", "quota"))
        oversize = await run_provider_call(
            plan, _credential(),
            transport=self.transport(content=_sse({"candidates": [{"content": {"parts": [{"text": "x" * 250_000}]}}]})))
        self.assertEqual(oversize.outcome, "protocol_failure")
        self.assertEqual(len(self.requests), 7)
        for result in (timeout, connect, broken, malformed, quota):
            self.assertEqual(result.http_calls, 1)

    async def test_user_cancel_stops_the_stream_without_a_complete_answer(self):
        import asyncio
        cancel = asyncio.Event()
        seen = []

        def on_event(event):
            seen.append(event.kind)
            if event.kind == "answer_delta":
                cancel.set()

        result = await self.run_gemini(_sse(*_gemini_chunks()), on_event=on_event, cancel_event=cancel)
        self.assertEqual(result.outcome, "cancelled")
        self.assertEqual(result.answer_draft, "")
        self.assertEqual(seen.count("answer_delta"), 1)
        pre = asyncio.Event()
        pre.set()
        before = len(self.requests)
        result = await self.run_gemini(_sse(*_gemini_chunks()), cancel_event=pre)
        self.assertEqual(result.outcome, "cancelled")
        self.assertEqual(result.http_calls, 0)
        self.assertEqual(len(self.requests), before)

    async def test_no_provider_fallback_and_exactly_one_http_call(self):
        result = await self.run_gemini(b"{}", status=500)
        self.assertEqual(result.outcome, "provider_failure")
        self.assertEqual(len(self.requests), 1)
        hosts = {r.url.host for r in self.requests}
        self.assertEqual(hosts, {"generativelanguage.googleapis.com"})
        self.assertNotIn("openrouter", " ".join(str(r.url) for r in self.requests))
        self.assertEqual(self.requests[0].url.path.count("gemini-3.6-flash"), 1)

    async def test_iter_provider_events_yields_same_normalized_events(self):
        plan = self.gemini_plan()
        events = [e async for e in iter_provider_events(
            plan, _credential(), transport=self.transport(content=_sse(*_gemini_chunks())))]
        self.assertEqual([e.kind for e in events][-2:], ["usage", "finish"])
        self.assertEqual(events[-1].finish_reason, "STOP")
        self.assertEqual(events[-2].usage.output_tokens, 100)

    async def test_invalid_timeouts_and_event_callback_errors(self):
        plan = self.gemini_plan()
        for bad in (0, -1, float("nan"), "5"):
            with self.subTest(timeout=bad):
                with self.assertRaises(ValueError):
                    await run_provider_call(plan, _credential(), timeout_seconds=bad,
                                            transport=self.transport(content=b""))
        self.assertEqual(self.requests, [])

        async def async_cb(event):
            self.async_seen = getattr(self, "async_seen", 0) + 1

        await run_provider_call(plan, _credential(), on_event=async_cb,
                                transport=self.transport(content=_sse(*_gemini_chunks())))
        self.assertEqual(self.async_seen, 5)


class TestOpenRouterAdapter(_Base):
    async def test_openrouter_path_is_fixed_model_no_fallback_no_tools(self):
        plan = self.openrouter_plan()
        content = b": OPENROUTER PROCESSING\r\n\r\n" + _sse(*_openrouter_chunks(), done=True)
        events = []
        result = await run_provider_call(
            plan, _credential("openrouter", key=OPENROUTER_KEY),
            transport=self.transport(content=content), on_event=events.append)
        self.assertEqual(result.outcome, "complete")
        self.assertEqual(result.provider, "openrouter")
        self.assertEqual(result.actual_model, OPENROUTER_MODEL)
        self.assertEqual(result.finish_reason, "stop")
        self.assertEqual((result.usage.input_tokens, result.usage.output_tokens, result.usage.thinking_tokens),
                         (1200, 100, 60))
        self.assertEqual(result.actual_cost_usd, "0.00061")
        self.assertEqual(result.answer_draft, "PineDB compacts [p1] in tiers.")
        self.assertEqual(result.thought_summary, "Plan")
        self.assertEqual(result.adapter_revision, ADAPTER_REVISIONS["openrouter"])
        request = self.requests[0]
        self.assertEqual(str(request.url), "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(request.headers["authorization"], f"Bearer {OPENROUTER_KEY}")
        body = json.loads(request.content)
        self.assertEqual(body["model"], OPENROUTER_MODEL)
        self.assertTrue(body["stream"])
        self.assertEqual(body["max_tokens"], 2048)
        self.assertEqual(body["provider"], {"allow_fallbacks": False})
        for forbidden in ("models", "preset", "tools", "tool_choice", "plugins", "route"):
            self.assertNotIn(forbidden, body)
        self.assertFalse(body["model"].endswith(":online"))
        self.assertNotIn(OPENROUTER_KEY, json.dumps(body))
        self.assert_no_secret(result, events, plan)

    async def test_openrouter_model_identity_is_exact_or_revision_suffix_only(self):
        plan = self.openrouter_plan()
        cred = _credential("openrouter", key=OPENROUTER_KEY)
        for reported, outcome in (
            (OPENROUTER_MODEL, "complete"),
            (f"{OPENROUTER_MODEL}-20261201", "complete"),
            ("acme/chat-model-10", "model_mismatch"),
            (f"{OPENROUTER_MODEL}-lite", "model_mismatch"),
            (None, "incomplete_stream"),
        ):
            with self.subTest(reported=reported):
                result = await run_provider_call(plan, cred, transport=self.transport(
                    content=_sse(*_openrouter_chunks(model=reported), done=True)))
                self.assertEqual(result.outcome, outcome)
                if outcome != "complete":
                    self.assertEqual(result.answer_draft, "")

    async def test_openrouter_failure_modes_and_model_mismatch(self):
        plan = self.openrouter_plan()
        cred = _credential("openrouter", key=OPENROUTER_KEY)
        length = await run_provider_call(
            plan, cred, transport=self.transport(content=_sse(*_openrouter_chunks(finish="length"), done=True)))
        self.assertEqual(length.outcome, "output_cap_reached")
        error_finish = await run_provider_call(
            plan, cred, transport=self.transport(content=_sse(*_openrouter_chunks(finish="error"), done=True)))
        self.assertEqual(error_finish.outcome, "abnormal_finish")
        mismatch = await run_provider_call(
            plan, cred, transport=self.transport(
                content=_sse(*_openrouter_chunks(model="other/model-9"), done=True)))
        self.assertEqual(mismatch.outcome, "model_mismatch")
        mid_error = await run_provider_call(
            plan, cred, transport=self.transport(content=_sse(
                _openrouter_chunks()[0], {"error": {"code": 401, "message": "bad"}}, done=True)))
        self.assertEqual(mid_error.outcome, "auth_failure")
        credits = await run_provider_call(plan, cred, transport=self.transport(status=402, content=b"{}"))
        self.assertEqual((credits.outcome, credits.error_category), ("quota_failure", "quota"))
        no_usage = await run_provider_call(
            plan, cred, transport=self.transport(content=_sse(*_openrouter_chunks(usage=False), done=True)))
        self.assertEqual(no_usage.outcome, "incomplete_stream")

    async def test_openrouter_is_never_used_when_gemini_fails(self):
        result = await self.run_gemini(b"{}", status=429)
        self.assertEqual(result.outcome, "quota_failure")
        self.assertEqual({r.url.host for r in self.requests}, {"generativelanguage.googleapis.com"})

    async def test_openrouter_unselectable_without_its_own_admission(self):
        request = _request("openrouter", OPENROUTER_MODEL)
        credential = _credential("openrouter", key=OPENROUTER_KEY)
        none = plan_provider_call(request, credential, _price())
        self.assertFalse(none.allowed)
        self.assertEqual((none.refusal_category, none.refusal_reason), ("admission", "model_admission_not_approved"))
        gemini_decision = _admit(_evidence(), RUNTIME_BINDINGS)
        self.assertTrue(gemini_decision.approved)
        wrong = plan_provider_call(request, credential, _price(), admission=gemini_decision)
        self.assertFalse(wrong.allowed)
        stale_bindings = dict(_openrouter_bindings(), price_revision="price-rev-2")
        stale = _admit(_evidence("openrouter", OPENROUTER_MODEL, _openrouter_bindings()), stale_bindings)
        self.assertEqual(stale.status, "stale")
        self.assertFalse(plan_provider_call(request, credential, _price(), admission=stale).allowed)
        for bad_model in ("openrouter/auto", f"{OPENROUTER_MODEL}:online", "a/b,c/d", "no-slash"):
            with self.subTest(model=bad_model):
                req = _request("openrouter", bad_model)
                plan = plan_provider_call(req, credential, _price(), admission=_approved_openrouter_decision())
                self.assertFalse(plan.allowed)
        self.assertEqual(self.requests, [])


class TestPreflight(_Base):
    async def test_oversize_input_refused_before_any_http(self):
        for label, kwargs, request in (
            ("counter", dict(token_counter=lambda text: 20001), _request()),
            ("request_estimate", {}, _request(est_tokens=20001)),
        ):
            with self.subTest(label=label):
                plan = plan_provider_call(request, _credential(), _price(), **kwargs)
                self.assertFalse(plan.allowed)
                self.assertEqual(plan.refusal_category, "budget")
                self.assertEqual(plan.refusal_reason, "input_tokens_exceed_20000_cap")
                result = await run_provider_call(plan, _credential(), transport=self.transport())
                self.assertEqual(result.outcome, "preflight_refused")
                self.assertEqual(result.http_calls, 0)
        at_cap = plan_provider_call(_request(), _credential(), _price(), token_counter=lambda text: 20000)
        self.assertTrue(at_cap.allowed)
        for bad in (lambda t: "x", lambda t: -1, lambda t: True, lambda t: 1 / 0, "nope"):
            with self.subTest(counter=bad):
                self.assertFalse(plan_provider_call(_request(), _credential(), _price(), token_counter=bad).allowed)
        self.assertEqual(self.requests, [])

    async def test_price_missing_unverified_changed_invalid_or_over_budget(self):
        cases = {
            "price_missing": None,
            "price_unverified": _price(verified=False),
            "price_revision_changed": _price(revision="price-rev-2"),
            "price_invalid": _price(in_rate="nan"),
        }
        for reason, price in cases.items():
            with self.subTest(reason=reason):
                plan = plan_provider_call(_request(), _credential(), price)
                self.assertEqual((plan.allowed, plan.refusal_category, plan.refusal_reason),
                                 (False, "price", reason))
        for bad in ("-1", "0", "inf", "abc", "", True, None):
            with self.subTest(rate=bad):
                plan = plan_provider_call(_request(), _credential(), _price(out_rate=bad))
                self.assertEqual((plan.allowed, plan.refusal_category), (False, "price"))
        over = plan_provider_call(_request(), _credential(), _price(out_rate="30"))
        self.assertEqual((over.allowed, over.refusal_category, over.refusal_reason),
                         (False, "budget", "worst_case_cost_exceeds_cap"))
        near = plan_provider_call(_request(), _credential(), _price(out_rate="24"))
        self.assertTrue(near.allowed)
        changed_snapshot = plan_provider_call(_request(price_revision=None), _credential(), _price())
        self.assertEqual(changed_snapshot.refusal_category, "admission")
        self.assertEqual(self.requests, [])

    async def test_credential_revision_and_state_are_frozen_at_request_start(self):
        request = _request()
        for label, credential, reason in (
            ("changed_revision", _credential(rev="cred-rev-8"), "credential_revision_changed"),
            ("disabled", _credential(source="disabled", status="disabled", available=False, key=None),
             "credential_unavailable:disabled:disabled"),
            ("unreadable", _credential(source="unreadable", status="unreadable", available=False, key=None),
             "credential_unavailable:unreadable:unreadable"),
            ("removed", _credential(source="unconfigured", status="missing", available=False, key=None),
             "credential_unavailable:unconfigured:missing"),
            ("source_changed", _credential(source="environment", status="present_unverified"),
             "credential_source_changed"),
            ("other_provider", _credential(provider="openrouter", key=OPENROUTER_KEY), "credential_provider_mismatch"),
            ("missing", None, "credential_missing"),
            ("blank_key", _credential(key="  "), "credential_key_missing"),
        ):
            with self.subTest(label=label):
                with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaSyEnvFallbackShouldNeverBeUsed12345"}):
                    plan = plan_provider_call(request, credential, _price())
                self.assertEqual((plan.allowed, plan.refusal_category, plan.refusal_reason),
                                 (False, "credential", reason))
        self.assertEqual(self.requests, [])

    async def test_key_replaced_between_snapshot_and_dispatch_blocks_the_call(self):
        plan = self.gemini_plan()
        replaced = _credential(rev="cred-rev-8", key="AIzaSyReplacementKey0123456789abcdef")
        result = await run_provider_call(plan, replaced, transport=self.transport())
        self.assertEqual((result.outcome, result.error_category, result.http_calls),
                         ("preflight_refused", "credential", 0))
        for bad in (None, _credential(available=False), _credential(provider="openrouter")):
            with self.subTest(credential=bad):
                refused = await run_provider_call(plan, bad, transport=self.transport())
                self.assertEqual(refused.outcome, "preflight_refused")
        self.assertEqual(self.requests, [])
        self.assert_no_secret(result)

    async def test_tampered_or_refused_plans_never_dispatch(self):
        plan = self.gemini_plan()
        tampered = (
            replace(plan, user_prompt="injected"),
            replace(plan, endpoint="https://evil.example.com/v1"),
            replace(plan, max_calls=2),
            replace(plan, model="gemini-2.5-flash"),
            replace(plan, allowed=False),
        )
        for item in tampered:
            with self.subTest(plan=item.model + item.endpoint[:12]):
                result = await run_provider_call(item, _credential(), transport=self.transport())
                self.assertEqual((result.outcome, result.http_calls), ("preflight_refused", 0))
        result = await run_provider_call("not-a-plan", _credential(), transport=self.transport())
        self.assertEqual(result.outcome, "preflight_refused")
        self.assertEqual(self.requests, [])

    async def test_request_gate_failures_refuse_before_any_call(self):
        base = _request()
        stale = replace(base, question="Changed after digest")
        self.assertEqual(plan_provider_call(stale, _credential(), _price()).refusal_reason, "request_digest_mismatch")
        blocked = replace(base, status="dispatch_blocked", dispatch_allowed=False, blocking_reason="x")
        blocked = replace(blocked, request_digest=compute_request_digest(blocked))
        self.assertEqual(plan_provider_call(blocked, _credential(), _price()).refusal_category, "request")
        for label, change in (
            ("calls", dict(max_calls=2)), ("input", dict(max_input_tokens=30000)),
            ("output", dict(max_output_and_thinking_tokens=4096)), ("usd", dict(max_usd=0.5)),
        ):
            with self.subTest(label=label):
                req = replace(base, **change)
                req = replace(req, request_digest=compute_request_digest(req))
                plan = plan_provider_call(req, _credential(), _price())
                self.assertEqual((plan.allowed, plan.refusal_category), (False, "budget"))
        unapproved = _request(model="gemini-2.5-flash")
        self.assertFalse(plan_provider_call(unapproved, _credential(), _price()).allowed)
        self.assertEqual(plan_provider_call("nope", _credential(), _price()).refusal_reason, "missing_request")
        disabled = snapshot_chat_settings(_settings_payload(), credential_override={
            "source": "disabled", "status": "disabled", "credential_revision": "cred-d"})
        req = replace(base, settings_snapshot=disabled)
        req = replace(req, request_digest=compute_request_digest(req))
        self.assertFalse(plan_provider_call(req, _credential(), _price()).allowed)

    async def test_plan_is_secret_free_and_binds_revisions_and_budget(self):
        plan = self.gemini_plan()
        self.assertEqual((plan.provider, plan.model, plan.endpoint), ("gemini", "gemini-3.6-flash", GEMINI_URL))
        self.assertEqual((plan.max_calls, plan.max_input_tokens, plan.max_output_and_thinking_tokens, plan.max_usd),
                         (1, 20000, 2048, 0.05))
        self.assertEqual((plan.adapter_revision, plan.price_revision, plan.credential_revision),
                         (ADAPTER_REVISIONS["gemini"], "price-rev-1", "cred-rev-7"))
        self.assertEqual(plan.request_digest, _request().request_digest)
        self.assertGreater(plan.input_tokens, 0)
        self.assertEqual(Decimal(plan.worst_case_usd),
                         (Decimal(plan.input_tokens) * Decimal("0.30") + Decimal(2048) * Decimal("2.50")) / 1000000)
        self.assertNotIn(GEMINI_KEY, json.dumps(asdict(plan)))
        self.assertIn("untrusted data", plan.system_prompt)
        user = json.loads(plan.user_prompt)
        self.assertEqual(user["evidence_passages"][0]["passage_id"], "p1")
        self.assertEqual(user["prior_turns_context_only"][0]["question"], "Earlier?")
        for contract in (type(plan), ObservedProviderResult, AdmissionEvidence, AdmissionDecision):
            for field in fields(contract):
                for marker in SECRET_FIELD_NAMES:
                    self.assertNotIn(marker, field.name)
        self.assertEqual(self.requests, [])


class TestAdmission(unittest.TestCase):
    def test_complete_current_evidence_admits_with_record_model_approval_compatible_review(self):
        decision = _admit(_evidence(), RUNTIME_BINDINGS)
        self.assertTrue(decision.approved, decision.reasons)
        self.assertEqual(decision.status, "approved")
        self.assertEqual(decision.reasons, ())
        self.assertEqual(set(decision.reusable_gates), set(ADMISSION_GATES))
        self.assertEqual(decision.stale_gates, ())
        review = decision.review
        with tempfile.TemporaryDirectory(prefix="techpulse-tp19-") as tmp:
            service = SettingsService(Path(tmp))
            service.save(
                {"max_episodes_retained": 14, "cron_schedule": "0 7 * * *",
                 "timezone_id": "Asia/Singapore", "chat_provider": "gemini",
                 "chat_model": "gemini-3.6-flash"},
                expected_revision=0, initialization="fresh")
            current = service.read()["revision"]
            review = dict(review, reviewed_settings_revision=current,
                          approval_event=dict(review["approval_event"], reviewed_settings_revision=current))
            with patch.object(settings_module, "CURRENT_MODEL_BINDINGS", dict(RUNTIME_BINDINGS)):
                committed = service.record_model_approval(review, expected_revision=current)
            self.assertIsNotNone(committed)

    def test_admission_never_writes_settings_or_enables_anything(self):
        before = dict(settings_module.CURRENT_MODEL_BINDINGS)
        _admit(_evidence(), RUNTIME_BINDINGS)
        self.assertEqual(settings_module.CURRENT_MODEL_BINDINGS, before)
        self.assertTrue(all(v is None for k, v in before.items() if k.endswith("_revision") and k != "budget_revision"))

    def test_runtime_bindings_that_are_none_keep_the_pair_disabled(self):
        decision = _admit(_evidence(), dict(settings_module.CURRENT_MODEL_BINDINGS))
        self.assertEqual(decision.status, "rejected")
        self.assertIsNone(decision.review)
        self.assertIn("runtime_binding_unset:price_revision", decision.reasons)
        self.assertEqual(_admit(_evidence(), None).status, "rejected")
        self.assertEqual(_admit(_evidence(), {"price_revision": "x"}).status, "rejected")
        self.assertEqual(_admit(None, RUNTIME_BINDINGS).status, "rejected")
        self.assertEqual(set(RUNTIME_BINDINGS), set(MODEL_BINDINGS))

    def test_synthetic_probe_fixture_and_partial_evidence_is_rejected(self):
        def rejected(evidence, expected, **kwargs):
            decision = _admit(evidence, RUNTIME_BINDINGS, **kwargs)
            self.assertEqual(decision.status, "rejected")
            self.assertIsNone(decision.review)
            self.assertIn(expected, decision.reasons)
            return decision

        rejected(_evidence(real_article=None, evaluation_reference="F05 Gemini Model Validation 2026-10-21"),
                 "synthetic_only_evidence_rejected")
        rejected(_evidence(real_article=_real_article(reference="F05 Gemini Model Validation 2026-10-21")),
                 "synthetic_only_evidence_rejected")
        rejected(_evidence(real_article=_real_article(evidence_kind="synthetic_fixture")),
                 "real_article_evidence_not_real_saved_complete_article")
        rejected(_evidence(real_article=_real_article(evidence_kind="provider_probe")),
                 "real_article_evidence_not_real_saved_complete_article")
        rejected(_evidence(real_article=_real_article(artifact_sha256="")), "real_article_artifact_sha256_invalid")
        rejected(_evidence(real_article=_real_article(content_sha256="ABC")), "real_article_content_sha256_invalid")
        rejected(_evidence(real_article=_real_article(coverage_manifest_sha256=None)),
                 "real_article_coverage_manifest_sha256_invalid")
        rejected(_evidence(real_article=_real_article(complete_body=False)), "real_article_partial_body")
        rejected(_evidence(real_article=_real_article(verdict="FAIL")), "real_article_verdict_not_pass")
        rejected(_evidence(real_article=_real_article(article_id="")), "real_article_article_id_missing")
        rejected(_evidence(real_article=None), "real_article_evidence_missing")
        unit = SAVED_UNIT
        self.assertTrue(_admit(_evidence(), RUNTIME_BINDINGS, saved_unit=unit).approved)
        rejected(_evidence(), "real_article_saved_unit_missing", saved_unit=None)
        rejected(_evidence(), "real_article_saved_unit_invalid", saved_unit=SimpleNamespace())
        rejected(_evidence(), "real_article_saved_unit_invalid", saved_unit="not-a-unit")
        # A structurally altered unit no longer rebuilds to its admitted digests.
        rejected(_evidence(), "real_article_saved_unit_invalid",
                 saved_unit=replace(unit, normalized_sha256=_sha("other")))
        other_unit, _, _ = _make_html_unit(
            "art-other", "Beta Compute", "https://beta.example.com/kv",
            [("b1", "paragraph", "A different complete article body.", None)])
        rejected(_evidence(), "real_article_saved_unit_mismatch", saved_unit=other_unit)
        rejected(_evidence(real_article=_real_article(content_sha256=_sha("claimed-other-content"))),
                 "real_article_saved_unit_mismatch")
        rejected(_evidence(real_article=_real_article(coverage_manifest_sha256=_sha("claimed-other-coverage"))),
                 "real_article_coverage_manifest_mismatch")
        incomplete = replace(unit, completion=replace(unit.completion, confirmed_complete=False))
        rejected(_evidence(), "real_article_saved_unit_invalid", saved_unit=incomplete)

    def test_hyphenated_underscored_and_unscoped_references_cannot_bypass_the_synthetic_deny(self):
        variants = (
            "F05_Gemini_Model_Validation_2026-10-21",
            "F05-Gemini-Validation-2026-10-21",
            "f05.gemini.model.validation",
            "tp44:F05-Gemini-Validation-2026-10-21",
            "tp44:synthetic-run",
            "tp44:Fixture_Article",
            "tp44:provider-probe-1",
        )
        for ref in variants:
            with self.subTest(ref=ref):
                for evidence in (
                    _evidence(real_article=_real_article(reference=ref)),
                    _evidence(evaluation_reference=ref),
                    _evidence(price=GateEvidence("PASS", _sha("price"), ref)),
                    _evidence(pi=GateEvidence("PASS", _sha("pi"), ref)),
                    _evidence(approval_ref=ref, approval_event=ApprovalEvent("TP44", "PASS", 3, ref, _sha("r"))),
                ):
                    decision = _admit(evidence, RUNTIME_BINDINGS)
                    self.assertEqual(decision.status, "rejected")
                    self.assertIsNone(decision.review)
        for ref in ("vendor:validation-report-1", "tp44:", "report-2026-12-07"):
            with self.subTest(unscoped=ref):
                decision = _admit(_evidence(real_article=_real_article(reference=ref)), RUNTIME_BINDINGS)
                self.assertEqual(decision.status, "rejected")
                gate = _admit(_evidence(citation=GateEvidence("PASS", _sha("citation"), ref)), RUNTIME_BINDINGS)
                self.assertEqual(gate.status, "rejected")
                self.assertIn("gate_missing_or_not_pass:citation", gate.reasons)

    def test_each_missing_or_failed_gate_keeps_the_pair_disabled(self):
        for gate in ADMISSION_GATES:
            if gate == "real_article":
                continue
            for label, value in (
                ("missing", None),
                ("fail", GateEvidence("FAIL", _sha(gate), f"tp44:{gate}")),
                ("no_digest", GateEvidence("PASS", "", f"tp44:{gate}")),
                ("synthetic_ref", GateEvidence("PASS", _sha(gate), "synthetic fixture run")),
            ):
                with self.subTest(gate=gate, label=label):
                    decision = _admit(_evidence(**{gate: value}), RUNTIME_BINDINGS)
                    self.assertEqual(decision.status, "rejected")
                    self.assertIsNone(decision.review)
                    self.assertIn(f"gate_missing_or_not_pass:{gate}", decision.reasons)

    def test_approval_and_model_identity_are_required(self):
        for label, change in (
            ("no_event", dict(approval_event=None)),
            ("no_ref", dict(approval_ref="")),
            ("wrong_stage", dict(approval_event=ApprovalEvent("TP19", "PASS", 3, "tp44-approval-gemini", _sha("r")))),
            ("wrong_revision", dict(approval_event=ApprovalEvent("TP44", "PASS", 4, "tp44-approval-gemini", _sha("r")))),
            ("ref_mismatch", dict(approval_event=ApprovalEvent("TP44", "PASS", 3, "other", _sha("r")))),
            ("bad_report", dict(approval_event=ApprovalEvent("TP44", "PASS", 3, "tp44-approval-gemini", "x"))),
            ("model", dict(model="gemini-2.5-flash")),
            ("provider", dict(provider="other")),
            ("endpoint", dict(api_endpoint="v1beta/models/other")),
        ):
            with self.subTest(label=label):
                decision = _admit(_evidence(**change), RUNTIME_BINDINGS)
                self.assertEqual(decision.status, "rejected")
                self.assertIsNone(decision.review)

    def test_adapter_revision_must_be_the_current_adapter_for_the_provider(self):
        old = dict(RUNTIME_BINDINGS, adapter_revision="adapter-legacy")
        decision = _admit(_evidence(bindings=old), old)
        self.assertEqual(decision.status, "rejected")
        self.assertIn("adapter_revision_not_current", decision.reasons)
        # Gemini evidence and bindings never admit OpenRouter.
        crossed = _admit(_evidence("openrouter", OPENROUTER_MODEL), RUNTIME_BINDINGS)
        self.assertEqual(crossed.status, "rejected")
        self.assertIn("adapter_revision_not_current", crossed.reasons)

    def test_binding_change_stales_only_the_affected_gates(self):
        cases = {
            "price_revision": {"price"},
            "capability_revision": {"capability"},
            "model_version": {"capability"},
            "api_endpoint": {"capability"},
            "budget_revision": {"budget"},
            "grounding_revision": {"grounding", "insufficiency"},
            "citation_revision": {"citation"},
            "pi_revision": {"pi"},
            "real_article_revision": {"real_article"},
        }
        for binding, stale in cases.items():
            with self.subTest(binding=binding):
                runtime = dict(RUNTIME_BINDINGS, **{binding: f"{RUNTIME_BINDINGS[binding]}-next"})
                decision = _admit(_evidence(), runtime)
                self.assertEqual(decision.status, "stale")
                self.assertIsNone(decision.review)
                self.assertEqual(set(decision.stale_gates), stale)
                self.assertEqual(set(decision.reusable_gates), set(ADMISSION_GATES) - stale)

    def test_openrouter_needs_its_own_approval_and_bindings(self):
        bindings = _openrouter_bindings()
        approved = _admit(_evidence("openrouter", OPENROUTER_MODEL, bindings), bindings)
        self.assertTrue(approved.approved, approved.reasons)
        self.assertEqual((approved.provider, approved.model), ("openrouter", OPENROUTER_MODEL))
        self.assertEqual(approved.review["approval_ref"], "tp44-approval-openrouter")
        for bad in ("openrouter/auto", f"{OPENROUTER_MODEL}:online", "bad", "a/b,c/d"):
            with self.subTest(model=bad):
                decision = _admit(_evidence("openrouter", bad, bindings), bindings)
                self.assertEqual(decision.status, "rejected")
        # A Gemini binding change does not stale independently bound OpenRouter evidence.
        gemini_runtime = dict(RUNTIME_BINDINGS, price_revision="price-rev-9")
        self.assertEqual(_admit(_evidence(), gemini_runtime).status, "stale")
        self.assertTrue(_admit(_evidence("openrouter", OPENROUTER_MODEL, bindings), bindings).approved)


class TestBoundaries(unittest.TestCase):
    def test_new_modules_use_no_sdk_cascade_or_legacy_path(self):
        banned_roots = {"google", "openai", "anthropic", "openrouter", "requests", "aiohttp", "urllib3"}
        for name in ("provider_contracts.py", "providers.py", "admission.py"):
            tree = ast.parse((SOURCE_DIR / "chat" / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                modules = []
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                for module in modules:
                    self.assertNotIn(module.split(".")[0], banned_roots, f"{name}: {module}")
                    self.assertNotIn("grounded_chat", module, name)
                    self.assertNotIn("main", module.split("."), name)
            text = (SOURCE_DIR / "chat" / name).read_text(encoding="utf-8")
            self.assertNotIn("os.environ", text)
            self.assertNotIn("getenv", text)
            self.assertNotIn("call_gemini_llm", text)
            self.assertNotIn("google_search", text)

    def test_main_does_not_reach_the_new_adapters_and_chat_route_stays_503(self):
        source = (SOURCE_DIR / "main.py").read_text(encoding="utf-8")
        for needle in ("src.chat", "provider_contracts", "chat.providers", "admit_chat_model",
                       "plan_chat_provider_call", "stream_chat_provider_response"):
            self.assertNotIn(needle, source)
        tree = ast.parse(source)
        route = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "chat_endpoint")
        body = ast.get_source_segment(source, route)
        self.assertIn("status_code=503", body)
        self.assertNotIn("process_grounded_chat", body)

    def test_legacy_behaviors_and_wiring_are_intact(self):
        self.assertTrue(callable(grounded_chat.call_gemini_llm))
        self.assertTrue(callable(grounded_chat.process_grounded_chat))
        self.assertTrue(callable(grounded_chat.dynamic_rag_synthesize))
        for name in ("admit_chat_model", "plan_chat_provider_call", "stream_chat_provider_response"):
            self.assertTrue(callable(getattr(grounded_chat, name)))
        decision = grounded_chat.admit_chat_model(_evidence(), RUNTIME_BINDINGS, saved_unit=SAVED_UNIT)
        self.assertTrue(decision.approved)
        self.assertEqual(
            grounded_chat.admit_chat_model(_evidence(), RUNTIME_BINDINGS).reasons,
            ("real_article_saved_unit_missing",))
        plan = grounded_chat.plan_chat_provider_call(_request(), _credential(), _price())
        self.assertTrue(plan.allowed)
        profiles = json.loads((SOURCE_DIR / "acquisition" / "profiles.json").read_text(encoding="utf-8"))
        self.assertEqual(profiles, {"schema_version": 1, "profiles": []})

    def test_registry_and_settings_remain_disabled_without_runtime_evidence(self):
        entry = settings_module.MODEL_REGISTRY[0]
        self.assertEqual(entry["approval_status"], "pending")
        self.assertEqual(len(settings_module.MODEL_REGISTRY), 1)
        self.assertEqual(entry["provider"], "gemini")

    def test_outcome_and_category_vocabularies_are_closed(self):
        self.assertIn("preflight_refused", PROVIDER_OUTCOMES)
        self.assertEqual(len(PROVIDER_EVENT_KINDS), 5)
        for category in ("auth", "quota", "transport", "timeout", "price", "budget"):
            self.assertIn(category, ERROR_CATEGORIES)


class TestGroundedChatHandoff(_Base):
    async def test_stream_handoff_returns_observed_result(self):
        plan = grounded_chat.plan_chat_provider_call(_request(), _credential(), _price())
        result = await grounded_chat.stream_chat_provider_response(
            plan, _credential(), transport=self.transport(content=_sse(*_gemini_chunks())))
        self.assertEqual(result.outcome, "complete")
        self.assertEqual(len(self.requests), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
