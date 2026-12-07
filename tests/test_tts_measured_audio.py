"""Offline unit and fixture acceptance tests for TP21 / AC-TP21 measured main audio."""

import asyncio
from dataclasses import replace
import hashlib
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["GEMINI_API_KEY"] = ""
os.environ["API_SECRET_KEY"] = ""

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.audio_contracts import (
    AUDIO_CONTRACT_SCHEMA_VERSION,
    AUDIO_FAILURE_CATEGORIES,
    TTS_STAGE_OUTCOMES,
    AudioArtifactRecipe,
    MainAudioRenderOutcome,
    TTSPinEvaluationReceipt,
    V2AudioPublicationBinding,
    VersionedMainAudioArtifact,
    compute_audio_artifact_recipe_digest,
    compute_tts_pin_receipt_digest,
    compute_v2_publication_binding_digest,
)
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
from src.generation import (
    T57_CATEGORIES,
    AtomicVerificationResult,
    CitationRef,
    ClaimUnit,
    EpisodeNarrationDraft,
    NarrationEpisodeRequest,
    NarrationSegmentDraft,
    NarrationSourceInput,
    NarrationStoryDraft,
    NarrationStoryPlan,
    T57CaseOutcome,
    T57EvaluationReceipt,
    generate_episode_narration,
)
from src.state_store import StateStore
from src.story_manifest import (
    bind_episode_main_audio_publication,
    validate_v2_audio_publication_binding,
)
import src.tts_engine as tts_engine
from src.tts_engine import (
    VOICE_MAP,
    _concat_mp3,
    evaluate_tts_pin,
    reject_legacy_audio_path,
    render_episode_main_audio,
    verify_decoded_audio_bytes,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_mp3_bytes(frame_count: int = 40) -> bytes:
    """Build valid MPEG-1 Layer III frames (417 bytes/frame, ~26.12 ms/frame)."""
    frame = b"\xff\xfb\x90\x00" + (b"\x00" * 413)
    return frame * frame_count


def _make_html_unit(article_id: str, publisher: str, url: str, text: str):
    block = SourceBlock(
        block_id="b1",
        kind="paragraph",
        text=text,
        source_locator=SourceLocator("html", {"selector": "p:nth-of-type(1)"}),
    )
    pub = DateEvidence(
        "publisher_publication", "known", "2026-10-06", "meta:date", "day", "", publisher, (), ""
    )
    checks = tuple(
        CompletionCheck(cid, "passed", f"ref:{cid}:ok")
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    return build_source_unit(
        article_id=article_id,
        source_kind="publisher_article",
        unit_scope="single_html_article",
        publication=PublicationProvenance(publisher, url, (pub,)),
        acquisition=AcquisitionRecipe(
            mode="controlled_http",
            client="controlled-http-fixture",
            configuration_revision="cfg-v1",
            raw_representation_sha256=_sha(f"raw:{article_id}"),
            decoding="utf-8",
            safe_header_evidence="content-type=text/html",
            extraction_policy_revision="extract-v1",
            members=(),
        ),
        completion=CompletionEvidence(
            decision_id=f"dec-{article_id}",
            profile_revision="profile-v1",
            confirmed_complete=True,
            represented_body_sha256=_sha(text),
            declared_scope="single_html_article",
            required_member_ids=(),
            observed_member_ids=(),
            checks=checks,
        ),
        blocks=(block,),
    )


def _passing_t57_receipt() -> T57EvaluationReceipt:
    from dataclasses import asdict
    import json

    outcomes = tuple(
        T57CaseOutcome(
            case_id=f"t57-{cat}",
            category=cat,
            expected_valid=(cat == "supported"),
            actual_valid=(cat == "supported"),
            expected_verdict=("supported" if cat == "supported" else "insufficient"),
            actual_verdict=("supported" if cat == "supported" else "insufficient"),
            matched=True,
            disposition_kind=("true_accept" if cat == "supported" else "true_reject"),
        )
        for cat in sorted(T57_CATEGORIES)
    )
    core = {
        "schema_version": 1,
        "evaluation_id": "eval-tp21-fixture",
        "is_human_frozen_gold": True,
        "total_cases": len(outcomes),
        "matched_cases": len(outcomes),
        "false_accepts": 0,
        "false_rejections": 0,
        "abstentions": 0,
        "verdict_mismatches": 0,
        "all_required_categories_covered": True,
        "all_cases_matched": True,
        "adoption_eligible": True,
        "outcomes": [asdict(o) for o in outcomes],
        "blocking_reasons": [],
    }
    digest = hashlib.sha256(
        json.dumps(core, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    return T57EvaluationReceipt(
        schema_version=1,
        evaluation_id="eval-tp21-fixture",
        is_human_frozen_gold=True,
        total_cases=len(outcomes),
        matched_cases=len(outcomes),
        false_accepts=0,
        false_rejections=0,
        abstentions=0,
        all_required_categories_covered=True,
        all_cases_matched=True,
        adoption_eligible=True,
        outcomes=outcomes,
        blocking_reasons=(),
        receipt_digest=digest,
        verdict_mismatches=0,
    )


def _cite(unit, quoted: str) -> CitationRef:
    passage = unit.passages[0]
    start = passage.text.index(quoted)
    return CitationRef(
        article_id=unit.article_id,
        version_id=unit.version_id,
        passage_id=passage.passage_id,
        start=start,
        end=start + len(quoted),
        quoted_span=quoted,
    )


def _verifier(ctx):
    spans = tuple(ref.quoted_span for ref in ctx.claim.citations)
    return AtomicVerificationResult(
        claim_id=ctx.claim.claim_id,
        verdict="supported",
        exact_evidence_spans=spans,
        reason="verified_in_saved_passage",
    )


def _build_validated_script(episode_id: str = "ep-204", voice_id: str = "en-US-JennyNeural"):
    u1 = _make_html_unit(
        "art-ai-1",
        "Acme Labs",
        "https://acme.example.com/kv-paging",
        "Acme Labs reduced KV-cache memory by 40% using quantized paging across inference nodes.",
    )
    u2 = _make_html_unit(
        "art-ai-2",
        "Beta Cloud",
        "https://beta.example.com/scheduler",
        "Beta Cloud introduced deterministic GPU batch scheduling for quantized paging clusters.",
    )
    u3 = _make_html_unit(
        "art-sec-1",
        "Sec Bulletin",
        "https://sec.example.com/token-fix",
        "Sec Bulletin documented a token-scope bypass patched in release 2.4.",
    )

    plan1 = NarrationStoryPlan(
        story_id="story-ai-1",
        primary_domain="ai",
        chapter_title="Quantized KV-Cache Paging and Scheduling",
        source_inputs=(
            NarrationSourceInput(u1, "ai", "Quantized KV-Cache Paging"),
            NarrationSourceInput(u2, "ai", "Deterministic GPU Batch Scheduling"),
        ),
        is_related_to_previous=False,
    )
    plan2 = NarrationStoryPlan(
        story_id="story-sec-1",
        primary_domain="sec",
        chapter_title="Token-Scope Bypass Patched",
        source_inputs=(
            NarrationSourceInput(u3, "sec", "Token-Scope Patch"),
        ),
        is_related_to_previous=False,
    )
    req = NarrationEpisodeRequest(
        episode_id=episode_id,
        presenter_name="Alex Rivera",
        voice_id=voice_id,
        story_plans=(plan1, plan2),
        words_per_minute=150,
    )

    c1_what = ClaimUnit(
        "c1-what",
        "Acme Labs cut KV-cache memory by 40% via quantized paging.",
        "fact",
        (_cite(u1, "reduced KV-cache memory by 40% using quantized paging"),),
        (),
        "Acme Labs",
    )
    c1_why = ClaimUnit(
        "c1-why",
        "Beta Cloud paired deterministic GPU batch scheduling with quantized paging clusters.",
        "fact",
        (_cite(u2, "deterministic GPU batch scheduling for quantized paging clusters"),),
        (),
        "Beta Cloud",
    )
    c1_take = ClaimUnit(
        "c1-take",
        "Cluster operators reduce memory overhead when combining paging and batch scheduling.",
        "interpretation",
        (
            _cite(u1, "reduced KV-cache memory by 40%"),
            _cite(u2, "deterministic GPU batch scheduling"),
        ),
        (),
        "Acme Labs",
    )
    c2_what = ClaimUnit(
        "c2-what",
        "Sec Bulletin reported a token-scope bypass fixed in release 2.4.",
        "fact",
        (_cite(u3, "token-scope bypass patched in release 2.4"),),
        (),
        "Sec Bulletin",
    )
    c2_why = ClaimUnit(
        "c2-why",
        "Unpatched token validation allows unintended scope access prior to release 2.4.",
        "fact",
        (_cite(u3, "token-scope bypass patched in release 2.4"),),
        (),
        "Sec Bulletin",
    )
    c2_take = ClaimUnit(
        "c2-take",
        "Teams running earlier versions should upgrade to release 2.4.",
        "fact",
        (_cite(u3, "patched in release 2.4"),),
        (),
        "Sec Bulletin",
    )

    draft = EpisodeNarrationDraft(
        presenter_name="Alex Rivera",
        voice_id=voice_id,
        stories=(
            NarrationStoryDraft(
                story_id="story-ai-1",
                chapter_title="Quantized KV-Cache Paging and Scheduling",
                segments=(
                    NarrationSegmentDraft(
                        segment_id="seg-01",
                        speaker_name="Alex Rivera",
                        spoken_text=(
                            "First in AI, Acme Labs cut KV-cache memory by 40 percent using quantized paging."
                        ),
                        transition_mode="opening",
                        what_happened_claims=(c1_what,),
                        why_interesting_claims=(),
                        key_takeaway_claims=(),
                    ),
                    NarrationSegmentDraft(
                        segment_id="seg-02",
                        speaker_name="Alex Rivera",
                        spoken_text=(
                            "Beta Cloud added deterministic GPU batch scheduling for those quantized paging clusters."
                        ),
                        transition_mode="unrelated_neutral",
                        what_happened_claims=(),
                        why_interesting_claims=(c1_why,),
                        key_takeaway_claims=(c1_take,),
                    ),
                ),
            ),
            NarrationStoryDraft(
                story_id="story-sec-1",
                chapter_title="Token-Scope Bypass Patched",
                segments=(
                    NarrationSegmentDraft(
                        segment_id="seg-03",
                        speaker_name="Alex Rivera",
                        spoken_text=(
                            "Turning to security, Sec Bulletin documented a token-scope bypass patched in release 2.4."
                        ),
                        transition_mode="unrelated_neutral",
                        what_happened_claims=(c2_what,),
                        why_interesting_claims=(c2_why,),
                        key_takeaway_claims=(c2_take,),
                    ),
                ),
            ),
        ),
    )
    res = generate_episode_narration(
        req,
        lambda _r: draft,
        _verifier,
        generator_id="test-narrator-v1",
        validator_id="test-validator-v1",
        t57_receipt=_passing_t57_receipt(),
        require_human_frozen_t57=True,
    )
    assert res.status == "available", f"Expected ValidatedEpisodeScript, got {res}"
    return res


def _approved_pin_receipt() -> TTSPinEvaluationReceipt:
    wheel_sha = "a" * 64
    return evaluate_tts_pin(
        evaluation_id="tts-eval-730",
        package_name="edge-tts",
        package_version="7.3.0",
        wheel_sha256=wheel_sha,
        license_spdx="LGPL-3.0",
        isolated_probe_passed=True,
        probe_evidence_ref="probe-isolated-2026-12-07",
        expected_package_name="edge-tts",
        expected_package_version="7.3.0",
        expected_wheel_sha256=wheel_sha,
        is_synthetic_fixture=False,
    )


class TestTP21MeasuredAudio(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in (
            "google.genai.Client",
            "edge_tts.Communicate",
            "src.tts_engine.generate_segment_audio",
            "src.tts_engine.asyncio.create_subprocess_exec",
            "src.grounded_chat.call_gemini_llm",
            "src.ingestion.ingest_all_domains",
            "httpx.AsyncHTTPTransport.handle_async_request",
            "aiohttp.ClientSession._request",
        ):
            guard = patch(target, side_effect=AssertionError(f"Unexpected live call: {target}"))
            guard.start()
            self.addCleanup(guard.stop)

    async def test_tts_pin_gate_fails_closed_on_unpinned_synthetic_or_mismatched(self):
        wheel_sha = "a" * 64
        ok_receipt = _approved_pin_receipt()
        self.assertTrue(ok_receipt.adoption_eligible)
        self.assertEqual(ok_receipt.blocking_reasons, ())

        bad_cases = [
            # Unpinned specifier from requirements.txt (>=6.1.10)
            evaluate_tts_pin(
                evaluation_id="e1",
                package_name="edge-tts",
                package_version=">=6.1.10",
                wheel_sha256=wheel_sha,
                license_spdx="LGPL-3.0",
                isolated_probe_passed=True,
                probe_evidence_ref="probe-1",
                expected_package_name="edge-tts",
                expected_package_version="7.3.0",
                expected_wheel_sha256=wheel_sha,
            ),
            # Synthetic fixture cannot certify adoption
            evaluate_tts_pin(
                evaluation_id="e2",
                package_name="edge-tts",
                package_version="7.3.0",
                wheel_sha256=wheel_sha,
                license_spdx="LGPL-3.0",
                isolated_probe_passed=True,
                probe_evidence_ref="probe-2",
                expected_package_name="edge-tts",
                expected_package_version="7.3.0",
                expected_wheel_sha256=wheel_sha,
                is_synthetic_fixture=True,
            ),
            # Missing expected lock (unapproved candidate 7.2.8)
            evaluate_tts_pin(
                evaluation_id="e3",
                package_name="edge-tts",
                package_version="7.2.8",
                wheel_sha256=wheel_sha,
                license_spdx="LGPL-3.0",
                isolated_probe_passed=True,
                probe_evidence_ref="probe-3",
            ),
            # Wheel hash mismatch
            evaluate_tts_pin(
                evaluation_id="e4",
                package_name="edge-tts",
                package_version="7.3.0",
                wheel_sha256="b" * 64,
                license_spdx="LGPL-3.0",
                isolated_probe_passed=True,
                probe_evidence_ref="probe-4",
                expected_package_name="edge-tts",
                expected_package_version="7.3.0",
                expected_wheel_sha256=wheel_sha,
            ),
            # Failed probe
            evaluate_tts_pin(
                evaluation_id="e5",
                package_name="edge-tts",
                package_version="7.3.0",
                wheel_sha256=wheel_sha,
                license_spdx="LGPL-3.0",
                isolated_probe_passed=False,
                probe_evidence_ref="probe-5",
                expected_package_name="edge-tts",
                expected_package_version="7.3.0",
                expected_wheel_sha256=wheel_sha,
            ),
            # Unapproved license
            evaluate_tts_pin(
                evaluation_id="e6",
                package_name="edge-tts",
                package_version="7.3.0",
                wheel_sha256=wheel_sha,
                license_spdx="Proprietary",
                isolated_probe_passed=True,
                probe_evidence_ref="probe-6",
                expected_package_name="edge-tts",
                expected_package_version="7.3.0",
                expected_wheel_sha256=wheel_sha,
            ),
            # Non-bool probe flag (strict guard)
            evaluate_tts_pin(
                evaluation_id="e7",
                package_name="edge-tts",
                package_version="7.3.0",
                wheel_sha256=wheel_sha,
                license_spdx="LGPL-3.0",
                isolated_probe_passed=1,
                probe_evidence_ref="probe-7",
                expected_package_name="edge-tts",
                expected_package_version="7.3.0",
                expected_wheel_sha256=wheel_sha,
            ),
        ]

        script = _build_validated_script()
        for idx, receipt in enumerate(bad_cases):
            with self.subTest(case=idx):
                self.assertFalse(receipt.adoption_eligible)
                self.assertTrue(any(r.startswith("tts_pin_unready") for r in receipt.blocking_reasons))
                with tempfile.TemporaryDirectory() as root:
                    store = StateStore.create(Path(root) / "store")
                    try:
                        outcome = await render_episode_main_audio(
                            script,
                            tts_pin_receipt=receipt,
                            state_store=store,
                        )
                        self.assertEqual(outcome.stage_outcome, "not_attempted")
                        self.assertFalse(outcome.audio_available)
                        self.assertEqual(outcome.failure_category, "tts_pin_unready")
                        self.assertTrue(outcome.preserve_script_and_evidence)
                        self.assertIsNone(outcome.artifact)
                    finally:
                        store.close()

        # Tampered receipt digest must also fail closed even if adoption_eligible=True
        forged = replace(ok_receipt, receipt_digest="c" * 64)
        with tempfile.TemporaryDirectory() as root:
            store = StateStore.create(Path(root) / "store")
            try:
                outcome = await render_episode_main_audio(
                    script,
                    tts_pin_receipt=forged,
                    state_store=store,
                )
                self.assertEqual(outcome.stage_outcome, "not_attempted")
                self.assertEqual(outcome.failure_category, "tts_pin_unready")
            finally:
                store.close()

    def test_verify_decoded_audio_bytes_rejects_corrupt_and_accepts_short_valid_mp3(self):
        # Short valid MP3 (< 1000 bytes: 2 frames = 834 bytes) must succeed via real mutagen decoding
        short_valid = _make_mp3_bytes(2)
        self.assertLess(len(short_valid), 1000)
        ver_short = verify_decoded_audio_bytes(short_valid)
        self.assertTrue(ver_short.valid)
        self.assertEqual(ver_short.byte_length, len(short_valid))
        self.assertGreater(ver_short.duration_seconds, 0.0)

        # Corrupt garbage > 1000 bytes must FAIL (never accept size > 1000 alone)
        corrupt_large = b"NOT_AN_MP3_STREAM" * 200
        self.assertGreater(len(corrupt_large), 1000)
        ver_corrupt = verify_decoded_audio_bytes(corrupt_large)
        self.assertFalse(ver_corrupt.valid)
        self.assertEqual(ver_corrupt.failure_category, "decode_concat")

        # Empty, non-bytes, digest/length mismatch, and non-finite/bool decoder outputs fail
        self.assertFalse(verify_decoded_audio_bytes(b"").valid)
        self.assertFalse(verify_decoded_audio_bytes("bytes").valid)
        self.assertFalse(verify_decoded_audio_bytes(short_valid, expected_sha256="0" * 64).valid)
        self.assertFalse(verify_decoded_audio_bytes(short_valid, expected_byte_length=999).valid)
        for bad_dur in (0.0, -1.0, math.nan, math.inf, True, None):
            self.assertFalse(
                verify_decoded_audio_bytes(short_valid, audio_decoder=lambda _b, d=bad_dur: d).valid
            )

    async def test_render_measured_audio_persists_immutable_artifact_and_binds_publication(self):
        script = _build_validated_script(episode_id="ep-204")
        pin = _approved_pin_receipt()
        seg_bytes = _make_mp3_bytes(40)  # ~1.0425 s each

        async def fake_render(_text: str, voice: str, out_path: str):
            self.assertEqual(voice, "en-US-JennyNeural")
            Path(out_path).write_bytes(seg_bytes)

        async def fake_concat(seg_paths: list[str], out_path: str, _deadline: float):
            combined = b"".join(Path(p).read_bytes() for p in seg_paths)
            Path(out_path).write_bytes(combined)

        with tempfile.TemporaryDirectory() as root:
            store = StateStore.create(Path(root) / "store")
            try:
                outcome = await render_episode_main_audio(
                    script,
                    tts_pin_receipt=pin,
                    state_store=store,
                    version_tag="v1",
                    segment_renderer=fake_render,
                    audio_concatenator=fake_concat,
                )
                self.assertEqual(outcome.stage_outcome, "artifact_validated")
                self.assertTrue(outcome.audio_available)
                self.assertIsNone(outcome.failure_category)
                self.assertEqual(outcome.segment_count_attempted, 3)
                self.assertEqual(outcome.segment_count_rendered, 3)
                self.assertIsNotNone(outcome.artifact)
                assert outcome.artifact is not None

                art = outcome.artifact
                self.assertEqual(art.artifact_id, "main-audio:ep-204:v1")
                self.assertEqual(art.artifact_kind, "main_audio")
                self.assertEqual(art.recipe.presenter_name, "Alex Rivera")
                self.assertEqual(art.recipe.voice_id, "en-US-JennyNeural")
                self.assertEqual(art.recipe.tts_pin_digest, pin.receipt_digest)
                self.assertEqual(art.recipe.script_digest, script.script_digest)
                self.assertEqual(art.recipe.narration_recipe_digest, script.recipe.recipe_digest)
                self.assertEqual(art.recipe.bound_unit_versions, script.recipe.bound_unit_versions)

                # Measured chapter cues aligned to story 1 (seg 0 -> 0.0) and story 2 (seg 2 -> ~2.085s)
                assert outcome.cue_contract is not None
                self.assertEqual(outcome.cue_contract.status, "measured_aligned")
                self.assertTrue(outcome.cue_contract.seeks_enabled)
                cues = outcome.cue_contract.chapters
                self.assertEqual(cues[0].measured_start_seconds, 0.0)
                self.assertGreater(cues[1].measured_start_seconds, 1.5)
                self.assertLess(cues[1].measured_start_seconds, art.measured_duration_seconds)

                # Persisted in StateStore
                stored = store.read_artifact("main-audio:ep-204:v1")
                self.assertIsNotNone(stored)
                assert stored is not None
                stored_bytes, stored_meta = stored
                self.assertEqual(len(stored_bytes), art.byte_length)
                self.assertEqual(hashlib.sha256(stored_bytes).hexdigest(), art.content_sha256)
                self.assertEqual(stored_meta["audio_recipe"]["recipe_digest"], art.recipe.recipe_digest)
                self.assertEqual(stored_meta["cue_contract"]["status"], "measured_aligned")

                # E03 v2 publication binding succeeds
                binding = bind_episode_main_audio_publication(script, art, store)
                self.assertIsInstance(binding, V2AudioPublicationBinding)
                ok, err = validate_v2_audio_publication_binding(binding, script=script, state_store=store)
                self.assertTrue(ok, err)

                # Changing script voice invalidates binding
                alt_script = _build_validated_script(episode_id="ep-204", voice_id="en-US-AriaNeural")
                ok_alt, err_alt = validate_v2_audio_publication_binding(binding, script=alt_script, state_store=store)
                self.assertFalse(ok_alt)
                self.assertTrue(err_alt)

                # Tampering binding digest fails validation
                bad_binding = replace(binding, binding_digest="f" * 64)
                ok_bad, _ = validate_v2_audio_publication_binding(bad_binding, script=script, state_store=store)
                self.assertFalse(ok_bad)

                # Tampering blob bytes on disk fails publication binding verification
                blob_path = store.artifact_file("main-audio:ep-204:v1")
                original_blob = blob_path.read_bytes()
                try:
                    blob_path.write_bytes(b"corrupted" * 10)
                    ok_tamper, _ = validate_v2_audio_publication_binding(binding, script=script, state_store=store)
                    self.assertFalse(ok_tamper)
                finally:
                    blob_path.write_bytes(original_blob)

                # Re-rendering same (episode_id, version_tag) fails closed without overwriting
                dup_outcome = await render_episode_main_audio(
                    script,
                    tts_pin_receipt=pin,
                    state_store=store,
                    version_tag="v1",
                    segment_renderer=fake_render,
                    audio_concatenator=fake_concat,
                )
                self.assertEqual(dup_outcome.stage_outcome, "not_attempted")
                self.assertFalse(dup_outcome.audio_available)
                self.assertEqual(dup_outcome.failure_category, "persistence")
                self.assertTrue(dup_outcome.existing_artifact_preserved)
                self.assertEqual(store.read_artifact("main-audio:ep-204:v1")[0], stored_bytes)

                # Wrong artifact kind in StateStore cannot bind as main_audio
                from src.audio_contracts import (
                    compute_versioned_main_audio_digest,
                    main_audio_metadata_to_dict,
                )
                wk_recipe = replace(art.recipe, version_tag="wrongkind", recipe_digest="")
                wk_recipe = replace(wk_recipe, recipe_digest=compute_audio_artifact_recipe_digest(wk_recipe))
                wk_art = replace(
                    art,
                    artifact_id="main-audio:ep-204:wrongkind",
                    version_tag="wrongkind",
                    recipe=wk_recipe,
                    cue_contract=art.cue_contract,
                    artifact_digest="",
                )
                wk_art = replace(wk_art, artifact_digest=compute_versioned_main_audio_digest(wk_art))
                store.put_artifact(
                    "main-audio:ep-204:wrongkind",
                    "evidence",
                    stored_bytes,
                    main_audio_metadata_to_dict(wk_art),
                )
                with self.assertRaisesRegex(ValueError, "stored_artifact_kind_not_main_audio"):
                    bind_episode_main_audio_publication(script, wk_art, store)
            finally:
                store.close()

    async def test_concat_mp3_uses_run_lock_pass_fds_and_no_binary_copy_fallback(self):
        script = _build_validated_script(episode_id="ep-205")
        pin = _approved_pin_receipt()
        seg_bytes = _make_mp3_bytes(30)
        observed_pass_fds = []

        async def fake_render(_text: str, _voice: str, out_path: str):
            Path(out_path).write_bytes(seg_bytes)

        class _FakeProc:
            def __init__(self, returncode: int):
                self.returncode = returncode

            async def communicate(self):
                return b"", b""

            def kill(self):
                pass

            async def wait(self):
                return self.returncode

        async def fake_exec_ok(*cmd, cwd=None, pass_fds=(), **_kwargs):
            observed_pass_fds.append(tuple(pass_fds))
            self.assertEqual(cmd[0], "ffmpeg")
            self.assertIn("-safe", cmd)
            self.assertEqual(cmd[cmd.index("-safe") + 1], "1")
            out_name = cmd[-1]
            assert cwd is not None
            # Write valid MP3 output in staging
            Path(cwd, out_name).write_bytes(seg_bytes * 3)
            return _FakeProc(0)

        with tempfile.TemporaryDirectory() as root:
            store = StateStore.create(Path(root) / "store")
            lock_file = tempfile.TemporaryFile()
            try:
                with patch.dict(os.environ, {"TECHPULSE_RUN_LOCK_FD": str(lock_file.fileno())}), patch(
                    "src.tts_engine.asyncio.create_subprocess_exec", side_effect=fake_exec_ok
                ):
                    outcome = await render_episode_main_audio(
                        script,
                        tts_pin_receipt=pin,
                        state_store=store,
                        version_tag="v1",
                        segment_renderer=fake_render,
                    )
                self.assertEqual(outcome.stage_outcome, "artifact_validated")
                self.assertTrue(outcome.audio_available)
                self.assertEqual(observed_pass_fds, [(lock_file.fileno(),)])

                # When ffmpeg fails (returncode=1), _concat_mp3 must NOT binary-copy fallback
                async def fake_exec_fail(*_cmd, **_kwargs):
                    return _FakeProc(1)

                with patch.dict(os.environ, {"TECHPULSE_RUN_LOCK_FD": str(lock_file.fileno())}), patch(
                    "src.tts_engine.asyncio.create_subprocess_exec", side_effect=fake_exec_fail
                ):
                    fail_outcome = await render_episode_main_audio(
                        script,
                        tts_pin_receipt=pin,
                        state_store=store,
                        version_tag="v2",
                        segment_renderer=fake_render,
                    )
                self.assertEqual(fail_outcome.stage_outcome, "call_returned")
                self.assertFalse(fail_outcome.audio_available)
                self.assertEqual(fail_outcome.failure_category, "decode_concat")
                self.assertIsNone(store.read_artifact("main-audio:ep-205:v2"))
            finally:
                lock_file.close()
                store.close()

    async def test_plain_audio_only_fallback_on_drift_transcript_cues_or_wrong_onsets(self):
        script = _build_validated_script(episode_id="ep-206")
        pin = _approved_pin_receipt()
        seg_bytes = _make_mp3_bytes(40)  # ~1.0425 s

        async def fake_render(_text: str, _voice: str, out_path: str):
            Path(out_path).write_bytes(seg_bytes)

        async def fake_concat_same(_seg_paths: list[str], out_path: str, _deadline: float):
            Path(out_path).write_bytes(seg_bytes * 3)

        async def fake_concat_drifted(_seg_paths: list[str], out_path: str, _deadline: float):
            # 200 frames (~5.21s) vs 120 frames (~3.13s) -> > 5% and > 1.5s drift
            Path(out_path).write_bytes(_make_mp3_bytes(200))

        with tempfile.TemporaryDirectory() as root:
            store = StateStore.create(Path(root) / "store")
            try:
                # 1. Source transcript cues must be rejected for chapter seeking -> plain_audio_only
                res_transcript = await render_episode_main_audio(
                    script,
                    tts_pin_receipt=pin,
                    state_store=store,
                    version_tag="v-tx",
                    segment_renderer=fake_render,
                    audio_concatenator=fake_concat_same,
                    is_source_transcript_cue=True,
                )
                self.assertEqual(res_transcript.stage_outcome, "artifact_validated")
                self.assertTrue(res_transcript.audio_available)
                assert res_transcript.cue_contract is not None
                self.assertEqual(res_transcript.cue_contract.status, "plain_audio_only")
                self.assertFalse(res_transcript.cue_contract.seeks_enabled)
                self.assertTrue(all(ch.measured_start_seconds is None for ch in res_transcript.cue_contract.chapters))
                # Plain usable audio can still bind publication with seeks_enabled=False
                assert res_transcript.artifact is not None
                binding = bind_episode_main_audio_publication(script, res_transcript.artifact, store)
                self.assertEqual(binding.cue_status, "plain_audio_only")
                self.assertFalse(binding.seeks_enabled)
                self.assertTrue(validate_v2_audio_publication_binding(binding, script=script, state_store=store)[0])

                # 2. Concat duration drift -> plain_audio_only
                res_drift = await render_episode_main_audio(
                    script,
                    tts_pin_receipt=pin,
                    state_store=store,
                    version_tag="v-drift",
                    segment_renderer=fake_render,
                    audio_concatenator=fake_concat_drifted,
                )
                self.assertTrue(res_drift.audio_available)
                assert res_drift.cue_contract is not None
                self.assertEqual(res_drift.cue_contract.status, "plain_audio_only")
                self.assertFalse(res_drift.cue_contract.seeks_enabled)

                # 3. Deliberately wrong chapter_onsets_override -> plain_audio_only (no invented seeks)
                res_wrong = await render_episode_main_audio(
                    script,
                    tts_pin_receipt=pin,
                    state_store=store,
                    version_tag="v-wrong",
                    segment_renderer=fake_render,
                    audio_concatenator=fake_concat_same,
                    chapter_onsets_override={"story-ai-1": 2.5, "story-sec-1": 2.9},
                )
                self.assertTrue(res_wrong.audio_available)
                assert res_wrong.cue_contract is not None
                self.assertEqual(res_wrong.cue_contract.status, "plain_audio_only")
                self.assertFalse(res_wrong.cue_contract.seeks_enabled)
            finally:
                store.close()

    async def test_failure_categories_and_safe_no_crash_guards(self):
        script = _build_validated_script(episode_id="ep-207")
        pin = _approved_pin_receipt()
        seg_bytes = _make_mp3_bytes(30)

        class _WSHandshake403(Exception):
            status = 403

        class _Provider429(Exception):
            status = 429

        async def ok_render(_text: str, _voice: str, out_path: str):
            Path(out_path).write_bytes(seg_bytes)

        async def ok_concat(_paths: list[str], out_path: str, _deadline: float):
            Path(out_path).write_bytes(seg_bytes * 3)

        with tempfile.TemporaryDirectory() as root:
            store = StateStore.create(Path(root) / "store")
            try:
                cases = [
                    ("handshake_403", _WSHandshake403("WSServerHandshakeError 403"), "attempted", "provider_handshake"),
                    ("transport", ConnectionResetError("socket reset"), "attempted", "provider_transport"),
                    ("rejection_429", _Provider429("rate limit"), "attempted", "provider_rejection"),
                    ("timeout", TimeoutError("timed out"), "attempted", "timeout_budget"),
                    ("generic_render", RuntimeError("boom"), "attempted", "segment_render"),
                ]
                for idx, (label, exc, expected_stage, expected_cat) in enumerate(cases):
                    async def failing_render(_text, _voice, _path, e=exc):
                        raise e

                    out = await render_episode_main_audio(
                        script,
                        tts_pin_receipt=pin,
                        state_store=store,
                        version_tag=f"v-{label}-{idx}",
                        segment_renderer=failing_render,
                    )
                    self.assertEqual(out.stage_outcome, expected_stage)
                    self.assertFalse(out.audio_available)
                    self.assertEqual(out.failure_category, expected_cat)
                    self.assertTrue(out.preserve_script_and_evidence)
                    self.assertIn(out.stage_outcome, TTS_STAGE_OUTCOMES)
                    self.assertIn(out.failure_category, AUDIO_FAILURE_CATEGORIES)

                # Renderer returns empty/corrupt bytes -> call_returned + decode_concat
                async def corrupt_render(_text: str, _voice: str, out_path: str):
                    Path(out_path).write_bytes(b"corrupt" * 300)

                out_corrupt = await render_episode_main_audio(
                    script,
                    tts_pin_receipt=pin,
                    state_store=store,
                    version_tag="v-corrupt",
                    segment_renderer=corrupt_render,
                )
                self.assertEqual(out_corrupt.stage_outcome, "call_returned")
                self.assertEqual(out_corrupt.failure_category, "decode_concat")

                # StateStore persistence failure -> call_returned + persistence
                with patch.object(store, "put_artifact", side_effect=sqlite3.IntegrityError("locked")):
                    out_persist = await render_episode_main_audio(
                        script,
                        tts_pin_receipt=pin,
                        state_store=store,
                        version_tag="v-persist-err",
                        segment_renderer=ok_render,
                        audio_concatenator=ok_concat,
                    )
                self.assertEqual(out_persist.stage_outcome, "call_returned")
                self.assertEqual(out_persist.failure_category, "persistence")

                # Invalid inputs must never raise unhandled TypeError/AttributeError
                for bad_script in (None, 123, {"episode_id": "ep-x"}, replace(script, script_digest="0" * 64)):
                    out_bad = await render_episode_main_audio(
                        bad_script,
                        tts_pin_receipt=pin,
                        state_store=store,
                    )
                    self.assertIsInstance(out_bad, MainAudioRenderOutcome)
                    self.assertEqual(out_bad.stage_outcome, "not_attempted")
                    self.assertFalse(out_bad.audio_available)
            finally:
                store.close()

    def test_negative_regression_legacy_audio_paths_rejected_and_v1_symbols_preserved(self):
        legacy_inputs = [
            ("domain_audio_retired", "article-ai.mp3"),
            ("domain_audio_retired", "ep-198-ai.mp3"),
            ("domain_audio_retired", "generate_all_domain_audios"),
            ("domain_audio_retired", {"domain_audio": {"ai": "/audio/ep-198-ai.mp3"}}),
            ("dual_host_retired", {"voice_map": VOICE_MAP}),
            ("dual_host_retired", {"hosts": "Host A & Host B"}),
            ("dual_host_retired", {"script_segments": [{"speaker": "Host A", "text": "Hi"}]}),
            ("seed_replacement_retired", "seed_data/audio/ep-198.mp3"),
            ("seed_replacement_retired", {"seed_path": "seed_data/audio/ep-198.mp3"}),
        ]
        for expected_cat, payload in legacy_inputs:
            ok, reason = reject_legacy_audio_path(payload)
            self.assertFalse(ok, f"Expected legacy payload to fail: {payload!r}")
            self.assertEqual(reason, expected_cat)

        # Valid v2 single-presenter payload passes negative-regression guard
        script = _build_validated_script()
        self.assertEqual(reject_legacy_audio_path(script), (True, ""))
        self.assertEqual(reject_legacy_audio_path("main-audio:ep-204:v1"), (True, ""))

        # Legacy v1 symbols remain intact for existing v1 readers/tests
        for sym in (
            "VOICE_MAP",
            "DOMAIN_VOICE_MAP",
            "generate_episode_podcast_audio",
            "generate_all_domain_audios",
            "generate_domain_standalone_audio",
            "generate_story_audio_bundle",
        ):
            self.assertTrue(hasattr(tts_engine, sym))


if __name__ == "__main__":
    unittest.main(verbosity=2)
