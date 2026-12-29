"""Unit & integration tests for Wave 2 PR 3B fail-closed generation & audio runtime."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import main as app_main
from src.acquisition.readiness import AdmissionDecision
from src.audio_contracts import (
    AUDIO_CONTRACT_SCHEMA_VERSION,
    TTSPinEvaluationReceipt,
    compute_tts_pin_receipt_digest,
)
from src.episode_projection import project_managed_episode
from src.evidence_contracts import (
    AcquisitionRecipe,
    BlockRelation,
    CompletionCheck,
    CompletionEvidence,
    DateEvidence,
    PublicationProvenance,
    SourceBlock,
    SourceLocator,
    SourceUnit,
    build_source_unit,
)
from src.evidence_store import EvidenceStore
from src.generation import runtime as gen_runtime
from src.generation.support_contracts import (
    T57_CATEGORIES,
    CitationRef,
    ClaimUnit,
    T57Case,
)
from src.generation.support_validator import evaluate_t57_cases
from src.operations import OperationEvent
from src.run_coordinator import capture_zone_rules, execute_coordinated_run, frozen_window
from src.settings import SettingsService
from src.state_store import StateStore


SYNTH_WHEEL_SHA = "a" * 64
VALID_SETTINGS = {
    "max_episodes_retained": 14,
    "cron_schedule": "0 6 * * *",
    "timezone_id": "Asia/Singapore",
    "chat_provider": "gemini",
    "chat_model": "gemini-3.6-flash",
}


def _make_unit(
    article_id: str,
    publisher: str,
    url: str,
    raw_blocks: list[tuple[str, str, str, str | None]],
    *,
    published: str = "2026-12-22T01:00:00Z",
) -> tuple[SourceUnit, bytes]:
    raw = json.dumps({"article_id": article_id, "blocks": raw_blocks}).encode("utf-8")
    raw_sha = hashlib.sha256(raw).hexdigest()
    blocks = tuple(
        SourceBlock(
            bid,
            kind,
            text,
            SourceLocator("html", {"selector": f"#{bid}"}),
            relations=(BlockRelation("qualifies", qualifies),) if qualifies else (),
        )
        for bid, kind, text, qualifies in raw_blocks
    )
    body_sha = hashlib.sha256("\n".join(b.text for b in blocks).encode("utf-8")).hexdigest()
    pub = DateEvidence("publisher_publication", "known", published, "meta:date", "instant", "Z", publisher, (), "")
    checks = tuple(
        CompletionCheck(cid, "passed", f"ref:{cid}:ok")
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    unit = build_source_unit(
        article_id=article_id,
        source_kind="publisher_article",
        unit_scope="single_html_article",
        publication=PublicationProvenance(publisher, url, (pub,)),
        acquisition=AcquisitionRecipe(
            mode="controlled_http",
            client="controlled-http-fixture",
            configuration_revision="cfg-v1",
            raw_representation_sha256=raw_sha,
            decoding="utf-8",
            safe_header_evidence="content-type=text/html",
            extraction_policy_revision="extract-v1",
            members=(),
        ),
        completion=CompletionEvidence(
            decision_id=f"dec-{article_id}",
            profile_revision="profile-v1",
            confirmed_complete=True,
            represented_body_sha256=body_sha,
            declared_scope="single_html_article",
            required_member_ids=(),
            observed_member_ids=(),
            checks=checks,
        ),
        blocks=blocks,
    )
    return unit, raw


def _cite_full(unit: SourceUnit, passage_idx: int = 0) -> CitationRef:
    p = unit.passages[passage_idx]
    return CitationRef(unit.article_id, unit.version_id, p.passage_id, 0, len(p.text), p.text)


def _build_fixture_t57(unit_a: SourceUnit, unit_b: SourceUnit):
    cite_a = _cite_full(unit_a, 1)
    cite_b = _cite_full(unit_b, 1)
    cases = []
    for cat in sorted(T57_CATEGORIES):
        cid = f"case-{cat}"
        if cat == "supported":
            c = ClaimUnit(cid, unit_b.passages[1].text, "fact", (cite_b,), (), unit_b.publication.publisher)
            cases.append(T57Case(cid, cat, True, "supported", (unit_b,), (c,), (unit_b.passages[1].text,)))
        elif cat == "unsupported":
            c = ClaimUnit(cid, "PineDB launches rockets to Mars daily", "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), ("PineDB launches rockets to Mars daily",)))
        elif cat == "wrongly_attributed":
            c = ClaimUnit(cid, unit_a.passages[1].text, "fact", (cite_a,), (), "Wrong Publisher")
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_a,), (c,), (unit_a.passages[1].text,)))
        elif cat == "qualification_losing":
            c = ClaimUnit(cid, unit_a.passages[1].text, "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), (unit_a.passages[1].text,)))
        elif cat == "conflicting":
            c = ClaimUnit(cid, "OakStore never batches writes into segments.", "fact", (cite_b,), (), unit_b.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_b,), (c,), ("OakStore never batches writes into segments.",)))
        elif cat == "irrelevant_citation":
            bad = CitationRef(unit_a.article_id, unit_a.version_id, "missing:passage", 0, 4, "none")
            c = ClaimUnit(cid, unit_a.passages[1].text, "fact", (bad,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), (unit_a.passages[1].text,)))
        elif cat == "unstated_assumption":
            c = ClaimUnit(cid, "PineDB achieves 99ms latency universally.", "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_a,), (c,), ("PineDB achieves 99ms latency universally.",)))
    return evaluate_t57_cases(
        "t57-gen-fixture",
        tuple(cases),
        gen_runtime.default_generation_claim_verifier,
        is_human_frozen_gold=True,
    )


def _t57_to_json(receipt, *, verifier_id=None, verifier_sha256=None, verifier_binding_sha256=None) -> str:
    vid = gen_runtime.VERIFIER_ID if verifier_id is None else verifier_id
    vsha = gen_runtime.GENERATION_VERIFIER_CODE_SHA256 if verifier_sha256 is None else verifier_sha256
    binding = (
        gen_runtime.compute_t57_verifier_binding_sha256(vid, vsha, receipt.receipt_digest)
        if verifier_binding_sha256 is None
        else verifier_binding_sha256
    )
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
        "verifier_id": vid,
        "verifier_sha256": vsha,
        "verifier_binding_sha256": binding,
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


def _build_fixture_tts_pin(*, is_synthetic: bool = False) -> TTSPinEvaluationReceipt:
    draft = TTSPinEvaluationReceipt(
        schema_version=AUDIO_CONTRACT_SCHEMA_VERSION,
        evaluation_id="tts-pin-test-fixture",
        package_name="edge-tts",
        package_version="7.4.2",
        wheel_sha256=SYNTH_WHEEL_SHA,
        license_spdx="LGPL-3.0-only",
        isolated_probe_passed=True,
        probe_evidence_ref="fixture-probe-ref-001",
        is_synthetic_fixture=is_synthetic,
        adoption_eligible=not is_synthetic,
        blocking_reasons=("synthetic_fixture_not_adoption_eligible",) if is_synthetic else (),
        receipt_digest="",
    )
    return TTSPinEvaluationReceipt(
        **{**draft.__dict__, "receipt_digest": compute_tts_pin_receipt_digest(draft)}
    )


def _tts_pin_to_json(receipt: TTSPinEvaluationReceipt) -> str:
    return json.dumps({
        "schema_version": receipt.schema_version,
        "evaluation_id": receipt.evaluation_id,
        "package_name": receipt.package_name,
        "package_version": receipt.package_version,
        "wheel_sha256": receipt.wheel_sha256,
        "license_spdx": receipt.license_spdx,
        "isolated_probe_passed": receipt.isolated_probe_passed,
        "probe_evidence_ref": receipt.probe_evidence_ref,
        "is_synthetic_fixture": receipt.is_synthetic_fixture,
        "adoption_eligible": receipt.adoption_eligible,
        "blocking_reasons": list(receipt.blocking_reasons),
        "receipt_digest": receipt.receipt_digest,
    })


def _generate_valid_mp3_bytes(duration_seconds: float = 1.0) -> bytes:
    with tempfile.TemporaryDirectory(prefix="tp-mp3-") as d:
        out = Path(d) / "tone.mp3"
        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_seconds}",
                "-q:a", "9", "-acodec", "libmp3lame", str(out),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return out.read_bytes()


class GenerationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tp-gen-rt-")
        self.root = Path(self.tmp.name)
        (self.root / "episodes").mkdir()
        (self.root / "audio").mkdir()
        SettingsService(self.root).save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        self.state_root = self.root / "state"

        self.unit_a, self.raw_a = _make_unit(
            "art-pinedb",
            "Alder Labs",
            "https://alder.example.com/pinedb",
            [
                ("h1", "heading", "PineDB Tiered Compaction", None),
                ("b1", "paragraph", "PineDB uses tiered compaction for fast writes.", None),
                ("b2", "paragraph", "Storage nodes flush immutable SSTables asynchronously.", None),
                ("q1", "qualification", "Benchmark excluded multi-region writes.", "b1"),
            ],
        )
        self.unit_b, self.raw_b = _make_unit(
            "art-oakstore",
            "Birch Press",
            "https://birch.example.com/oakstore",
            [
                ("h1", "heading", "OakStore Segment Batching", None),
                ("b1", "paragraph", "OakStore batches writes into segments.", None),
            ],
        )
        self.t57 = _build_fixture_t57(self.unit_a, self.unit_b)
        self.tts_pin = _build_fixture_tts_pin(is_synthetic=False)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_unit(self, unit: SourceUnit, raw: bytes):
        with StateStore.open(self.state_root) as store:
            with patch("src.evidence_store.admit_source_unit") as mock_admit:
                mock_admit.return_value = AdmissionDecision(True, "admitted_synthetic_fixture", unit.version_id)
                EvidenceStore(store).save(unit, raw, ())

    def _claim_manual_run(self, run_id: str) -> None:
        with StateStore.open(self.state_root) as store:
            sched = store.schedule_revisions()[-1]
            rules = capture_zone_rules(sched["timezone_id"])
            window = frozen_window(datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc), rules)
            context = {
                "trigger": "manual",
                "settings_revision": 1,
                "settings": dict(VALID_SETTINGS),
                "schedule_revision": sched["revision"],
                "timezone_id": sched["timezone_id"],
                "rule_sha256": sched["rule_sha256"],
                "rule_provider": sched["rule_provider"],
                "local_date": window.local_date.isoformat(),
                "lower_date": window.lower_date.isoformat(),
                "lower_utc": window.lower_utc.isoformat(),
                "started_utc": window.upper_utc.isoformat(),
                "slot": None,
                "catch_up_slots": [],
            }
            intent = OperationEvent.build(
                "run", run_id, "intent", {"run_id": run_id, "trigger": "manual"}, component="scheduler"
            )
            self.assertTrue(
                store.claim_run(run_id, f"nonce-{run_id}", "boot-test", 4242, "start-test", context, intent_event=intent)
            )

    async def test_empty_store_fails_closed_with_source_not_admitted(self):
        self._claim_manual_run("run-empty-1")
        stages = gen_runtime.build_runtime_publication_stages(environ={})
        outcome = await execute_coordinated_run(self.root, "run-empty-1", stages=stages)
        self.assertEqual((outcome.status, outcome.reason), ("failed", "source_not_admitted"))
        self.assertIsNone(outcome.episode_id)

    def test_hardened_receipt_loaders_reject_unsafe_paths_and_malformed_json(self):
        with tempfile.TemporaryDirectory(prefix="tp-rcpt-") as rdir:
            base = Path(rdir).resolve()
            t57_file = base / "t57.json"
            t57_file.write_text(_t57_to_json(self.t57), encoding="utf-8")
            os.chmod(t57_file, 0o600)

            pin_file = base / "pin.json"
            pin_file.write_text(_tts_pin_to_json(self.tts_pin), encoding="utf-8")
            os.chmod(pin_file, 0o600)

            # Valid baseline
            self.assertIsNotNone(gen_runtime.load_t57_receipt_file(str(t57_file)))
            self.assertIsNotNone(gen_runtime.load_tts_pin_receipt_file(str(pin_file), expected_wheel_sha256=SYNTH_WHEEL_SHA))

            # Relative, traversal, symlink, writable, wrong st_uid, dup keys, NaN, deep nesting
            self.assertIsNone(gen_runtime.load_t57_receipt_file("relative/t57.json"))
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(base / "sub" / ".." / "t57.json")))
            link = base / "t57_link.json"
            link.symlink_to(t57_file)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(link)))
            writable = base / "t57_w.json"
            writable.write_text(_t57_to_json(self.t57), encoding="utf-8")
            os.chmod(writable, 0o666)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(writable)))

            real_st = os.lstat(t57_file)
            bad_uid_st = os.stat_result((real_st.st_mode, real_st.st_ino, real_st.st_dev, 1, os.geteuid() + 999, 0, real_st.st_size, 0, 0, 0))
            with patch("src.generation.runtime.os.lstat", side_effect=lambda p: bad_uid_st if Path(p) == t57_file else os.stat(p)):
                self.assertIsNone(gen_runtime.load_t57_receipt_file(str(t57_file)))
            with patch("src.generation.runtime.os.fstat", return_value=bad_uid_st):
                self.assertIsNone(gen_runtime.load_t57_receipt_file(str(t57_file)))

            dup = base / "dup.json"
            dup.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
            os.chmod(dup, 0o600)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(dup)))

            nan_f = base / "nan.json"
            nan_f.write_text('{"schema_version": NaN}', encoding="utf-8")
            os.chmod(nan_f, 0o600)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(nan_f)))

            deep_f = base / "deep.json"
            deep_f.write_text("[" * 1200 + "]" * 1200, encoding="utf-8")
            os.chmod(deep_f, 0o600)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(deep_f)))

            wrong_sha_t57 = base / "t57_sha.json"
            wrong_sha_t57.write_text(_t57_to_json(self.t57, verifier_sha256="0" * 64), encoding="utf-8")
            os.chmod(wrong_sha_t57, 0o600)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(wrong_sha_t57)))

            self.assertIsNone(gen_runtime.load_tts_pin_receipt_file(str(pin_file), expected_wheel_sha256="b" * 64))
            synth_pin_file = base / "synth_pin.json"
            synth_pin_file.write_text(_tts_pin_to_json(_build_fixture_tts_pin(is_synthetic=True)), encoding="utf-8")
            os.chmod(synth_pin_file, 0o600)
            self.assertIsNone(gen_runtime.load_tts_pin_receipt_file(str(synth_pin_file), expected_wheel_sha256=SYNTH_WHEEL_SHA))

    async def test_publishes_episode_without_tts_pin_and_projects_cleanly(self):
        self._seed_unit(self.unit_a, self.raw_a)
        self._claim_manual_run("run-no-tts-1")
        stages = gen_runtime.build_runtime_publication_stages(
            environ={},
            t57_receipt_override=self.t57,
        )
        outcome = await execute_coordinated_run(self.root, "run-no-tts-1", stages=stages)
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(outcome.episode_id, "ep-143")
        self.assertEqual(outcome.audio_status, "unavailable")
        self.assertEqual(outcome.audio_reason, "tts_pin_unready")

        projected = project_managed_episode(self.state_root, "ep-143")
        self.assertIsNotNone(projected)
        self.assertEqual(projected["audio_url"], "")
        self.assertEqual(projected["presenter"], gen_runtime.DEFAULT_PRESENTER_NAME)
        self.assertEqual(len(projected["briefing_jobs"]), 1)
        self.assertEqual(len(projected["practice_cards"]), 1)
        # L4-DETERMINISTIC-BRIEFING-HEADING-AS-PRIMARY: summary starts at body paragraph b1, not heading h1.
        self.assertEqual(
            projected["briefing_jobs"][0]["briefing"]["summary"],
            "PineDB uses tiered compaction for fast writes.",
        )
        self.assertFalse(projected["seeks_enabled"])

        # Finish the first run claim before starting the second run to test coverage idempotency.
        with StateStore.open(self.state_root) as store:
            store.finish_run(
                "run-no-tts-1",
                "nonce-run-no-tts-1",
                "completed",
                result_event=OperationEvent.build(
                    "run",
                    "run-no-tts-1",
                    "result",
                    {"run_id": "run-no-tts-1", "trigger": "manual", "outcome": "completed"},
                    component="pipeline",
                ),
            )
        self._claim_manual_run("run-no-tts-2")
        outcome_2 = await execute_coordinated_run(self.root, "run-no-tts-2", stages=stages)
        self.assertEqual((outcome_2.status, outcome_2.reason), ("failed", "source_not_admitted"))

    async def test_publishes_episode_with_verified_audio_and_serves_http_ranges(self):
        if shutil.which("ffmpeg") is None:
            self.skipTest("ffmpeg required for MP3 verification")
        mp3_bytes = _generate_valid_mp3_bytes(1.0)
        self._seed_unit(self.unit_a, self.raw_a)
        self._claim_manual_run("run-with-audio-1")

        def synth_renderer(_text: str, _voice: str, output_path: str) -> None:
            Path(output_path).write_bytes(mp3_bytes)

        stages = gen_runtime.build_runtime_publication_stages(
            environ={},
            t57_receipt_override=self.t57,
            tts_pin_receipt_override=self.tts_pin,
            expected_wheel_sha256_override=SYNTH_WHEEL_SHA,
            audio_renderer=synth_renderer,
        )
        outcome = await execute_coordinated_run(self.root, "run-with-audio-1", stages=stages)
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(outcome.episode_id, "ep-143")
        self.assertEqual(outcome.audio_status, "available")

        projected = project_managed_episode(self.state_root, "ep-143")
        self.assertEqual(projected["audio_url"], "/audio/ep-143.mp3")
        self.assertTrue(projected["seeks_enabled"])
        self.assertEqual(projected["cue_alignment_status"], "measured_aligned")
        self.assertEqual(projected["presenter"], gen_runtime.DEFAULT_PRESENTER_NAME)

        with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.object(
            app_main, "EPISODES_DIR", str(self.root / "episodes")
        ), patch.dict(os.environ, {"API_SECRET_KEY": ""}):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_main.app), base_url="http://test"
            ) as client:
                ep = await client.get("/api/episodes/ep-143")
                self.assertEqual(ep.status_code, 200)
                self.assertEqual(ep.json()["audio_url"], "/audio/ep-143.mp3")
                audio_full = await client.get("/audio/ep-143.mp3")
                self.assertEqual(audio_full.status_code, 200)
                self.assertEqual(audio_full.headers.get("content-type"), "audio/mpeg")
                audio_range = await client.get("/audio/ep-143.mp3", headers={"Range": "bytes=0-127"})
                self.assertEqual(audio_range.status_code, 206)
                self.assertEqual(len(audio_range.content), 128)

    async def test_tts_renderer_failure_preserves_episode_and_briefings(self):
        self._seed_unit(self.unit_a, self.raw_a)
        self._claim_manual_run("run-tts-fail-1")

        def failing_renderer(_text: str, _voice: str, _output_path: str) -> None:
            raise RuntimeError("upstream_tts_unreachable")

        stages = gen_runtime.build_runtime_publication_stages(
            environ={},
            t57_receipt_override=self.t57,
            tts_pin_receipt_override=self.tts_pin,
            expected_wheel_sha256_override=SYNTH_WHEEL_SHA,
            audio_renderer=failing_renderer,
        )
        outcome = await execute_coordinated_run(self.root, "run-tts-fail-1", stages=stages)
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(outcome.episode_id, "ep-143")
        self.assertEqual(outcome.audio_status, "unavailable")
        projected = project_managed_episode(self.state_root, "ep-143")
        self.assertEqual(len(projected["briefing_jobs"]), 1)
        self.assertEqual(projected["audio_url"], "")

    async def test_pi_r1_hardening_regressions(self):
        # Unsafe Unicode filtered from caveats & SSML tags neutralized in spoken_text.
        u_bad, _ = _make_unit(
            "art-unsafe",
            "Alder Labs",
            "https://alder.example.com/unsafe",
            [
                ("h1", "heading", "Bad\u202e Title <script>alert(1)</script>", None),
                ("b1", "paragraph", "Safe body fact about <break time=\"5s\"/> storage.", None),
                ("q1", "qualification", "Hidden \u202e override caveat.", "b1"),
            ],
        )
        title = gen_runtime._derive_article_title(u_bad)
        self.assertNotIn("\u202e", title)
        self.assertNotIn("<", title)
        self.assertNotIn(">", title)
        safe_spoken = gen_runtime._sanitize_spoken_plain_text('Hello <break time="5s"/> world.')
        self.assertNotIn("<", safe_spoken)
        self.assertNotIn(">", safe_spoken)
        with self.assertRaises(ValueError):
            gen_runtime._sanitize_spoken_plain_text("bad\x1b[31m text")

        # Non-gold and tampered-digest T57 receipts rejected by loader and acquire.
        with tempfile.TemporaryDirectory(prefix="tp-t57-neg-") as rdir:
            base = Path(rdir).resolve()
            non_gold = json.loads(_t57_to_json(self.t57))
            non_gold["is_human_frozen_gold"] = False
            non_gold["adoption_eligible"] = False
            ng_file = base / "ng.json"
            ng_file.write_text(json.dumps(non_gold), encoding="utf-8")
            os.chmod(ng_file, 0o600)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(ng_file)))

            tampered = json.loads(_t57_to_json(self.t57))
            tampered["receipt_digest"] = "f" * 64
            tm_file = base / "tm.json"
            tm_file.write_text(json.dumps(tampered), encoding="utf-8")
            os.chmod(tm_file, 0o600)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(tm_file)))

            # TECHPULSE_CHAT_T57_RECEIPT_FILE must NOT satisfy load_generation_t57_receipt.
            good_file = base / "good.json"
            good_file.write_text(_t57_to_json(self.t57), encoding="utf-8")
            os.chmod(good_file, 0o600)
            self.assertIsNone(gen_runtime.load_generation_t57_receipt({"TECHPULSE_CHAT_T57_RECEIPT_FILE": str(good_file)}))
            self.assertIsNotNone(gen_runtime.load_generation_t57_receipt({"TECHPULSE_GENERATION_T57_RECEIPT_FILE": str(good_file)}))

            # Unsafe Unicode in TTS pin string fields rejected.
            bad_pin = json.loads(_tts_pin_to_json(self.tts_pin))
            bad_pin["probe_evidence_ref"] = "ref\u202ebad"
            bp_file = base / "bp.json"
            bp_file.write_text(json.dumps(bad_pin), encoding="utf-8")
            os.chmod(bp_file, 0o600)
            self.assertIsNone(gen_runtime.load_tts_pin_receipt_file(str(bp_file), expected_wheel_sha256=SYNTH_WHEEL_SHA))

        # Out-of-window and unparseable publication dates fail closed.
        class _Ctx:
            lower_utc = datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)
            started_utc = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
        u_old, _ = _make_unit("art-old", "Old", "https://old.example.com/a", [("b1", "paragraph", "Old article body text.", None)], published="2020-01-01T00:00:00Z")
        u_bad_date, _ = _make_unit("art-bad", "Bad", "https://bad.example.com/a", [("b1", "paragraph", "Bad date body text.", None)], published="not-a-date")
        self.assertFalse(gen_runtime._is_within_window(u_old, _Ctx()))
        self.assertFalse(gen_runtime._is_within_window(u_bad_date, _Ctx()))
        self.assertTrue(gen_runtime._is_within_window(self.unit_a, _Ctx()))

        # Unit with ONLY a qualification block (linked to an unusable short block) must NOT promote qualification to fact claim.
        u_qual_only, _ = _make_unit(
            "art-qonly",
            "Qual",
            "https://qual.example.com/a",
            [
                ("b1", "paragraph", "Hi.", None),
                ("q1", "qualification", "Only a qualification block here.", "b1"),
            ],
        )
        class _Req:
            unit = u_qual_only
            article_title = "Qual Only"
        with self.assertRaisesRegex(ValueError, "no_supported_passages"):
            gen_runtime._build_deterministic_briefing_draft(_Req())

        # Unsafe Unicode in qualification block fails closed in briefing & narration drafts.
        class _UnsafeQualReq:
            unit = u_bad
            article_title = "Unsafe Qual"
        with self.assertRaisesRegex(ValueError, "unsafe_qualification_unicode"):
            gen_runtime._build_deterministic_briefing_draft(_UnsafeQualReq())
        with self.assertRaisesRegex(ValueError, "unsafe_qualification_unicode"):
            from src.generation.narration_contracts import NarrationEpisodeRequest, NarrationSourceInput, NarrationStoryPlan
            gen_runtime._build_deterministic_narration_draft(
                NarrationEpisodeRequest(
                    episode_id="ep-qbad",
                    presenter_name="Alex Mercer",
                    voice_id="en-US-AndrewNeural",
                    story_plans=(
                        NarrationStoryPlan(
                            story_id="s1",
                            primary_domain="arch",
                            chapter_title="Unsafe Qual",
                            source_inputs=(
                                NarrationSourceInput(
                                    unit=u_bad,
                                    primary_domain="arch",
                                    article_title="Unsafe Qual",
                                ),
                            ),
                        ),
                    ),
                )
            )

        # Tampered verifier_binding_sha256 / relabeled verifier_sha256 rejected.
        with tempfile.TemporaryDirectory(prefix="tp-t57-bind-") as bdir:
            bfile = Path(bdir) / "relabel.json"
            relabel = json.loads(_t57_to_json(self.t57))
            relabel["verifier_sha256"] = "0" * 64
            bfile.write_text(json.dumps(relabel), encoding="utf-8")
            os.chmod(bfile, 0o600)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(bfile)))

            bad_bind = json.loads(_t57_to_json(self.t57, verifier_binding_sha256="1" * 64))
            bfile.write_text(json.dumps(bad_bind), encoding="utf-8")
            os.chmod(bfile, 0o600)
            self.assertIsNone(gen_runtime.load_t57_receipt_file(str(bfile)))

        # Non-canonical passage_id misses fail closed; adjacent qualification required for supported.
        from src.generation.support_contracts import AtomicVerificationContext
        bad_ref = CitationRef(self.unit_b.article_id, self.unit_b.version_id, "b1", 0, len(self.unit_b.blocks[1].text), self.unit_b.blocks[1].text)
        bad_ctx = AtomicVerificationContext(
            claim=ClaimUnit("c-pid", self.unit_b.blocks[1].text, "fact", (bad_ref,), (), self.unit_b.publication.publisher),
            cited_blocks=(self.unit_b.blocks[1],),
            adjacent_qualification_blocks=(),
            whole_article_caveat_blocks=(),
            publisher_attributions=((self.unit_b.article_id, self.unit_b.publication.publisher),),
        )
        self.assertEqual(gen_runtime.default_generation_claim_verifier(bad_ctx).verdict, "insufficient")
        good_ref = _cite_full(self.unit_a, 1)
        qual_ctx = AtomicVerificationContext(
            claim=ClaimUnit("c-qual", self.unit_a.passages[1].text, "fact", (good_ref,), (), self.unit_a.publication.publisher),
            cited_blocks=(self.unit_a.blocks[1],),
            adjacent_qualification_blocks=(self.unit_a.blocks[2],),
            whole_article_caveat_blocks=(self.unit_a.blocks[2],),
            publisher_attributions=((self.unit_a.article_id, self.unit_a.publication.publisher),),
        )
        qual_res = gen_runtime.default_generation_claim_verifier(qual_ctx)
        self.assertEqual(qual_res.verdict, "insufficient")
        self.assertEqual(qual_res.reason, "missing_adjacent_qualification")

        # Single-call fullwidth U+FF1C / U+FF1E markup normalized & stripped.
        fw_cleaned = gen_runtime._sanitize_spoken_plain_text("Hello \uff1cscript\uff1ealert(1)\uff1c/script\uff1e world.")
        self.assertNotIn("<", fw_cleaned)
        self.assertNotIn(">", fw_cleaned)
        self.assertNotIn("\uff1c", fw_cleaned)
        self.assertNotIn("\uff1e", fw_cleaned)
        self.assertNotIn("script", fw_cleaned.lower())

        # Keyset pagination returns cursor beyond first page.
        class _FakeCursor:
            def __init__(self, rows):
                self._rows = rows
            def fetchall(self):
                return self._rows
        class _FakeDb:
            def execute(self, sql, params=()):
                after = params[0] if len(params) == 2 else ""
                if not after:
                    return _FakeCursor([(f"source-unit:{'a' * 64}",), (f"source-unit:{'b' * 64}",)])
                return _FakeCursor([(f"source-unit:{'c' * 64}",)])
        class _FakeStore:
            _db = _FakeDb()
        p1, cur = gen_runtime._list_admitted_version_ids_page(_FakeStore(), limit=2)
        self.assertEqual(len(p1), 2)
        self.assertEqual(cur, f"source-unit:{'b' * 64}")
        p2, cur2 = gen_runtime._list_admitted_version_ids_page(_FakeStore(), after_artifact_id=cur, limit=2)
        self.assertEqual(p2, ["c" * 64])
        self.assertIsNone(cur2)

        # U+2028-only qualification block fails closed before str.strip() filtering (defense-in-depth).
        from types import SimpleNamespace
        fake_sep_unit = SimpleNamespace(
            blocks=(
                SimpleNamespace(block_id="b1", kind="paragraph", text="Normal body fact for separator test.", relations=()),
                SimpleNamespace(block_id="q1", kind="qualification", text="\u2028", relations=()),
            ),
            passages=(),
        )
        class _SepQualReq:
            unit = fake_sep_unit
            article_title = "Sep Qual"
        with self.assertRaisesRegex(ValueError, "unsafe_qualification_unicode"):
            gen_runtime._build_deterministic_briefing_draft(_SepQualReq())

        # All-invalid full page still returns non-null next_cursor for continuation.
        class _InvalidPageDb:
            def execute(self, sql, params=()):
                self.last_sql = sql
                return _FakeCursor([("source-unit:bad-1",), ("source-unit:bad-2",)])
        class _InvalidPageStore:
            _db = _InvalidPageDb()
        p_inv, cur_inv = gen_runtime._list_admitted_version_ids_page(_InvalidPageStore(), limit=2)
        self.assertEqual(p_inv, [])
        self.assertEqual(cur_inv, "source-unit:bad-2")
        self.assertIn("GLOB 'source-unit:*'", _InvalidPageStore._db.last_sql)

    def test_deterministic_briefing_skips_duplicate_headline_passages_and_homelab_yield_limits(self):
        from src.acquisition.homelab_fetch import (
            HOMELAB_BATCH_TIMEOUT_SECONDS,
            HOMELAB_PER_URL_TIMEOUT_SECONDS,
            MAX_HOMELAB_DECOMPRESSED_BYTES,
            MAX_HOMELAB_FETCH_BYTES,
            MAX_HOMELAB_FETCH_CANDIDATES,
        )
        from src.generation.briefing_contracts import BriefingSelectionInput

        self.assertEqual(MAX_HOMELAB_FETCH_CANDIDATES, 32)
        self.assertEqual(HOMELAB_BATCH_TIMEOUT_SECONDS, 45.0)
        self.assertEqual(HOMELAB_PER_URL_TIMEOUT_SECONDS, 10.0)
        self.assertEqual(MAX_HOMELAB_FETCH_BYTES, 2_000_000)
        self.assertEqual(MAX_HOMELAB_DECOMPRESSED_BYTES, 4_000_000)

        headline = "Distributed Consensus Engine Cuts Tail Latency Across Multi-Region Clusters"
        body_1 = "Quorum leases eliminate cross-region round trips on leader reads under steady workloads."
        body_2 = "Deterministic log compaction reduces p99 tail spikes during snapshot transfers."
        u_dup_title, _ = _make_unit(
            "art-dup-headline",
            "InfraPub",
            "https://infrapub.example.com/consensus",
            [
                ("b0", "paragraph", headline, None),
                ("b1", "paragraph", body_1, None),
                ("b2", "paragraph", body_2, None),
            ],
        )
        draft = gen_runtime._build_deterministic_briefing_draft(
            BriefingSelectionInput(
                unit=u_dup_title,
                primary_domain="arch",
                article_title=headline,
            )
        )
        self.assertEqual(draft.summary_claim.claim_text, body_1)
        self.assertNotEqual(draft.summary_claim.claim_text, headline)
        self.assertEqual([t.claim.claim_text for t in draft.takeaways], [body_1, body_2])
        self.assertEqual(draft.practical_implication.claim.claim_text, body_2)
        for tp in draft.interview_angle.talking_point_claims:
            self.assertNotIn(headline, tp.claim_text)

    async def test_pr71_aws_security_breadcrumb_and_hudi_title_suffix_substantive_filtering(self):
        import httpx

        from src.generation.briefing_contracts import BriefingSelectionInput
        from src.generation.narration_contracts import NarrationSourceInput, NarrationStoryPlan
        from src.generation.studio_voiceover import (
            _extract_story_evidence_parts,
            _is_substantive_fact,
            build_default_speakers,
            build_deterministic_two_host_dialogue,
            generate_chapter_dialogue,
        )

        # 1. AWS Security Blog fixture: short breadcrumb/byline blocks followed by 3 substantive facts.
        aws_title = "Automating Least-Privilege IAM Policies Across Multi-Account Organizations | AWS Security Blog"
        aws_f1 = "Automated IAM Access Analyzer findings identify unused cross-account permissions within ninety-day activity windows."
        aws_f2 = "Service control policies enforce organization-wide guardrails before workload deployment pipelines assume execution roles."
        aws_f3 = "Step Functions remediation workflows stage scoped policy diffs for security engineer approval prior to cutover."
        self.assertFalse(_is_substantive_fact("AWS Security Blog", aws_title, "aws.amazon.com"))
        self.assertFalse(_is_substantive_fact("By Jane Doe", aws_title, "aws.amazon.com"))
        self.assertFalse(_is_substantive_fact("Dec 22, 2026", aws_title, "aws.amazon.com"))
        self.assertTrue(_is_substantive_fact(aws_f1, aws_title, "aws.amazon.com"))

        u_aws, _ = _make_unit(
            "art-aws-sec",
            "aws.amazon.com",
            "https://aws.amazon.com/blogs/security/least-privilege",
            [
                ("b0", "paragraph", "AWS Security Blog", None),
                ("b1", "paragraph", "By Jane Doe", None),
                ("b2", "paragraph", "Dec 22, 2026", None),
                ("b3", "paragraph", aws_f1, None),
                ("b4", "paragraph", aws_f2, None),
                ("b5", "paragraph", aws_f3, None),
            ],
        )
        aws_draft = gen_runtime._build_deterministic_briefing_draft(
            BriefingSelectionInput(unit=u_aws, primary_domain="sec", article_title=aws_title)
        )
        self.assertEqual(aws_draft.summary_claim.claim_text, aws_f1)
        self.assertEqual(
            [t.claim.claim_text for t in aws_draft.takeaways],
            [aws_f1, aws_f2, aws_f3][: len(aws_draft.takeaways)],
        )
        for boilerplate in ("AWS Security Blog", "By Jane Doe", "Dec 22, 2026"):
            self.assertNotEqual(aws_draft.summary_claim.claim_text, boilerplate)
            self.assertNotEqual(aws_draft.practical_implication.claim.claim_text, boilerplate)
            for tk in aws_draft.takeaways:
                self.assertNotEqual(tk.claim.claim_text, boilerplate)

        aws_plan = NarrationStoryPlan(
            story_id="story-aws",
            primary_domain="sec",
            chapter_title=aws_title,
            source_inputs=(NarrationSourceInput(unit=u_aws, primary_domain="sec", article_title=aws_title),),
        )
        _, _, extracted_aws_facts, _ = _extract_story_evidence_parts(aws_plan)
        self.assertEqual(extracted_aws_facts, [aws_f1, aws_f2, aws_f3])

        speakers = build_default_speakers({})
        _, aws_turns = build_deterministic_two_host_dialogue(aws_plan, speakers)
        # 1 intro turn + 3 substantive fact turns = 4 turns!
        self.assertEqual(len(aws_turns), 4)
        self.assertIn("Automated IAM Access Analyzer", aws_turns[1]["text"])
        self.assertIn("Service control policies", aws_turns[2]["text"])
        self.assertIn("Step Functions remediation", aws_turns[3]["text"])

        # 2. Apache Hudi fixture: title has trailing ' | Apache Hudi', first block repeats core headline (>=45 chars, >=6 words).
        hudi_title = "Variant in hudi-rs: Semi-Structured Data Without a JVM | Apache Hudi"
        hudi_dup_block = "Variant in hudi-rs: Semi-Structured Data Without a JVM"
        hudi_f1 = "Native Rust Variant shredding stores hot JSON paths in typed Parquet columns while preserving lossless schema evolution."
        hudi_f2 = "Eliminating the JVM runtime bridge cuts cold-start overhead for serverless lakehouse compaction and edge ingestion workers."
        hudi_f3 = "DataFusion predicate pushdown evaluates shredded Variant subfields directly on Arrow record batches without full deserialization."
        self.assertFalse(_is_substantive_fact(hudi_dup_block, hudi_title, "hudi.apache.org"))
        self.assertTrue(_is_substantive_fact(hudi_f1, hudi_title, "hudi.apache.org"))

        extra_facts = [
            f"Additional benchmark detail number {idx} demonstrates predictable memory bounds across partitioned Parquet lakehouse tables."
            for idx in range(4, 10)
        ]
        u_hudi, _ = _make_unit(
            "art-hudi-rs",
            "hudi.apache.org",
            "https://hudi.apache.org/blog/variant-in-hudi-rs",
            [
                ("b0", "paragraph", hudi_dup_block, None),
                ("b1", "paragraph", hudi_f1, None),
                ("b2", "paragraph", hudi_f2, None),
                ("b3", "paragraph", hudi_f3, None),
                *((f"bx{i}", "paragraph", txt, None) for i, txt in enumerate(extra_facts)),
            ],
        )
        hudi_draft = gen_runtime._build_deterministic_briefing_draft(
            BriefingSelectionInput(unit=u_hudi, primary_domain="data", article_title=hudi_title)
        )
        self.assertEqual(hudi_draft.summary_claim.claim_text, hudi_f1)
        self.assertNotEqual(hudi_draft.summary_claim.claim_text, hudi_dup_block)
        for tk in hudi_draft.takeaways:
            self.assertNotEqual(tk.claim.claim_text, hudi_dup_block)
        self.assertNotEqual(hudi_draft.practical_implication.claim.claim_text, hudi_dup_block)

        hudi_plan = NarrationStoryPlan(
            story_id="story-hudi",
            primary_domain="data",
            chapter_title=hudi_title,
            source_inputs=(NarrationSourceInput(unit=u_hudi, primary_domain="data", article_title=hudi_title),),
        )
        _, _, extracted_hudi_facts, _ = _extract_story_evidence_parts(hudi_plan)
        self.assertNotIn(hudi_dup_block, extracted_hudi_facts)
        self.assertEqual(extracted_hudi_facts[:3], [hudi_f1, hudi_f2, hudi_f3])

        captured_llm_payload: dict = {}

        def _llm_capture(req: httpx.Request) -> httpx.Response:
            captured_llm_payload.update(json.loads(req.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "turns": [
                                                    {"speaker": "Marcus", "style": "warm and welcoming", "text": "Apache Hudi brings Variant encoding directly to Rust."},
                                                    {"speaker": "Elena", "style": "calm and clear", "text": "That removes the JVM bridge for semi-structured lakehouse queries."},
                                                    {"speaker": "Marcus", "style": "analytical and measured", "text": "DataFusion pushes predicates straight into shredded Parquet subfields."},
                                                    {"speaker": "Elena", "style": "summarizing clearly", "text": "Cold-start latency drops sharply on serverless workers."},
                                                ]
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                },
            )

        _, _, mode = await generate_chapter_dialogue(
            hudi_plan,
            environ={"GEMINI_API_KEY": "AIzaTestSubstantiveDepthKey1234"},
            llm_transport=httpx.MockTransport(_llm_capture),
        )
        self.assertEqual(mode, "llm_conversational")
        user_ev = captured_llm_payload["contents"][0]["parts"][0]["text"]
        sys_inst = captured_llm_payload["systemInstruction"]["parts"][0]["text"]
        self.assertIn("breadcrumbs", sys_inst)
        # Verify 8th substantive fact (extra_facts[4], index 7 overall) is included in prompt evidence!
        self.assertIn("Additional benchmark detail number 8", user_ev)
