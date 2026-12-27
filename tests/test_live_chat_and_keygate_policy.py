"""Tests for public-only llm-keygate policy and hardened POST /api/chat runtime wiring."""

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for _entry in (str(ROOT), str(TESTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

_IMPORT_STORAGE = tempfile.TemporaryDirectory(prefix="techpulse-live-chat-import-")
os.environ["STORAGE_DIR"] = _IMPORT_STORAGE.name
os.environ["GEMINI_API_KEY"] = ""
os.environ["API_SECRET_KEY"] = ""
with patch("dotenv.load_dotenv"):
    from src import main as app_main

from src.chat import runtime as chat_runtime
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
from src.evidence_store import EvidenceStore
from src.generation import (
    T57_CATEGORIES,
    AtomicVerificationContext,
    CitationRef,
    ClaimUnit,
    T57Case,
    evaluate_t57_cases,
)
from src.settings import (
    DeploymentConfigError,
    SettingsService,
    parse_deployment_profile,
    render_compose_model,
    validate_deployment_config,
)
from src.state_store import StateStore


SYNTH_GEMINI_KEY = "AIzaSyLiveChatRuntimeTestKey0123456789"
SYNTH_API_SECRET = "live-chat-api-secret-test-key"
SYNTH_CALLER_TOKEN = "k" * 48


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_unit(article_id: str, publisher: str, url: str, blocks):
    source_blocks = tuple(
        SourceBlock(
            bid,
            kind,
            text,
            SourceLocator("html", {"selector": f"p:nth-of-type({i + 1})"}),
            relations=(BlockRelation("qualifies", qualifies),) if qualifies else (),
        )
        for i, (bid, kind, text, qualifies) in enumerate(blocks)
    )
    body = "\n".join(b.text for b in source_blocks)
    raw = f"<html><body>{body}</body></html>".encode("utf-8")
    date = DateEvidence(
        "publisher_publication", "known", "2026-10-06", "meta:date", "day", "", publisher, (), ""
    )
    checks = tuple(
        CompletionCheck(cid, "passed", f"ref:{cid}:ok")
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    unit = build_source_unit(
        article_id=article_id,
        source_kind="publisher_article",
        unit_scope="single_html_article",
        publication=PublicationProvenance(publisher, url, (date,)),
        acquisition=AcquisitionRecipe(
            mode="controlled_http",
            client="controlled-http-fixture",
            configuration_revision="cfg-v1",
            raw_representation_sha256=hashlib.sha256(raw).hexdigest(),
            decoding="utf-8",
            safe_header_evidence="content-type=text/html",
            extraction_policy_revision="extract-v1",
            members=(),
        ),
        completion=CompletionEvidence(
            decision_id=f"dec-{article_id}",
            profile_revision="profile-v1",
            confirmed_complete=True,
            represented_body_sha256=_sha(body),
            declared_scope="single_html_article",
            required_member_ids=(),
            observed_member_ids=(),
            checks=checks,
        ),
        blocks=source_blocks,
    )
    return unit, raw


def _cite_full(unit, index: int) -> CitationRef:
    p = unit.passages[index]
    return CitationRef(unit.article_id, unit.version_id, p.passage_id, 0, len(p.text), p.text)


def _build_fixture_t57(unit_a, unit_b):
    """Evaluate T57 cases directly against the production runtime verifier."""
    cite_a, cite_b = _cite_full(unit_a, 0), _cite_full(unit_b, 0)
    cases = []
    for idx, cat in enumerate(sorted(T57_CATEGORIES)):
        cid = f"t57-{idx}"
        if cat == "supported":
            c = ClaimUnit(cid, unit_a.passages[0].text, "fact", (cite_a,), (), unit_a.publication.publisher)
            unc = ClaimUnit(
                f"{cid}-u",
                "Caveat: " + unit_a.passages[1].text,
                "interpretation",
                (_cite_full(unit_a, 1),),
                (unit_a.blocks[1].block_id,),
                unit_a.publication.publisher,
            )
            cases.append(
                T57Case(cid, cat, True, "supported", (unit_a,), (c,), (unit_a.passages[0].text,), uncertainty_claims=(unc,))
            )
        elif cat == "unsupported":
            c = ClaimUnit(cid, "PineDB launches rockets to Mars daily", "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), ("PineDB launches rockets to Mars daily",)))
        elif cat == "wrongly_attributed":
            c = ClaimUnit(cid, unit_a.passages[0].text, "fact", (cite_a,), (), "Wrong Publisher")
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_a,), (c,), (unit_a.passages[0].text,)))
        elif cat == "qualification_losing":
            c = ClaimUnit(cid, unit_a.passages[0].text, "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), (unit_a.passages[0].text,)))
        elif cat == "conflicting":
            c = ClaimUnit(cid, "OakStore never batches writes into segments", "fact", (cite_b,), (), unit_b.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_b,), (c,), ("OakStore never batches writes into segments",)))
        elif cat == "irrelevant_citation":
            bad = CitationRef(unit_a.article_id, unit_a.version_id, "missing:passage", 0, 4, "none")
            c = ClaimUnit(cid, unit_a.passages[0].text, "fact", (bad,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), (unit_a.passages[0].text,)))
        elif cat == "unstated_assumption":
            c = ClaimUnit(cid, "PineDB achieves 99ms latency universally", "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_a,), (c,), ("PineDB achieves 99ms latency universally",)))
    return evaluate_t57_cases(
        "t57-test-fixture",
        tuple(cases),
        chat_runtime.default_quote_claim_verifier,
        is_human_frozen_gold=True,
    )


def _receipt_to_json(receipt, *, verifier_id=None, verifier_sha256=None) -> str:
    return json.dumps({
        "schema_version": receipt.schema_version,
        "evaluation_id": receipt.evaluation_id,
        "is_human_frozen_gold": receipt.is_human_frozen_gold,
        "total_cases": receipt.total_cases,
        "matched_cases": receipt.matched_cases,
        "false_accepts": receipt.false_accepts,
        "false_rejections": receipt.false_rejections,
        "abstentions": receipt.abstentions,
        "verdict_mismatches": receipt.verdict_mismatches,
        "all_required_categories_covered": receipt.all_required_categories_covered,
        "all_cases_matched": receipt.all_cases_matched,
        "adoption_eligible": receipt.adoption_eligible,
        "blocking_reasons": list(receipt.blocking_reasons),
        "receipt_digest": receipt.receipt_digest,
        "verifier_id": chat_runtime.VERIFIER_ID if verifier_id is None else verifier_id,
        "verifier_sha256": chat_runtime.VERIFIER_CODE_SHA256 if verifier_sha256 is None else verifier_sha256,
        "outcomes": [
            {
                "case_id": o.case_id,
                "category": o.category,
                "expected_valid": o.expected_valid,
                "actual_valid": o.actual_valid,
                "expected_verdict": o.expected_verdict,
                "actual_verdict": o.actual_verdict,
                "matched": o.matched,
                "disposition_kind": o.disposition_kind,
            }
            for o in receipt.outcomes
        ],
    })


def _gemini_sse_bytes(text: str, model: str = "gemini-3.6-flash", finish: str = "STOP") -> bytes:
    chunk = {
        "modelVersion": model,
        "candidates": [
            {
                "finishReason": finish,
                "content": {"parts": [{"text": text}]},
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 120,
            "candidatesTokenCount": 35,
            "thoughtsTokenCount": 0,
        },
    }
    return f"data: {json.dumps(chunk)}\n\n".encode("utf-8")


def _approved_settings_payload() -> dict:
    return {
        "revision": 2,
        "registry_revision": 1,
        "config": {
            "max_episodes_retained": 14,
            "cron_schedule": "0 6 * * *",
            "timezone_id": "Asia/Singapore",
            "chat_provider": "gemini",
            "chat_model": "gemini-3.6-flash",
        },
        "selected_model_status": "approved",
        "approved_chat_available": True,
        "model_registry": [
            {
                "provider": "gemini",
                "model": "gemini-3.6-flash",
                "approval_status": "approved",
                "status": "approved",
                "reason": "current_reviewed_evidence",
                "current_bindings": {"price_revision": "price-rev-1"},
                "budget": {
                    "max_calls": 1,
                    "max_input_tokens": 20000,
                    "max_output_and_thinking_tokens": 2048,
                    "max_usd": 0.05,
                },
            }
        ],
    }


class DeploymentProfileKeygateTests(unittest.TestCase):
    def test_homelab_default_allows_direct_gemini_key_without_keygate(self):
        env = {
            "HOST_URL": "https://homelab.example.com",
            "STORAGE_DIR": "/app/data",
            "GEMINI_API_KEY": SYNTH_GEMINI_KEY,
            "API_SECRET_KEY": SYNTH_API_SECRET,
        }
        self.assertEqual(parse_deployment_profile(env), "homelab")
        cfg = validate_deployment_config(env)
        self.assertIn("GEMINI_API_KEY", cfg.configured_secret_names)
        rendered = render_compose_model(cfg)
        self.assertIn("TECHPULSE_DEPLOYMENT_PROFILE=homelab", rendered)

    def test_public_profile_requires_keygate_and_emits_compose_policy(self):
        base = {
            "HOST_URL": "https://techpulse.example.com",
            "STORAGE_DIR": "/app/data",
            "TECHPULSE_DEPLOYMENT_PROFILE": "public",
            "API_SECRET_KEY": SYNTH_API_SECRET,
        }
        with self.assertRaises(DeploymentConfigError) as ctx:
            validate_deployment_config({**base, "GEMINI_API_KEY": SYNTH_GEMINI_KEY})
        self.assertEqual(ctx.exception.reason, "keygate_required_for_public_deployment")

        with tempfile.TemporaryDirectory(prefix="tp-kg-tok-") as folder:
            tok = Path(folder) / "caller.token"
            tok.write_text(SYNTH_CALLER_TOKEN, encoding="utf-8")
            os.chmod(tok, 0o600)
            kg_url = "http://127.0.0.1:4195/v1/techpulse/gemini-stream?alt=sse"
            valid_public = {
                **base,
                "TECHPULSE_LLM_KEYGATE_ENABLED": "1",
                "TECHPULSE_LLM_KEYGATE_GEMINI_URL": kg_url,
                "TECHPULSE_LLM_KEYGATE_CALLER_TOKEN_FILE": str(tok),
                "GEMINI_API_KEY": "",
            }
            cfg = validate_deployment_config(valid_public)
            rendered = render_compose_model(cfg)
            self.assertIn("TECHPULSE_DEPLOYMENT_PROFILE=public", rendered)
            self.assertIn("TECHPULSE_LLM_KEYGATE_ENABLED=1", rendered)
            self.assertIn(f"TECHPULSE_LLM_KEYGATE_GEMINI_URL={kg_url}", rendered)
            self.assertIn(f"TECHPULSE_LLM_KEYGATE_CALLER_TOKEN_FILE={tok}", rendered)
            self.assertNotIn(SYNTH_CALLER_TOKEN, rendered)

            with self.assertRaises(DeploymentConfigError) as raw_ctx:
                validate_deployment_config({**valid_public, "GEMINI_API_KEY": SYNTH_GEMINI_KEY})
            self.assertEqual(raw_ctx.exception.reason, "raw_key_forbidden_in_keygate_mode")

            with self.assertRaises(DeploymentConfigError) as secret_ctx:
                validate_deployment_config({**valid_public, "API_SECRET_KEY": ""})
            self.assertEqual(secret_ctx.exception.reason, "api_secret_required_for_public_deployment")

    def test_invalid_deployment_profile_fails_closed(self):
        with self.assertRaises(ValueError):
            parse_deployment_profile({"TECHPULSE_DEPLOYMENT_PROFILE": "staging"})
        with self.assertRaises(DeploymentConfigError) as ctx:
            validate_deployment_config({
                "HOST_URL": "https://techpulse.example.com",
                "STORAGE_DIR": "/app/data",
                "TECHPULSE_DEPLOYMENT_PROFILE": "staging",
            })
        self.assertEqual(ctx.exception.reason, "invalid_deployment_profile")


class LiveChatRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tp-live-chat-")
        # Resolve macOS /var -> /private/var symlink for strict parent-symlink checks.
        self.root = Path(self.tmp.name).resolve()
        (self.root / "episodes").mkdir()
        (self.root / "audio").mkdir()
        (self.root / "episodes" / "ep-142.json").write_text(
            json.dumps({"id": "ep-142", "title": "Seed 142", "chapters": []}), encoding="utf-8"
        )
        self.state_root = self.root / "state"
        self.unit_a, self.raw_a = _make_unit(
            "art-pinedb",
            "Alder Labs",
            "https://alder.example.com/pinedb",
            [
                ("b1", "paragraph", "PineDB uses tiered compaction for fast writes.", None),
                ("b2", "qualification", "Benchmark excluded multi-region writes.", "b1"),
            ],
        )
        self.unit_b, _ = _make_unit(
            "art-other",
            "Birch Press",
            "https://birch.example.com/other",
            [("b1", "paragraph", "OakStore batches writes into segments.", None)],
        )
        self.t57 = _build_fixture_t57(self.unit_a, self.unit_b)
        self.t57_file = self.root / "t57_receipt.json"
        self.t57_file.write_text(_receipt_to_json(self.t57), encoding="utf-8")
        os.chmod(self.t57_file, 0o600)

        with StateStore.create(self.state_root) as store:
            with patch("src.evidence_store.admit_source_unit") as mock_admit:
                from src.acquisition.readiness import AdmissionDecision
                mock_admit.return_value = AdmissionDecision(True, "admitted_synthetic_fixture", self.unit_a.version_id)
                EvidenceStore(store).save(self.unit_a, self.raw_a, ())
            store.publish_episode(
                "ep-143",
                [f"source-unit:{self.unit_a.version_id}", f"source-raw:{self.unit_a.version_id}"],
                [f"cov:{self.unit_a.article_id}:{self.unit_a.version_id}"],
                {
                    "id": "ep-143",
                    "schema": "techpulse-managed-episode-v1",
                    "title": "Managed Episode 143",
                    "article_version_ids": [[self.unit_a.article_id, self.unit_a.version_id]],
                    "window": {"local_date": "2026-12-22"},
                },
            )

        self.price_rev = "price-rev-1"
        self.env = {
            "GEMINI_API_KEY": SYNTH_GEMINI_KEY,
            "API_SECRET_KEY": SYNTH_API_SECRET,
            "TECHPULSE_CHAT_PRICE_REVISION": self.price_rev,
            "TECHPULSE_CHAT_INPUT_USD_PER_M": "0.10",
            "TECHPULSE_CHAT_OUTPUT_USD_PER_M": "0.40",
            "TECHPULSE_CHAT_T57_RECEIPT_FILE": str(self.t57_file),
            "TECHPULSE_DEPLOYMENT_PROFILE": "homelab",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_load_t57_receipt_file_rejects_symlink_writable_bad_verifier_and_dup_keys(self):
        self.assertIsNone(chat_runtime.load_t57_receipt_file("relative/t57.json"))
        link = self.root / "t57_link.json"
        link.symlink_to(self.t57_file)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(link)))

        writable = self.root / "t57_writable.json"
        writable.write_text(_receipt_to_json(self.t57), encoding="utf-8")
        os.chmod(writable, 0o666)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(writable)))

        wrong_ver = self.root / "t57_wrong_ver.json"
        wrong_ver.write_text(_receipt_to_json(self.t57, verifier_id="other-verifier"), encoding="utf-8")
        os.chmod(wrong_ver, 0o600)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(wrong_ver)))

        dup = self.root / "t57_dup.json"
        dup.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
        os.chmod(dup, 0o600)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(dup)))

        # PI-PR3A-15 negative cases: .. traversal, parent symlink, NaN, deep nesting, sha mismatch, bad blocking_reasons.
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(self.root / "sub" / ".." / "t57_receipt.json")))
        real_dir = self.root / "real_dir"
        real_dir.mkdir()
        inner = real_dir / "t57.json"
        inner.write_text(_receipt_to_json(self.t57), encoding="utf-8")
        os.chmod(inner, 0o600)
        sym_dir = self.root / "sym_dir"
        sym_dir.symlink_to(real_dir)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(sym_dir / "t57.json")))

        nan_file = self.root / "t57_nan.json"
        nan_file.write_text('{"schema_version": NaN}', encoding="utf-8")
        os.chmod(nan_file, 0o600)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(nan_file)))

        deep_file = self.root / "t57_deep.json"
        deep_file.write_text("[" * 1200 + "]" * 1200, encoding="utf-8")
        os.chmod(deep_file, 0o600)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(deep_file)))

        wrong_sha = self.root / "t57_wrong_sha.json"
        wrong_sha.write_text(_receipt_to_json(self.t57, verifier_sha256="0" * 64), encoding="utf-8")
        os.chmod(wrong_sha, 0o600)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(wrong_sha)))

        bad_reasons_obj = json.loads(_receipt_to_json(self.t57))
        bad_reasons_obj["blocking_reasons"] = [123]
        bad_reasons = self.root / "t57_bad_reasons.json"
        bad_reasons.write_text(json.dumps(bad_reasons_obj), encoding="utf-8")
        os.chmod(bad_reasons, 0o600)
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(bad_reasons)))

        loaded = chat_runtime.load_t57_receipt_file(str(self.t57_file))
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.receipt_digest, self.t57.receipt_digest)

    def test_verifier_catches_negation_apostrophe_expanded_negator_and_cross_article_pub(self):
        cite_a = _cite_full(self.unit_a, 0)
        block_a = self.unit_a.blocks[0]
        cite_b = _cite_full(self.unit_b, 0)
        block_b = self.unit_b.blocks[0]
        attrs_ab = (
            (self.unit_a.article_id, self.unit_a.publication.publisher),
            (self.unit_b.article_id, self.unit_b.publication.publisher),
        )

        # U+2019 apostrophe negation flip
        neg_apos = ClaimUnit(
            "n1", "PineDB doesn\u2019t use tiered compaction for fast writes.", "fact", (cite_a,), (), self.unit_a.publication.publisher
        )
        res_apos = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(neg_apos, (block_a,), (), (), attrs_ab)
        )
        self.assertEqual(res_apos.verdict, "contradicted")

        # Expanded negator ("lacks" / "fails")
        neg_lacks = ClaimUnit(
            "n2", "PineDB lacks tiered compaction for fast writes.", "fact", (cite_a,), (), self.unit_a.publication.publisher
        )
        res_lacks = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(neg_lacks, (block_a,), (), (), attrs_ab)
        )
        self.assertEqual(res_lacks.verdict, "contradicted")

        # Cross-article publisher spoofing (claiming unit_b's publisher for a unit_a citation)
        spoof_pub = ClaimUnit(
            "n3", block_a.text, "fact", (cite_a,), (), self.unit_b.publication.publisher
        )
        res_spoof = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(spoof_pub, (block_a,), (), (), attrs_ab)
        )
        self.assertEqual(res_spoof.verdict, "contradicted")
        self.assertTrue(res_spoof.attribution_conflict)

        # Missing publisher attribution map fails closed
        res_missing = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n4", block_b.text, "fact", (cite_b,), (), self.unit_b.publication.publisher),
                (block_b,), (), (), (),
            )
        )
        self.assertEqual(res_missing.verdict, "insufficient")

        # D2-PI-01: past-tense negator ("excluded"), multi-clause negation flip, and entity/role swap.
        unit_mc, _ = _make_unit(
            "art-mc",
            "Cedar Labs",
            "https://cedar.example.com/mc",
            [("b1", "paragraph", "Alice paid Bob for compute. It never drops checkpoints.", None)],
        )
        cite_mc = _cite_full(unit_mc, 0)
        block_mc = unit_mc.blocks[0]
        attrs_mc = ((unit_mc.article_id, unit_mc.publication.publisher),)

        res_excluded = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n5", "PineDB excluded tiered compaction for fast writes.", "fact", (cite_a,), (), self.unit_a.publication.publisher),
                (block_a,), (), (), attrs_ab,
            )
        )
        self.assertEqual(res_excluded.verdict, "contradicted")

        res_mc_neg = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n6", "Alice never paid Bob for compute.", "fact", (cite_mc,), (), unit_mc.publication.publisher),
                (block_mc,), (), (), attrs_mc,
            )
        )
        self.assertEqual(res_mc_neg.verdict, "contradicted")

        res_swap = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n7", "Bob paid Alice for compute.", "fact", (cite_mc,), (), unit_mc.publication.publisher),
                (block_mc,), (), (), attrs_mc,
            )
        )
        self.assertEqual(res_swap.verdict, "insufficient")
        self.assertEqual(res_swap.reason, "token_order_mismatch")

        # D2-PI-R5-01: cross-sentence entity/negation splicing must fail closed.
        res_splice = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n8", "Alice never drops checkpoints.", "fact", (cite_mc,), (), unit_mc.publication.publisher),
                (block_mc,), (), (), attrs_mc,
            )
        )
        self.assertEqual(res_splice.verdict, "insufficient")
        self.assertEqual(res_splice.reason, "claim_terms_not_in_cited_source")

        # D2-PI-R5-02: comma/contrast conjunction clause splitting and "no" retention.
        unit_comma, _ = _make_unit(
            "art-comma",
            "Delta Labs",
            "https://delta.example.com/c",
            [("b1", "paragraph", "PineDB caches reads, but OakStore has no cache.", None)],
        )
        cite_comma = _cite_full(unit_comma, 0)
        block_comma = unit_comma.blocks[0]
        attrs_comma = ((unit_comma.article_id, unit_comma.publication.publisher),)
        res_comma_neg = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n9", "PineDB has no cache.", "fact", (cite_comma,), (), unit_comma.publication.publisher),
                (block_comma,), (), (), attrs_comma,
            )
        )
        self.assertEqual(res_comma_neg.verdict, "contradicted")

        # D2-PI-R6-01: en-dash (U+2013) contrast separator must split clauses too.
        unit_endash, _ = _make_unit(
            "art-endash",
            "Delta Labs",
            "https://delta.example.com/ed",
            [("b1", "paragraph", "PineDB caches reads \u2013 OakStore has no cache.", None)],
        )
        cite_endash = _cite_full(unit_endash, 0)
        block_endash = unit_endash.blocks[0]
        attrs_endash = ((unit_endash.article_id, unit_endash.publication.publisher),)
        res_endash_neg = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n10", "PineDB has no cache.", "fact", (cite_endash,), (), unit_endash.publication.publisher),
                (block_endash,), (), (), attrs_endash,
            )
        )
        self.assertEqual(res_endash_neg.verdict, "contradicted")

        # D2-PI-04: two unpunctuated citations from separate sentences must not fuse into one clause.
        span_1_start = block_mc.text.index("Alice paid Bob")
        span_1 = CitationRef(unit_mc.article_id, unit_mc.version_id, cite_mc.passage_id, span_1_start, span_1_start + len("Alice paid Bob"), "Alice paid Bob")
        span_2_start = block_mc.text.index("never drops checkpoints")
        span_2 = CitationRef(unit_mc.article_id, unit_mc.version_id, cite_mc.passage_id, span_2_start, span_2_start + len("never drops checkpoints"), "never drops checkpoints")
        res_fused = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n11", "Alice never drops checkpoints.", "fact", (span_1, span_2), (), unit_mc.publication.publisher),
                (block_mc,), (), (), attrs_mc,
            )
        )
        self.assertEqual(res_fused.verdict, "insufficient")

        # D2-PI-05: spaced ASCII hyphen and "whereas" must split clauses.
        for cid, sep in (("n12", " - "), ("n13", " whereas ")):
            u_sep, _ = _make_unit(f"art-{cid}", "Delta Labs", f"https://delta.example.com/{cid}", [("b1", "paragraph", f"PineDB caches reads{sep}OakStore has no cache.", None)])
            res_sep = chat_runtime.default_quote_claim_verifier(
                AtomicVerificationContext(
                    ClaimUnit(cid, "PineDB has no cache.", "fact", (_cite_full(u_sep, 0),), (), u_sep.publication.publisher),
                    (u_sep.blocks[0],), (), (), ((u_sep.article_id, u_sep.publication.publisher),),
                )
            )
            self.assertEqual(res_sep.verdict, "contradicted")

        # D2-PI-06: comparators must bind per matched clause, not globally across joined_source.
        u_cmp, _ = _make_unit("art-cmp", "Echo Labs", "https://echo.example.com/cmp", [("b1", "paragraph", "Latency is > 50ms. Throughput is < 100 rps.", None)])
        res_cmp = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n14", "Latency is < 50ms.", "fact", (_cite_full(u_cmp, 0),), (), u_cmp.publication.publisher),
                (u_cmp.blocks[0],), (), (), ((u_cmp.article_id, u_cmp.publication.publisher),),
            )
        )
        self.assertEqual(res_cmp.verdict, "insufficient")
        self.assertEqual(res_cmp.reason, "claim_comparators_not_in_cited_source")

        # D2-PI-R8-01: decimal dots inside numbers must not split clauses.
        u_dec, _ = _make_unit("art-dec", "Fox Labs", "https://fox.example.com/dec", [("b1", "paragraph", "Latency is 1.5s. Error rate is 2.9%.", None)])
        res_dec = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(
                ClaimUnit("n15", "Latency is 1.9%.", "fact", (_cite_full(u_dec, 0),), (), u_dec.publication.publisher),
                (u_dec.blocks[0],), (), (), ((u_dec.article_id, u_dec.publication.publisher),),
            )
        )
        self.assertEqual(res_dec.verdict, "insufficient")

        # D2-PI-02 / D2-PI-R5-03: mutating _APOSTROPHE_TRANS must change the verifier hash input.
        import hashlib, inspect
        base_hash = chat_runtime.VERIFIER_CODE_SHA256
        mutated_tuple = (
            chat_runtime.VERIFIER_ID,
            chat_runtime.MIN_SPAN_LEN,
            chat_runtime._SPACE_RE.pattern,
            chat_runtime._TOKEN_RE.pattern,
            chat_runtime._CLAUSE_SPLIT_RE.pattern,
            chat_runtime._NUMBER_RE.pattern,
            chat_runtime._COMPARATOR_RE.pattern,
            chat_runtime._NEGATION_RE.pattern,
            sorted({**chat_runtime._APOSTROPHE_TRANS, ord("\u0060"): "'"}.items()),
            sorted(chat_runtime._LINE_BREAK_CONTROLS),
            sorted(chat_runtime._STOP_WORDS),
        )
        mutated_hash = hashlib.sha256(
            (
                inspect.getsource(chat_runtime._has_unsafe_unicode)
                + inspect.getsource(chat_runtime._norm_nfkc)
                + inspect.getsource(chat_runtime.default_quote_claim_verifier)
                + repr(mutated_tuple)
            ).encode("utf-8")
        ).hexdigest()
        self.assertNotEqual(base_hash, mutated_hash)
        exact_tuple = (
            chat_runtime.VERIFIER_ID,
            chat_runtime.MIN_SPAN_LEN,
            chat_runtime._SPACE_RE.pattern,
            chat_runtime._TOKEN_RE.pattern,
            chat_runtime._CLAUSE_SPLIT_RE.pattern,
            chat_runtime._NUMBER_RE.pattern,
            chat_runtime._COMPARATOR_RE.pattern,
            chat_runtime._NEGATION_RE.pattern,
            sorted(chat_runtime._APOSTROPHE_TRANS.items()),
            sorted(chat_runtime._LINE_BREAK_CONTROLS),
            sorted(chat_runtime._STOP_WORDS),
        )
        exact_hash = hashlib.sha256(
            (
                inspect.getsource(chat_runtime._has_unsafe_unicode)
                + inspect.getsource(chat_runtime._norm_nfkc)
                + inspect.getsource(chat_runtime.default_quote_claim_verifier)
                + repr(exact_tuple)
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(base_hash, exact_hash)

    def test_runtime_bindings_override_checks_owner_uid(self):
        import stat as _stat
        from src.settings import MODEL_BINDINGS, _load_runtime_bindings_override
        with tempfile.TemporaryDirectory(prefix="tp-bind-uid-") as bdir:
            # Resolve macOS /var -> /private/var symlink for strict O_NOFOLLOW traversal.
            bfile = Path(bdir).resolve() / "bindings.json"
            bfile.write_text(json.dumps({k: "rev-1" for k in MODEL_BINDINGS}), encoding="utf-8")
            os.chmod(bfile, 0o600)
            _, ok_loaded = _load_runtime_bindings_override({"TECHPULSE_RUNTIME_MODEL_BINDINGS_FILE": str(bfile)})
            self.assertTrue(ok_loaded)
            real_lstat = os.lstat(bfile)
            fake_stat = os.stat_result(
                (real_lstat.st_mode, real_lstat.st_ino, real_lstat.st_dev,
                 1, os.geteuid() + 1234, 0, real_lstat.st_size, 0, 0, 0)
            )
            real_stat = os.stat
            leaf_stat_checked = 0

            def _fake_leaf_stat(path, *, dir_fd=None, follow_symlinks=True):
                nonlocal leaf_stat_checked
                if path == bfile.name and dir_fd is not None and follow_symlinks is False:
                    leaf_stat_checked += 1
                    return fake_stat
                return real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

            with patch("src.settings.os.stat", side_effect=_fake_leaf_stat):
                _, rejected = _load_runtime_bindings_override({"TECHPULSE_RUNTIME_MODEL_BINDINGS_FILE": str(bfile)})
            self.assertFalse(rejected)
            self.assertGreaterEqual(leaf_stat_checked, 1)
            real_fstat = os.fstat
            leaf_checked = 0

            def _fake_leaf_fstat(fd):
                nonlocal leaf_checked
                st = real_fstat(fd)
                if _stat.S_ISREG(st.st_mode):
                    leaf_checked += 1
                    return fake_stat
                return st

            with patch("src.settings.os.fstat", side_effect=_fake_leaf_fstat):
                _, rejected_fstat = _load_runtime_bindings_override({"TECHPULSE_RUNTIME_MODEL_BINDINGS_FILE": str(bfile)})
            self.assertFalse(rejected_fstat)
            self.assertGreaterEqual(leaf_checked, 1)

    def test_verifier_rejects_fabricated_claim_wrong_publisher_and_cf_chars(self):
        cite = _cite_full(self.unit_a, 0)
        block = self.unit_a.blocks[0]
        attrs = ((self.unit_a.article_id, self.unit_a.publication.publisher),)

        fabricated = ClaimUnit("c1", "PineDB deletes all user data on restart", "fact", (cite,), (), self.unit_a.publication.publisher)
        res_fab = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(fabricated, (block,), (), (), attrs)
        )
        self.assertEqual(res_fab.verdict, "insufficient")

        wrong_pub = ClaimUnit("c2", block.text, "fact", (cite,), (), "Fake Publisher")
        res_pub = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(wrong_pub, (block,), (), (), attrs)
        )
        self.assertEqual(res_pub.verdict, "contradicted")
        self.assertTrue(res_pub.attribution_conflict)

        bidi = ClaimUnit("c3", "PineDB\u202e uses tiered compaction", "fact", (cite,), (), self.unit_a.publication.publisher)
        res_bidi = chat_runtime.default_quote_claim_verifier(
            AtomicVerificationContext(bidi, (block,), (), (), attrs)
        )
        self.assertEqual(res_bidi.verdict, "insufficient")

    async def test_chat_request_validation_and_cache_headers(self):
        with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.object(
            app_main, "EPISODES_DIR", str(self.root / "episodes")
        ), patch.object(app_main, "process_grounded_chat", new_callable=AsyncMock) as legacy:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_main.app), base_url="http://test"
            ) as client:
                with patch.dict(os.environ, {"API_SECRET_KEY": SYNTH_API_SECRET, "GEMINI_API_KEY": ""}):
                    headers = {"X-API-Key": SYNTH_API_SECRET}
                    self.assertEqual((await client.post("/api/chat", headers=headers, json={"query": "PineDB?"})).status_code, 422)
                    self.assertEqual((await client.post("/api/chat", headers=headers, json={"query": "PineDB?", "episode_id": "bad-id"})).status_code, 422)
                    self.assertEqual((await client.post("/api/chat", headers=headers, json={"query": "PineDB?", "episode_id": "ep-143", "extra": "nope"})).status_code, 422)
                    self.assertEqual((await client.post("/api/chat", headers=headers, json={"query": "x" * 4001, "episode_id": "ep-143"})).status_code, 422)

                    # PI-PR3A-09 & PI-PR3A-15: 422 strips echoed input and sets Cache-Control: no-store.
                    for bad_q in ("PineDB\u202e secret", "PineDB\u2028 secret"):
                        r422 = await client.post("/api/chat", headers=headers, json={"query": bad_q, "episode_id": "ep-143"})
                        self.assertEqual(r422.status_code, 422)
                        self.assertEqual(r422.headers.get("cache-control"), "no-store")
                        self.assertNotIn("input", json.dumps(r422.json()))

                    resp_503 = await client.post("/api/chat", headers=headers, json={"query": "PineDB?", "episode_id": "ep-143"})
                    self.assertEqual(resp_503.status_code, 503)
                    self.assertEqual(resp_503.headers.get("cache-control"), "no-store")

                    hist = await client.get("/api/episodes/ep-142/chat", headers=headers)
                    self.assertEqual(hist.status_code, 200)
                    self.assertEqual(hist.headers.get("cache-control"), "no-store")
                    self.assertEqual(hist.headers.get("x-content-type-options"), "nosniff")

                    hist_404 = await client.get("/api/episodes/ep-99999/chat", headers=headers)
                    self.assertEqual(hist_404.status_code, 404)
                    self.assertEqual(hist_404.headers.get("cache-control"), "no-store")

                    unauth_get = await client.get("/api/episodes/ep-142/chat")
                    self.assertEqual(unauth_get.status_code, 401)
                    self.assertEqual(unauth_get.headers.get("cache-control"), "no-store")

                with patch.dict(os.environ, {"API_SECRET_KEY": "", "TECHPULSE_DEPLOYMENT_PROFILE": "public"}):
                    pub_hist = await client.get("/api/episodes/ep-142/chat")
                    self.assertEqual(pub_hist.status_code, 401)
                    self.assertEqual(pub_hist.headers.get("cache-control"), "no-store")
            legacy.assert_not_awaited()

    def test_settings_approved_chat_checks_selected_provider_only(self):
        with tempfile.TemporaryDirectory(prefix="tp-sel-cred-") as folder, tempfile.TemporaryDirectory(
            prefix="tp-sel-bind-"
        ) as bdir:
            from src.settings import MODEL_BINDINGS
            bindings = {k: "rev-1" for k in MODEL_BINDINGS}
            bfile = Path(bdir).resolve() / "bindings.json"
            bfile.write_text(json.dumps(bindings), encoding="utf-8")
            os.chmod(bfile, 0o600)
            svc = SettingsService(folder)
            svc.save(
                {
                    "max_episodes_retained": 14,
                    "cron_schedule": "0 7 * * *",
                    "timezone_id": "Asia/Singapore",
                    "chat_provider": "gemini",
                    "chat_model": "gemini-3.6-flash",
                },
                expected_revision=0,
                initialization="fresh",
            )
            env_only_other = {
                "GEMINI_API_KEY": "",
                "OPENROUTER_API_KEY": SYNTH_GEMINI_KEY,
                "TECHPULSE_RUNTIME_MODEL_BINDINGS_FILE": str(bfile),
            }
            payload = svc.read(environ=env_only_other)
            self.assertFalse(payload["approved_chat_available"])

    async def test_public_profile_blocks_raw_gemini_key_with_503(self):
        pub_env = {**self.env, "TECHPULSE_DEPLOYMENT_PROFILE": "public"}
        with patch.object(SettingsService, "read", return_value=_approved_settings_payload()):
            status, payload = await chat_runtime.execute_episode_chat(
                self.root,
                episode_id="ep-143",
                query="How does PineDB compact?",
                environ=pub_env,
            )
        self.assertEqual(status, 503)
        self.assertIn("llm-keygate", payload["detail"])

    async def test_seed_episode_without_source_units_returns_grounding_unavailable(self):
        with patch.object(SettingsService, "read", return_value=_approved_settings_payload()):
            status, payload = await chat_runtime.execute_episode_chat(
                self.root,
                episode_id="ep-142",
                query="Explain PineDB",
                environ=self.env,
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "grounding_unavailable")
        self.assertEqual(payload["episode_id"], "ep-142")

    async def test_managed_episode_grounded_chat_returns_citations_and_persists_turn(self):
        pid = self.unit_a.passages[0].passage_id
        draft = f"PineDB uses tiered compaction for fast writes [{pid}]."

        def mock_gemini(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers.get("x-goog-api-key"), SYNTH_GEMINI_KEY)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_gemini_sse_bytes(draft),
            )

        with patch.object(SettingsService, "read", return_value=_approved_settings_payload()):
            status, payload = await chat_runtime.execute_episode_chat(
                self.root,
                episode_id="ep-143",
                query="How does PineDB handle compaction?",
                environ=self.env,
                transport=httpx.MockTransport(mock_gemini),
            )
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "answered")
        self.assertEqual(payload["episode_id"], "ep-143")
        self.assertIn(pid, payload["cited_passages"])
        self.assertTrue(len(payload["events"]) >= 2)
        self.assertIn("provider=gemini", payload["provider_summary"])
        self.assertNotIn(SYNTH_GEMINI_KEY, json.dumps(payload))

        with StateStore.open(self.state_root) as store:
            from src.chat.events import read_chat_conversation
            conv = read_chat_conversation(store, "ep-143")
            self.assertEqual(len(conv.completed_turns), 1)
            self.assertTrue(conv.history_complete)

    async def test_non_complete_stream_redacts_secrets_and_caller_token(self):
        pid = self.unit_a.passages[0].passage_id

        def leaking_model(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_gemini_sse_bytes(
                    f"PineDB uses tiered compaction [{pid}].",
                    model=f"bad-{SYNTH_CALLER_TOKEN}",
                    finish="SAFETY",
                ),
            )

        tok = self.root / "caller.token"
        tok.write_text(SYNTH_CALLER_TOKEN, encoding="utf-8")
        os.chmod(tok, 0o600)
        kg_env = {
            **self.env,
            "GEMINI_API_KEY": "",
            "TECHPULSE_DEPLOYMENT_PROFILE": "public",
            "TECHPULSE_LLM_KEYGATE_ENABLED": "1",
            "TECHPULSE_LLM_KEYGATE_GEMINI_URL": "http://127.0.0.1:4195/v1/techpulse/gemini-stream?alt=sse",
            "TECHPULSE_LLM_KEYGATE_CALLER_TOKEN_FILE": str(tok),
        }
        with patch.object(SettingsService, "read", return_value=_approved_settings_payload()):
            status, payload = await chat_runtime.execute_episode_chat(
                self.root,
                episode_id="ep-143",
                query="How does PineDB compact?",
                environ=kg_env,
                transport=httpx.MockTransport(leaking_model),
            )
        self.assertEqual(status, 200)
        self.assertNotIn(SYNTH_CALLER_TOKEN, json.dumps(payload))
        self.assertNotIn(SYNTH_GEMINI_KEY, json.dumps(payload))

    async def test_secret_like_question_never_leaks_and_fails_closed(self):
        called = False

        def forbidden_transport(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called = True
            raise AssertionError("Secret-bearing question must never call provider")

        with patch.object(SettingsService, "read", return_value=_approved_settings_payload()):
            status, payload = await chat_runtime.execute_episode_chat(
                self.root,
                episode_id="ep-143",
                query=f"Summarize using {SYNTH_GEMINI_KEY}",
                environ=self.env,
                transport=httpx.MockTransport(forbidden_transport),
            )
        self.assertFalse(called)
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "preflight_refused")
        self.assertNotIn(SYNTH_GEMINI_KEY, json.dumps(payload))
        self.assertNotIn(SYNTH_API_SECRET, json.dumps(payload))
