"""TP32 + TP41 unified H01-H18 cross-component source integration replay (offline).

Replays normal and adverse producer-consumer handoffs across all 18 Design H
contracts (H01-H18), including:
- TP42 exact (episode_id, article_id, version_id, passage_id) cross-consumer
  join across selection, briefings, practice, chapters, audio, chat, and ZIP export
- H18 simulated #198-203 crash, partial restoration, text-only-until-commit,
  and non-destructive reconciliation/rollback
- H12 no-call health polling and stage isolation

Uses injected PublicationStages, fake provider/TTS/HTTP stubs, and zero live
network, LLM, or TTS calls.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import zipfile

import httpx

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for _entry in (str(ROOT), str(TESTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")
os.environ.setdefault("GEMINI_API_KEY", "")
os.environ.setdefault("API_SECRET_KEY", "")

import src.main as app_main  # noqa: E402
from src import ingestion, operations, tts_engine  # noqa: E402
from src.acquisition import readiness  # noqa: E402
from src.acquisition.html import extract_html  # noqa: E402
from src.acquisition.http import FetchFailure, FetchResult, fetch_publisher  # noqa: E402
from src.acquisition.publication import assess_publication  # noqa: E402
from src.acquisition.tldr import discover_from_fixtures, discover_live  # noqa: E402
from src.acquisition.types import prepare_complete_unit  # noqa: E402
from src.article_export import ArticleExportError, prepare_episode_export  # noqa: E402
from src.audio_contracts import (  # noqa: E402
    NARRATION_SCHEMA_VERSION,
    AudioArtifactRecipe,
    CueAlignmentContract,
    StoryChapterBinding,
    TTSPinEvaluationReceipt,
    VersionedMainAudioArtifact,
    compute_audio_artifact_recipe_digest,
    compute_cue_alignment_digest,
    compute_tts_pin_receipt_digest,
    compute_versioned_main_audio_digest,
    main_audio_artifact_id,
    main_audio_metadata_to_dict,
)
from src.auth import (  # noqa: E402
    AdminAuthService,
    compute_totp,
    totp_step_for_time,
)
from src.chat import (  # noqa: E402
    ADAPTER_REVISIONS,
    ChatAttemptRecord,
    ChatTurn,
    build_chat_answer_validator,
    build_grounded_chat_request,
    evaluate_model_admission,
    plan_provider_call,
    read_chat_conversation,
    retry_chat_attempt,
    run_chat_attempt,
    stop_chat_attempt,
)
from src.chat.provider_contracts import (  # noqa: E402
    AdmissionEvidence,
    ApprovalEvent,
    GateEvidence,
    ProviderPrice,
    RealArticleEvidence,
)
from src.content_availability import (  # noqa: E402
    build_source_health,
    empty_source_health,
    finish_stage_attempt,
    record_stage_outcome,
    sanitize_source_health,
    save_source_health,
)
from src.curation import (  # noqa: E402
    ArticleCurationAssessment,
    CandidateResourceEnvelope,
    ComparisonCache,
    EventDossier,
    HistorySnapshot,
    LocalCandidateBinding,
    PairComparisonResult,
    SemanticAssessmentCache,
    SemanticChunkAssessment,
    assess_whole_article,
    evaluate_novelty,
    prepare_curation_input,
    select_ranked_candidates,
)
from src.curation.eligibility import DiscoveryProvenance  # noqa: E402
from src.evidence_contracts import (  # noqa: E402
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
from src.evidence_store import EvidenceStore, EvidenceUnavailable  # noqa: E402
from src.generation import (  # noqa: E402
    SUPPORT_SCHEMA_VERSION,
    T57_CATEGORIES,
    AtomicVerificationContext,
    AtomicVerificationResult,
    BriefingDraft,
    BriefingSelectionInput,
    BriefingTakeawayDraft,
    CitationRef,
    ClaimUnit,
    EpisodeNarrationDraft,
    InterviewAngleDraft,
    NarrationEpisodeRequest,
    NarrationGenerationFailure,
    NarrationSegmentDraft,
    NarrationSourceInput,
    NarrationStoryDraft,
    NarrationStoryPlan,
    PracticalImplicationDraft,
    T57Case,
    build_practice_cards,
    evaluate_t57_cases,
    generate_domain_briefings,
    generate_episode_narration,
    reject_legacy_briefing_payload,
    validate_grounded_claims,
)
from src.lifecycle import LifecycleService, measure_storage  # noqa: E402
from src.operations import OperationEvent  # noqa: E402
from src.provider_keys import ResolvedProviderCredential  # noqa: E402
from src.publication_pipeline import (  # noqa: E402
    EPISODE_SCHEMA,
    AcquisitionResult,
    CurationResult,
    GenerationResult,
    PublicationStages,
    default_stages,
    run_publication,
)
from src.run_coordinator import (  # noqa: E402
    RunBusy,
    RunCoordinator,
    acquire_run_lock,
    capture_zone_rules,
    execute_coordinated_run,
    frozen_window,
    resolve_wall,
)
from src.settings import (  # noqa: E402
    DeploymentConfigError,
    SettingsIntegrityError,
    SettingsService,
    render_compose_model,
    validate_deployment_config,
)
from src.state_store import StateStore, StoreIntegrityError  # noqa: E402
from src.tts_engine import (  # noqa: E402
    evaluate_tts_pin,
    reject_legacy_audio_path,
    render_episode_main_audio,
    verify_decoded_audio_bytes,
)

from test_publication import date_rules as _base_date_rules  # noqa: E402
from test_source_readiness import FIXTURE as _READINESS_FIXTURE  # noqa: E402


HTML_CASES = json.loads((TESTS_DIR / "fixtures" / "html_extraction_cases.json").read_text())
MFA_KEY_HEX = "01" * 32
PROV_KEY_HEX = "02" * 32
PROV_KEY_NEXT_HEX = "03" * 32
BOOTSTRAP_TOKEN = "tp32-bootstrap-token-fixture"
ADMIN_PASS = "Correct-Horse-Battery-Staple-32!"
API_KEY = "tp32-integration-api-key"
GEMINI_FIXTURE_KEY = "AIzaSyTP32FixtureKey0123456789abcdef"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mp3_bytes(tag: str, frames: int = 30) -> bytes:
    """Build valid MP3 frames with a deterministic tag-specific SHA-256."""
    header = b"\xff\xfb\x90\x00"
    frame = header + (b"\x00" * 413)
    tail = header + tag.encode("ascii", errors="ignore")[:200].ljust(413, b"\x00")
    return frame * max(1, frames - 1) + tail


def _make_source_unit(
    article_id: str,
    title: str,
    publisher: str,
    source_url: str,
    claim_text: str,
    caveat_text: str = "Applies only to single-region benchmarks.",
    pub_raw: str = "2026-10-06",
):
    blocks = (
        SourceBlock(
            block_id="blk-0",
            kind="heading",
            text=title,
            source_locator=SourceLocator("html", {"selector": "article > h1"}),
        ),
        SourceBlock(
            block_id="blk-1",
            kind="paragraph",
            text=claim_text,
            source_locator=SourceLocator("html", {"selector": "article > p:nth-of-type(1)"}),
        ),
        SourceBlock(
            block_id="blk-2",
            kind="qualification",
            text=caveat_text,
            source_locator=SourceLocator("html", {"selector": "article > aside.caveat"}),
            relations=(BlockRelation(relation="qualifies", target_block_id="blk-1"),),
        ),
    )
    body = "\n".join(b.text for b in blocks)
    raw = (
        f"<html><body><article><h1>{title}</h1><p>{claim_text}</p>"
        f"<aside class='caveat'>{caveat_text}</aside></article></body></html>"
    ).encode("utf-8")
    body_sha = _sha(body)
    raw_sha = hashlib.sha256(raw).hexdigest()
    pub = PublicationProvenance(
        publisher=publisher,
        source_url=source_url,
        events=(
            DateEvidence(
                event_type="publisher_publication",
                status="known",
                raw_value=pub_raw,
                source_location="meta:published_time",
                precision="day" if len(pub_raw) == 10 else "instant",
                offset="" if len(pub_raw) == 10 else "+00:00",
                owner=publisher,
                conflicting_values=(),
                explanation="Observed publisher date metadata",
            ),
        ),
    )
    acq = AcquisitionRecipe(
        mode="controlled_http",
        client="controlled-http-html",
        configuration_revision="cfg-v1",
        raw_representation_sha256=raw_sha,
        decoding="utf-8",
        safe_header_evidence="content-type: text/html",
        extraction_policy_revision="pol-v1",
        members=(),
    )
    checks = tuple(
        CompletionCheck(c, "passed", "blk-1")
        for c in ("identity", "body_boundary", "continuation", "structure")
    )
    comp = CompletionEvidence(
        decision_id=f"comp-{article_id}",
        profile_revision="profile-3",
        confirmed_complete=True,
        represented_body_sha256=body_sha,
        declared_scope="full_article",
        required_member_ids=(),
        observed_member_ids=(),
        checks=checks,
    )
    unit = build_source_unit(
        article_id=article_id,
        source_kind="publisher_article",
        unit_scope="full_article",
        publication=pub,
        acquisition=acq,
        completion=comp,
        blocks=blocks,
    )
    return unit, raw


def _synthetic_registry(raw_bytes: bytes):
    profile = deepcopy(_READINESS_FIXTURE["profile"])
    profile["rights"]["evidence_sha256"] = _sha(_READINESS_FIXTURE["synthetic_rights_document"])
    profile["html_rules"] = deepcopy(HTML_CASES["rules"])
    profile["date_rule_revision"] = "date-v1"
    profile["date_rules"] = _base_date_rules()
    return {
        "schema_version": 1,
        "synthetic_test_only": True,
        "profiles": [
            {
                "profile": profile,
                "current_binding": deepcopy(_READINESS_FIXTURE["current_binding"]),
                "fixture_observation": deepcopy(_READINESS_FIXTURE["observation"]),
                "rights_document": _READINESS_FIXTURE["synthetic_rights_document"],
                "fixture_raw_text": _READINESS_FIXTURE["raw_fixture_text"],
                "fixture_body_text": _READINESS_FIXTURE["expected_complete_body"],
            }
        ],
    }


def _candidate_binding(adopted: bool = True) -> LocalCandidateBinding:
    return LocalCandidateBinding(
        schema_version=1,
        candidate_id="qwen3-1.7b-eval",
        model_id="Qwen/Qwen3-1.7B",
        pinned_revision="rev-20261028",
        artifact_sha256="a" * 64,
        license_spdx="Apache-2.0",
        license_reviewed=True,
        runtime_package="transformers",
        runtime_version="4.50.0",
        inference_mode="non_thinking_text_only",
        max_context_tokens=4096,
        reserved_overhead_tokens=512,
        resources=CandidateResourceEnvelope(
            max_ram_mb=2048,
            max_cpu_threads=2,
            max_seconds_per_unit=30,
            max_paid_usd=0,
        ),
        evaluation_status="pilot_verified" if adopted else "evaluation_only",
        production_adopted=adopted,
        paid_fallback_allowed=False,
    )


def _strict_claim_verifier(ctx: AtomicVerificationContext) -> AtomicVerificationResult:
    claim = ctx.claim
    cited_text = " ".join(b.text for b in ctx.cited_blocks)
    if "unsupported_claim" in claim.claim_text.lower():
        return AtomicVerificationResult(claim.claim_id, "insufficient", (), reason="unsupported")
    if "conflict_claim" in claim.claim_text.lower():
        return AtomicVerificationResult(claim.claim_id, "contradicted", (), reason="contradicted")
    if claim.publisher_attribution == "Wrong Publisher":
        return AtomicVerificationResult(
            claim.claim_id, "contradicted", (), attribution_conflict=True, reason="wrong_attribution"
        )
    cited_ids = {b.block_id for b in ctx.cited_blocks}
    adj_qual_ids = {b.block_id for b in getattr(ctx, "adjacent_qualification_blocks", ())}
    if adj_qual_ids and not claim.caveat_block_ids and not adj_qual_ids.issubset(cited_ids):
        return AtomicVerificationResult(
            claim.claim_id, "insufficient", (), lost_qualifications=tuple(sorted(adj_qual_ids)), reason="qualification_lost"
        )
    spans = tuple(ref.quoted_span for ref in claim.citations)
    if not spans or not all(s in cited_text for s in spans):
        return AtomicVerificationResult(claim.claim_id, "insufficient", (), reason="span_not_found")
    return AtomicVerificationResult(claim.claim_id, "supported", spans, reason="exact_span_match")


def _build_t57_receipt(unit_a, unit_b, *, human_frozen: bool = True):
    p_a0 = unit_a.passages[1]
    p_a_qual = unit_a.passages[2]
    p_b0 = unit_b.passages[1]
    cite_a = CitationRef(unit_a.article_id, unit_a.version_id, p_a0.passage_id, 0, len(p_a0.text), p_a0.text)
    cite_aq = CitationRef(unit_a.article_id, unit_a.version_id, p_a_qual.passage_id, 0, len(p_a_qual.text), p_a_qual.text)
    cite_b = CitationRef(unit_b.article_id, unit_b.version_id, p_b0.passage_id, 0, len(p_b0.text), p_b0.text)
    cases = []
    for idx, cat in enumerate(sorted(T57_CATEGORIES)):
        cid = f"t57-{idx}"
        if cat == "supported":
            c = ClaimUnit(cid, p_a0.text, "fact", (cite_a, cite_aq), ("blk-2",), unit_a.publication.publisher)
            unc = ClaimUnit(f"{cid}-unc", p_a_qual.text, "fact", (cite_aq,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, True, "supported", (unit_a,), (c,), (p_a0.text,), uncertainty_claims=(unc,)))
        elif cat == "unsupported":
            c = ClaimUnit(cid, "unsupported_claim without basis", "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), ("unsupported_claim without basis",)))
        elif cat == "wrongly_attributed":
            c = ClaimUnit(cid, p_a0.text, "fact", (cite_a, cite_aq), ("blk-2",), "Wrong Publisher")
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_a,), (c,), (p_a0.text,)))
        elif cat == "qualification_losing":
            c = ClaimUnit(cid, p_a0.text, "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), (p_a0.text,)))
        elif cat == "conflicting":
            c = ClaimUnit(cid, "conflict_claim contradicts source", "fact", (cite_b,), (), unit_b.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_b,), (c,), ("conflict_claim contradicts source",)))
        elif cat == "irrelevant_citation":
            bad = CitationRef(unit_a.article_id, unit_a.version_id, "missing:passage", 0, 4, "none")
            c = ClaimUnit(cid, p_a0.text, "fact", (bad,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), (p_a0.text,)))
        elif cat == "unstated_assumption":
            c = ClaimUnit(cid, "unsupported_claim assumption", "fact", (cite_a,), ("blk-2",), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), ("unsupported_claim assumption",)))
    receipt = evaluate_t57_cases("t57-tp32-gold", tuple(cases), _strict_claim_verifier, is_human_frozen_gold=human_frozen)
    return receipt


def _approved_tts_pin(*, synthetic: bool = False) -> TTSPinEvaluationReceipt:
    return evaluate_tts_pin(
        evaluation_id="tts-eval-tp32",
        package_name="edge-tts",
        package_version="7.3.0",
        wheel_sha256="b" * 64,
        license_spdx="LGPL-3.0-only",
        isolated_probe_passed=True,
        probe_evidence_ref="isolated-probe-20261217",
        is_synthetic_fixture=synthetic,
        expected_package_name="edge-tts",
        expected_package_version="7.3.0",
        expected_wheel_sha256="b" * 64,
    )


def _build_briefing_generator():
    def _gen(req):
        unit = req.unit
        main_p = next(p for p in unit.passages if p.block_id == "blk-1")
        qual_p = next(p for p in unit.passages if p.block_id == "blk-2")
        cite_main = CitationRef(unit.article_id, unit.version_id, main_p.passage_id, 0, len(main_p.text), main_p.text)
        cite_qual = CitationRef(unit.article_id, unit.version_id, qual_p.passage_id, 0, len(qual_p.text), qual_p.text)
        pub = unit.publication.publisher
        return BriefingDraft(
            summary_claim=ClaimUnit(
                f"{unit.article_id}-sum", main_p.text, "fact", (cite_main, cite_qual), ("blk-2",), pub
            ),
            takeaways=(
                BriefingTakeawayDraft(
                    claim=ClaimUnit(
                        f"{unit.article_id}-t1", main_p.text, "fact", (cite_main, cite_qual), ("blk-2",), pub
                    ),
                    attribution_label="publisher_claim",
                    caveats=(qual_p.text,),
                ),
            ),
            practical_implication=PracticalImplicationDraft(
                claim=ClaimUnit(
                    f"{unit.article_id}-pi", main_p.text, "fact", (cite_main, cite_qual), ("blk-2",), pub
                ),
                attribution_label="publisher_claim",
                caveats=(qual_p.text,),
            ),
            interview_angle=InterviewAngleDraft(
                question=f"How would you evaluate {req.article_title}?",
                talking_point_claims=(
                    ClaimUnit(
                        f"{unit.article_id}-ia1", main_p.text, "fact", (cite_main, cite_qual), ("blk-2",), pub
                    ),
                ),
                is_hypothetical=True,
                hypothetical_label="Hypothetical interview drill grounded in saved evidence.",
            ),
            uncertainty_claims=(
                ClaimUnit(f"{unit.article_id}-unc", qual_p.text, "fact", (cite_qual,), (), pub),
            ),
        )

    return _gen


def _build_narration_draft(request: NarrationEpisodeRequest) -> EpisodeNarrationDraft:
    stories = []
    for s_idx, plan in enumerate(request.story_plans):
        units = tuple(src.unit for src in plan.source_inputs)
        wh_claims = []
        wi_claims = []
        kt_claims = []
        unc_claims = []
        caveats = []
        parts = []
        for u in units:
            main_p = next(p for p in u.passages if p.block_id == "blk-1")
            qual_p = next(p for p in u.passages if p.block_id == "blk-2")
            cm = CitationRef(u.article_id, u.version_id, main_p.passage_id, 0, len(main_p.text), main_p.text)
            cq = CitationRef(u.article_id, u.version_id, qual_p.passage_id, 0, len(qual_p.text), qual_p.text)
            common = dict(
                claim_text=main_p.text,
                claim_type="fact",
                citations=(cm, cq),
                caveat_block_ids=("blk-2",),
                publisher_attribution=u.publication.publisher,
                cross_article_relation=len(units) > 1,
                target_article_ids=tuple(x.article_id for x in units),
            )
            wh_claims.append(ClaimUnit(claim_id=f"{plan.story_id}-{u.article_id}-wh", **common))
            wi_claims.append(ClaimUnit(claim_id=f"{plan.story_id}-{u.article_id}-wi", **common))
            kt_claims.append(ClaimUnit(claim_id=f"{plan.story_id}-{u.article_id}-kt", **common))
            unc_claims.append(
                ClaimUnit(
                    claim_id=f"{plan.story_id}-{u.article_id}-unc",
                    claim_text=qual_p.text,
                    claim_type="fact",
                    citations=(cq,),
                    caveat_block_ids=(),
                    publisher_attribution=u.publication.publisher,
                )
            )
            caveats.append(qual_p.text)
            parts.append(f"{u.publication.publisher} reports: {main_p.text} Note: {qual_p.text}")
        spoken = " ".join(parts)
        t_mode = "opening" if s_idx == 0 else ("related_supported" if len(units) > 1 else "unrelated_neutral")
        seg = NarrationSegmentDraft(
            segment_id=f"seg-{s_idx + 1}",
            speaker_name=request.presenter_name,
            spoken_text=spoken,
            transition_mode=t_mode,
            what_happened_claims=tuple(wh_claims),
            why_interesting_claims=tuple(wi_claims),
            key_takeaway_claims=tuple(kt_claims),
            caveats=tuple(caveats),
        )
        stories.append(
            NarrationStoryDraft(
                story_id=plan.story_id,
                chapter_title=plan.chapter_title,
                segments=(seg,),
                uncertainty_claims=tuple(unc_claims),
            )
        )
    return EpisodeNarrationDraft(
        presenter_name=request.presenter_name,
        voice_id=request.voice_id,
        stories=tuple(stories),
    )


def _sse_bytes(text: str, thought: str = "Plan response", model: str = "gemini-3.6-flash") -> bytes:
    chunks = [
        {"candidates": [{"content": {"role": "model", "parts": [{"text": thought, "thought": True, "thoughtSignature": "SIG-DROP"}]}}], "modelVersion": model},
        {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}], "modelVersion": model, "finishReason": "STOP"},
    ]
    chunks[1]["candidates"][0]["finishReason"] = "STOP"
    chunks[1]["usageMetadata"] = {"promptTokenCount": 400, "candidatesTokenCount": 30, "thoughtsTokenCount": 10}
    return b"".join(f"data: {json.dumps(c)}\r\n\r\n".encode("utf-8") for c in chunks)


class SourceIntegrationH01H18Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-tp32-h01-h18-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "episodes").mkdir()
        (self.root / "audio").mkdir()
        self.state_root = self.root / "state"
        with StateStore.create(self.state_root):
            pass
        # Guard all live network/LLM/TTS boundaries; ASGITransport and MockTransport do not call socket.create_connection.
        for target, side_effect in (
            ("socket.create_connection", AssertionError("Live socket connection forbidden")),
            ("httpx.AsyncHTTPTransport.handle_async_request", AssertionError("Live HTTP forbidden")),
            ("aiohttp.ClientSession._request", AssertionError("Live aiohttp forbidden")),
            ("google.genai.Client", AssertionError("Live Gemini SDK forbidden")),
            ("src.tts_engine.generate_segment_audio", AssertionError("Live Edge TTS forbidden")),
        ):
            p = patch(target, side_effect=side_effect)
            p.start()
            self.addCleanup(p.stop)

    def _app_patches(self, extra_env=None):
        env = {
            "API_SECRET_KEY": API_KEY,
            "HOST_URL": "https://app.example.test",
            "STORAGE_DIR": str(self.root),
            "PYTHON_DOTENV_DISABLED": "1",
            "GEMINI_API_KEY": "",
            "OPENROUTER_API_KEY": "",
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_HEX,
            "TECHPULSE_AUTH_SECURITY_ACCEPTED": "1",
        }
        if extra_env:
            env.update(extra_env)
        return (
            patch.dict(os.environ, env, clear=False),
            patch.object(app_main, "STORAGE_DIR", str(self.root)),
            patch.object(app_main, "EPISODES_DIR", str(self.root / "episodes")),
            patch.object(app_main, "AUDIO_DIR", str(self.root / "audio")),
            patch.object(app_main, "CONFIG_FILE", str(self.root / "config.json")),
        )

    async def _publish_end_to_end_episode(self):
        """Run H01-H09 pipeline in-process with injected stages and return context."""
        SettingsService(self.root).save(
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
        rules = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime(2026, 10, 8, 6, 0, tzinfo=timezone.utc), rules)
        unit_a, raw_a = _make_source_unit(
            "art-sec-1",
            "Zero-Trust Gateway Compaction",
            "Alder Security",
            "https://alder.example.test/zero-trust",
            "Gateway enforces mTLS token binding across all worker hops.",
            "Applies only to single-region benchmarks.",
            pub_raw="2026-10-06",
        )
        unit_b, raw_b = _make_source_unit(
            "art-ai-1",
            "Deterministic Claim Verifier",
            "Birch AI",
            "https://birch.example.test/claim-verifier",
            "Verifier inspects each atomic claim against exact saved passages.",
            "Requires human-frozen T57 gold before adoption.",
            pub_raw="2026-10-07",
        )
        t57 = _build_t57_receipt(unit_a, unit_b, human_frozen=True)
        tts_pin = _approved_tts_pin(synthetic=False)
        candidate_model = _candidate_binding(adopted=True)
        audit_calls = []

        with StateStore.open(self.state_root) as store:
            claim_ctx = {
                "trigger": "manual",
                "settings_revision": 1,
                "schedule_revision": 1,
                "timezone_id": rules.zone_id,
                "rule_sha256": rules.sha256,
                "rule_provider": rules.provider,
                "local_date": window.local_date.isoformat(),
                "lower_date": window.lower_date.isoformat(),
                "lower_utc": window.lower_utc.isoformat(),
                "started_utc": window.upper_utc.isoformat(),
            }
            store.claim_run(
                "run-h09-1",
                "nonce-h09-1",
                "boot-1",
                os.getpid(),
                "start-1",
                claim_ctx,
                intent_event=OperationEvent.build(
                    "run", "run-h09-1", "intent", {"run_id": "run-h09-1", "trigger": "manual"}, component="scheduler"
                ),
            )

        async def acquire_stage(ctx, store, diagnostics):
            raw_map = {unit_a.version_id: (unit_a, raw_a), unit_b.version_id: (unit_b, raw_b)}
            ev = EvidenceStore(store)
            for u, r in raw_map.values():
                verdict = SimpleNamespace(admitted=True, version_id=u.version_id, reason="ok")
                with patch("src.evidence_store.admit_source_unit", return_value=verdict):
                    ev.save(u, r)
            return AcquisitionResult("admitted", (unit_a.version_id, unit_b.version_id))

        async def curate_stage(ctx, store, version_ids):
            ev = EvidenceStore(store)
            units = [ev.read(vid) for vid in version_ids]
            ctx_win = ctx.window()
            ctx_rules = ctx.zone_rules(store)
            eligible = []
            assessments = []
            sem_cache = SemanticAssessmentCache()
            hist_cache = ComparisonCache()
            history = HistorySnapshot(history_revision="hist-v1", history_complete=True, dossiers=())
            domain_map = {"art-sec-1": "sec", "art-ai-1": "ai"}
            for u in units:
                dec = prepare_curation_input(
                    u, ctx_win, ctx_rules, candidate_model,
                    discovery=DiscoveryProvenance(edition="infosec" if u.article_id == "art-sec-1" else "ai"),
                )
                self.assertEqual(dec.status, "eligible", dec.reason)
                cin = dec.curation_input
                dom = domain_map[u.article_id]
                judgment = assess_whole_article(
                    cin,
                    lambda ci, ch, d=dom: SemanticChunkAssessment(
                        chunk_id=ch.chunk_id,
                        block_ids=ch.block_ids,
                        proposed_primary_domain=d,
                        secondary_tags=(),
                        usefulness_band="substantive_actionable",
                        supporting_passage_ids=ch.passage_ids,
                        caveat_block_ids=ch.caveat_block_ids,
                        rationale_basis="whole_article_main_purpose",
                        explanation="Substantive mechanism.",
                    ),
                    cache=sem_cache,
                )
                novelty = evaluate_novelty(
                    cin,
                    history,
                    lambda ci, ev_item, fb: PairComparisonResult(
                        target_id=ev_item.event_id,
                        target_kind="dossier",
                        verdict="distinct",
                        supporting_passage_ids=(),
                        absent_before_info="",
                        practical_effect="",
                        superficial_change_only=False,
                        needs_full_body=False,
                        used_full_body=False,
                        reason="distinct_event",
                    ),
                    cache=hist_cache,
                )
                assessments.append(
                    ArticleCurationAssessment(
                        schema_version=1,
                        article_id=u.article_id,
                        version_id=u.version_id,
                        semantic=judgment,
                        novelty=novelty,
                        eligible_for_ranking=True,
                        disposition="qualified",
                        reason="ok",
                    )
                )
                eligible.append(cin)
            receipt = select_ranked_candidates(assessments, eligible, candidate_model, max_per_primary=2)
            self.assertEqual(len(receipt.selected), 2)
            return CurationResult(
                "selected",
                tuple(s.version_id for s in receipt.selected),
                tuple(f"source-version:{s.version_id}" for s in receipt.selected),
            )

        async def generate_stage(ctx, store, request):
            ev = EvidenceStore(store)
            sel_units = [ev.read(vid) for vid in request.selected_version_ids]
            dom_for = {"art-sec-1": "sec", "art-ai-1": "ai"}
            title_for = {u.article_id: u.blocks[0].text for u in sel_units}
            briefings = generate_domain_briefings(
                request.episode_id,
                tuple(BriefingSelectionInput(unit=u, primary_domain=dom_for[u.article_id], article_title=title_for[u.article_id]) for u in sel_units),
                _build_briefing_generator(),
                _strict_claim_verifier,
                generator_id="gen-v1",
                validator_id="val-v1",
                t57_receipt=t57,
                require_human_frozen_t57=True,
            )
            practice = build_practice_cards(briefings.jobs)
            nar_req = NarrationEpisodeRequest(
                episode_id=request.episode_id,
                presenter_name="Avery Lin",
                voice_id="en-US-AriaNeural",
                story_plans=tuple(
                    NarrationStoryPlan(
                        story_id=f"story-{i + 1}",
                        primary_domain=dom_for[u.article_id],
                        chapter_title=f"{title_for[u.article_id]} Chapter",
                        source_inputs=(NarrationSourceInput(unit=u, primary_domain=dom_for[u.article_id], article_title=title_for[u.article_id]),),
                    )
                    for i, u in enumerate(sel_units)
                ),
            )
            script = generate_episode_narration(
                nar_req,
                _build_narration_draft,
                _strict_claim_verifier,
                generator_id="nar-gen-v1",
                validator_id="val-v1",
                t57_receipt=t57,
                require_human_frozen_t57=True,
            )
            self.assertNotIsInstance(script, NarrationGenerationFailure)
            seg_bytes = _mp3_bytes(request.episode_id, frames=20)
            final_bytes = _mp3_bytes(f"{request.episode_id}-final", frames=40)

            async def fake_render(_text, _voice, out_path):
                Path(out_path).write_bytes(seg_bytes)

            async def fake_concat(_paths, out_path, _deadline):
                Path(out_path).write_bytes(final_bytes)

            def fake_decode(data: bytes) -> float:
                return 20.0 if len(data) == len(final_bytes) else 10.0

            audio_out = await render_episode_main_audio(
                script,
                tts_pin_receipt=tts_pin,
                state_store=store,
                version_tag="v1",
                segment_renderer=fake_render,
                audio_concatenator=fake_concat,
                audio_decoder=fake_decode,
            )
            self.assertTrue(audio_out.audio_available, audio_out.failure_reason)
            audit_calls.append(request.episode_id)
            meta = {
                "title": "TechPulse Integrated Briefing",
                "summary": "Grounded single-presenter briefing.",
                "presenter": "Avery Lin",
                "briefing_batch": asdict(briefings),
                "practice_cards": [asdict(c) for c in practice],
                "narration_recipe": asdict(script.recipe),
                "cue_alignment": asdict(audio_out.cue_contract),
                "audio_artifact_recipe": asdict(audio_out.artifact.recipe),
            }
            return GenerationResult("ready", meta, audio_out.artifact.artifact_id)

        stages = PublicationStages(acquire_stage, curate_stage, generate_stage)
        outcome = await execute_coordinated_run(self.root, "run-h09-1", stages=stages)
        self.assertEqual((outcome.status, outcome.episode_id, outcome.audio_status), ("completed", "ep-143", "available"))
        return outcome.episode_id, unit_a, unit_b, t57, tts_pin

    # ------------------------------------------------------------------
    # H01: C11/C12 -> C01 (Settings/Auth -> Run coordination & windows)
    # ------------------------------------------------------------------
    async def test_h01_settings_auth_to_run_coordinator_normal_and_adverse(self):
        svc = SettingsService(self.root)
        # Adverse: unreadable/uninitialized settings blocks run without fallback
        with self.assertRaises(SettingsIntegrityError):
            svc.read()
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
        # Normal: gap/fold deterministic resolution (T16) + hot timezone switch (T63)
        ny_rules = capture_zone_rules("America/New_York")
        gap = resolve_wall(datetime(2026, 3, 8, 2, 30), ny_rules)
        self.assertEqual(gap.disposition, "gap")
        self.assertEqual(gap.instant.astimezone(ny_rules.zone()).hour, 3)
        fold = resolve_wall(datetime(2026, 11, 1, 1, 30), ny_rules)
        self.assertEqual(fold.disposition, "fold_first")
        self.assertEqual(fold.instant, datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc))

        # Host TZ cannot override committed settings timezone; active run keeps frozen context
        with patch.dict(os.environ, {"TZ": "Europe/London"}):
            rules_sg = capture_zone_rules("Asia/Singapore")
            win_sg = frozen_window(datetime(2026, 10, 8, 6, 0, tzinfo=timezone.utc), rules_sg)
            self.assertEqual(win_sg.timezone_id, "Asia/Singapore")
            self.assertEqual((win_sg.lower_date.isoformat(), win_sg.local_date.isoformat()), ("2026-10-02", "2026-10-08"))

        # Adverse: active run lock prevents duplicate simultaneous run (RunBusy)
        lease = acquire_run_lock(self.root)
        try:
            with self.assertRaises(RunBusy):
                acquire_run_lock(self.root)
        finally:
            lease.close()

        # Hot settings update to America/New_York applies to next revision without rewriting revision 1
        updated = svc.save(
            {
                "max_episodes_retained": 14,
                "cron_schedule": "0 8 * * *",
                "timezone_id": "America/New_York",
                "chat_provider": "gemini",
                "chat_model": "gemini-3.6-flash",
            },
            expected_revision=1,
        )
        self.assertEqual((updated["revision"], updated["config"]["timezone_id"]), (2, "America/New_York"))

    # ------------------------------------------------------------------
    # H02: C01 -> C02 (Frozen run -> 6-edition TLDR discovery)
    # ------------------------------------------------------------------
    async def test_h02_run_to_six_edition_discovery_normal_and_adverse(self):
        # Normal: all 6 approved editions yield discovery_only candidates, sponsors excluded
        fixtures = {
            ed: {
                "edition_id": ed,
                "issue_id": "2026-10-08",
                "issue_url": f"https://tldr.tech/{ed}/issues/2026-10-08",
                "links": [
                    {"url": f"https://pub.example.test/{ed}/story-1", "title": f"{ed} story", "placement": "editorial"},
                    {"url": f"https://sponsor.example.test/{ed}", "title": "Paid promo", "placement": "sponsor"},
                ],
            }
            for ed in ("ai", "infosec", "data", "devops", "it", "dev")
        }
        discovered = discover_from_fixtures(fixtures)
        self.assertEqual(discovered["status"], "fixture_only")
        self.assertEqual(len(discovered["candidates"]), 6)
        self.assertTrue(all(c["evidence_status"] == "discovery_only" and not c["sponsor"] for c in discovered["candidates"]))

        # Adverse: live discovery remains disabled when kill-switch set; deferred/unselected editions reject; valid_empty != parse_error
        with patch.dict(os.environ, {"TECHPULSE_TLDR_DISCOVERY": "disabled"}):
            live = await discover_live(client=None)
        self.assertEqual((live["status"], live["reason"]), ("disabled", "tldr_interface_and_discovery_use_unverified"))
        for bad_ed in ("tech", "fintech", "unknown_edition"):
            with self.assertRaises(ValueError):
                discover_from_fixtures({bad_ed: {"edition_id": bad_ed, "issue_id": "1", "issue_url": f"https://tldr.tech/{bad_ed}/issues/1", "links": []}})
        mixed = discover_from_fixtures({
            "ai": {"edition_id": "ai", "issue_id": "2026-10-08", "issue_url": "https://tldr.tech/ai/issues/2026-10-08", "links": []},
            "infosec": {"edition_id": "infosec", "issue_id": "2026-10-08", "issue_url": "https://tldr.tech/infosec/issues/2026-10-08", "links": None},
        })
        outcomes = {e["edition_id"]: e["outcome"] for e in mixed["editions"]}
        self.assertEqual((outcomes["ai"], outcomes["infosec"], outcomes["data"]), ("valid_empty", "parse_error", "not_checked"))

    # ------------------------------------------------------------------
    # H03 & H04: C02 -> C03 -> C04 (Controlled fetch -> HTML/Date -> EvidenceStore)
    # ------------------------------------------------------------------
    async def test_h03_h04_fetch_extraction_admission_to_evidence_store(self):
        raw_html = HTML_CASES["short_complete"].replace(
            "<div class='story-body'>",
            "<header><time data-event='publisher_publication' data-owner='alder.example' datetime='2026-10-06'></time></header><div class='story-body'>",
        ).encode("utf-8")
        reg = _synthetic_registry(raw_html)
        rules = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime(2026, 10, 8, 10, 0, tzinfo=timezone.utc), rules)

        # Normal H03: fetch_publisher returns one immutable FetchResult with safe headers via fake connector
        http_payload = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/html; charset=utf-8\r\n"
            + f"Content-Length: {len(raw_html)}\r\n".encode("ascii")
            + b"X-Internal-Secret: drop\r\n\r\n"
            + raw_html
        )

        class _FakeWriter:
            def write(self, _data):
                pass

            async def drain(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        async def fake_connector(_addr, _port, _host, _tls):
            reader = asyncio.StreamReader()
            reader.feed_data(http_payload)
            reader.feed_eof()
            return reader, _FakeWriter()

        with patch("src.acquisition.readiness._load_registry", return_value=reg):
            fetched = await fetch_publisher(
                HTML_CASES["source_url"],
                "alder-article",
                resolver=lambda _host, _port=443: asyncio.sleep(0, result=["93.184.216.34"]),
                connector=fake_connector,
            )
        self.assertIsInstance(fetched, FetchResult)
        self.assertEqual(fetched.raw_bytes, raw_html)
        self.assertNotIn("x-internal-secret", fetched.safe_headers)

        # Adverse H03: shipped empty registry denies fetch authorization; private IP blocked
        self.assertEqual(readiness.authorize_fetch("alder-article", "alder.example").reason, "unregistered_profile")
        with patch("src.acquisition.readiness._load_registry", return_value=reg):
            priv = await fetch_publisher(
                HTML_CASES["source_url"],
                "alder-article",
                resolver=lambda _host, _port=443: asyncio.sleep(0, result=["127.0.0.1"]),
                connector=fake_connector,
            )
        self.assertEqual(priv.reason, "unsafe_address")
        self.assertIsNone(priv.raw_bytes)

        # Normal H04: identical fetched bytes pass extract_html + assess_publication -> prepare_complete_unit -> EvidenceStore
        with patch("src.ingestion.fetch_candidate", return_value=fetched), patch(
            "src.ingestion._load_registry", return_value=reg
        ), patch("src.acquisition.readiness._load_registry", return_value=reg):
            cand = await ingestion.fetch_and_assess_candidate(HTML_CASES["source_url"], "alder-article", window, rules)
            self.assertEqual(cand.reason, "validated")
            prepared = prepare_complete_unit(cand, "alder-article", "alder-story", window, rules)
            self.assertTrue(prepared.ready, prepared.reason)
            with StateStore.open(self.state_root) as store:
                ev = EvidenceStore(store)
                ev.save(prepared.unit, prepared.raw_representation)
                loaded = ev.read(prepared.unit.version_id)
                self.assertEqual(loaded.version_id, prepared.unit.version_id)
                self.assertEqual(ev.representations(loaded.version_id)[0], raw_html)

                # Adverse H04: preview / out-of-window / empty-registry cannot write EvidenceStore
                preview_raw = HTML_CASES["preview"].encode("utf-8")
                preview_fetch = replace(fetched, raw_bytes=preview_raw, raw_sha256=hashlib.sha256(preview_raw).hexdigest())
                with patch("src.ingestion.fetch_candidate", return_value=preview_fetch):
                    bad_cand = await ingestion.fetch_and_assess_candidate(HTML_CASES["source_url"], "alder-article", window, rules)
                    bad_prep = prepare_complete_unit(bad_cand, "alder-article", "alder-story", window, rules)
                    self.assertFalse(bad_prep.ready)
                # Tampered unit rejected before store write
                tampered = replace(prepared.unit, version_id="0" * 64)
                with self.assertRaises(ValueError):
                    ev.save(tampered, raw_html)

    # ------------------------------------------------------------------
    # H05 & H06: C04 -> C05 -> C01 (Evidence -> Curation -> Publication gate)
    # ------------------------------------------------------------------
    async def test_h05_h06_curation_to_publication_normal_and_adverse(self):
        rules = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime(2026, 10, 8, 6, 0, tzinfo=timezone.utc), rules)
        unit, _ = _make_source_unit(
            "art-curation-1", "Curation Input", "Pub", "https://pub.example.test/c1",
            "Mechanism details here.", "Caveat preserved.", pub_raw="2026-10-06",
        )
        cand = _candidate_binding(adopted=True)
        # Normal H05: window eligibility recomputes cleanly while semantic_cache_key stays stable across zone shift
        dec_sg = prepare_curation_input(unit, window, rules, cand)
        self.assertEqual(dec_sg.status, "eligible")
        self.assertTrue(dec_sg.curation_input.coverage_manifest.all_blocks_covered)
        ny_rules = capture_zone_rules("America/New_York")
        win_ny = frozen_window(datetime(2026, 10, 8, 6, 0, tzinfo=timezone.utc), ny_rules)
        dec_ny = prepare_curation_input(unit, win_ny, ny_rules, cand)
        self.assertEqual(dec_sg.curation_input.semantic_cache_key, dec_ny.curation_input.semantic_cache_key)

        # Adverse H05: unreviewed license candidate deferred; missing history / out-of-window excluded/uncertain
        unreviewed = prepare_curation_input(unit, window, rules, replace(cand, license_reviewed=False))
        self.assertEqual(unreviewed.status, "deferred")
        stale_unit, _ = _make_source_unit(
            "art-stale", "Old Article", "Pub", "https://pub.example.test/old",
            "Old mechanism.", "Old caveat.", pub_raw="2026-09-01",
        )
        stale_dec = prepare_curation_input(stale_unit, window, rules, cand)
        self.assertEqual((stale_dec.status, stale_dec.reason), ("excluded", "outside_window"))
        missing_hist = evaluate_novelty(
            dec_sg.curation_input,
            HistorySnapshot(
                history_revision="hist-v1",
                history_complete=False,
                dossiers=(
                    EventDossier("ev-missing", "ai", "2026-10-05", "Prior summary", "missing-vid-not-loadable", ()),
                ),
            ),
            lambda ci, ev_item, fb: PairComparisonResult(
                target_id=ev_item.event_id,
                target_kind="dossier",
                verdict="uncertain",
                supporting_passage_ids=(),
                absent_before_info="",
                practical_effect="",
                superficial_change_only=False,
                needs_full_body=True,
                used_full_body=False,
                reason="missing_history",
            ),
        )
        self.assertEqual(missing_hist.decision, "uncertain")

        # Adverse H06: zero qualified / budget_limited / failed skip generate and leave coverage unmarked
        SettingsService(self.root).save(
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
        with StateStore.open(self.state_root) as store:
            verdict = SimpleNamespace(admitted=True, version_id=unit.version_id, reason="ok")
            with patch("src.evidence_store.admit_source_unit", return_value=verdict):
                EvidenceStore(store).save(unit, _make_source_unit(
                    "art-curation-1", "Curation Input", "Pub", "https://pub.example.test/c1",
                    "Mechanism details here.", "Caveat preserved.", pub_raw="2026-10-06",
                )[1])
            rules_saved = store.schedule_revisions()[0]
            win_saved = frozen_window(
                datetime(2026, 10, 8, 6, 0, tzinfo=timezone.utc),
                capture_zone_rules(rules_saved["timezone_id"]),
            )
            store.claim_run(
                "run-h06", "n-h06", "b", 1, "s",
                {"trigger": "manual", "settings_revision": 1, "schedule_revision": rules_saved["revision"],
                 "timezone_id": rules_saved["timezone_id"], "rule_sha256": rules_saved["rule_sha256"],
                 "rule_provider": rules_saved["rule_provider"],
                 "local_date": win_saved.local_date.isoformat(), "lower_date": win_saved.lower_date.isoformat(),
                 "lower_utc": win_saved.lower_utc.isoformat(), "started_utc": win_saved.upper_utc.isoformat()},
                intent_event=OperationEvent.build(
                    "run", "run-h06", "intent", {"run_id": "run-h06", "trigger": "manual"}, component="scheduler"
                ),
            )
            from src.publication_pipeline import RunContext
            ctx = RunContext.from_claim("run-h06", store.active_run()["context"])
            gen_mock = AsyncMock(side_effect=AssertionError("generate must not run on zero/budget/fail curation"))
            for cur_res, exp_status in (
                (CurationResult("no_content"), "no_content"),
                (CurationResult("budget_limited", reason="budget_limited"), "failed"),
                (CurationResult("failed", reason="curation_failed"), "failed"),
            ):
                async def acq_fn(_c, _s, _d):
                    return AcquisitionResult("admitted", (unit.version_id,))
                async def cur_fn(_c, _s, _v, r=cur_res):
                    return r
                out = await run_publication(store, ctx, PublicationStages(acq_fn, cur_fn, gen_mock))
                self.assertEqual(out.status, exp_status)
            self.assertEqual(store.active_episode_ids(), [])
            self.assertIsNone(store.coverage_owner(f"source-version:{unit.version_id}"))

    # ------------------------------------------------------------------
    # H07 & H08: C04/C06 -> C07/C08 (Briefing/Practice + Narration/Measured Audio)
    # ------------------------------------------------------------------
    async def test_h07_h08_briefing_practice_narration_audio_normal_and_adverse(self):
        unit_a, _ = _make_source_unit("art-h07", "Title A", "PubA", "https://pub.example.test/a", "Claim A.")
        unit_b, _ = _make_source_unit("art-h08", "Title B", "PubB", "https://pub.example.test/b", "Claim B.")
        t57_ok = _build_t57_receipt(unit_a, unit_b, human_frozen=True)
        t57_not_human = _build_t57_receipt(unit_a, unit_b, human_frozen=False)

        # Adverse H07: non-human-frozen T57 fails closed; legacy domain_audio/generic_card rejected; failed job isolated
        blocked_batch = generate_domain_briefings(
            "ep-200",
            (BriefingSelectionInput(unit_a, "ai", "Title A"),),
            _build_briefing_generator(),
            _strict_claim_verifier,
            generator_id="g", validator_id="v",
            t57_receipt=t57_not_human,
            require_human_frozen_t57=True,
        )
        self.assertEqual(blocked_batch.jobs[0].status, "briefing_unavailable")
        self.assertFalse(reject_legacy_briefing_payload({"domain_audio": "ep-1-ai.mp3"})[0])

        # Normal H07: partial failure isolates sibling job; practice reuses stored angle
        def partial_gen(req):
            if req.unit.article_id == "art-h08":
                bad_cite = CitationRef(unit_b.article_id, unit_b.version_id, unit_b.passages[1].passage_id, 0, 8, "Claim B.")
                return BriefingDraft(
                    summary_claim=ClaimUnit("bad-s", "unsupported_claim", "fact", (bad_cite,), (), "PubB"),
                    takeaways=(),
                    practical_implication=PracticalImplicationDraft(ClaimUnit("bad-p", "unsupported_claim", "fact", (bad_cite,), (), "PubB"), "publisher_claim", ()),
                    interview_angle=None,
                    uncertainty_claims=(),
                )
            return _build_briefing_generator()(req)

        partial_batch = generate_domain_briefings(
            "ep-200",
            (BriefingSelectionInput(unit_a, "ai", "Title A"), BriefingSelectionInput(unit_b, "sec", "Title B")),
            partial_gen,
            _strict_claim_verifier,
            generator_id="g", validator_id="v",
            t57_receipt=t57_ok,
            require_human_frozen_t57=True,
        )
        self.assertEqual((partial_batch.jobs[0].status, partial_batch.jobs[1].status), ("available", "briefing_unavailable"))
        self.assertEqual(len(build_practice_cards(partial_batch.jobs)), 1)

        # Adverse H08: Host A & B rejected; T57 fail rejected; source transcript cues -> plain_audio_only; TTS 403 -> unavailable
        nar_req = NarrationEpisodeRequest(
            episode_id="ep-200",
            presenter_name="Host A & Host B",
            voice_id="en-US-AriaNeural",
            story_plans=(NarrationStoryPlan("s1", "ai", "Ch 1", (NarrationSourceInput(unit_a, "ai", "Title A"),)),),
        )
        bad_host = generate_episode_narration(
            nar_req, _build_narration_draft, _strict_claim_verifier,
            generator_id="g", validator_id="v", t57_receipt=t57_ok, require_human_frozen_t57=True,
        )
        self.assertIsInstance(bad_host, NarrationGenerationFailure)

        good_req = replace(
            nar_req,
            presenter_name="Avery Lin",
            story_plans=(NarrationStoryPlan("s1", "ai", "Ch 1", (NarrationSourceInput(unit_a, "ai", "Title A"),)),),
        )
        good_script = generate_episode_narration(
            good_req, _build_narration_draft, _strict_claim_verifier,
            generator_id="g", validator_id="v", t57_receipt=t57_ok, require_human_frozen_t57=True,
        )
        self.assertNotIsInstance(good_script, NarrationGenerationFailure)

        pin = _approved_tts_pin(synthetic=False)
        seg_bytes = _mp3_bytes("ep-200-seg", frames=20)
        with StateStore.open(self.state_root) as store:
            async def ok_render(_t, _v, p):
                Path(p).write_bytes(seg_bytes)
            async def ok_concat(_ps, p, _d):
                Path(p).write_bytes(seg_bytes * 2)
            # Source transcript cues must force plain_audio_only (seeks_enabled=False)
            tx_out = await render_episode_main_audio(
                good_script, tts_pin_receipt=pin, state_store=store, version_tag="v-tx",
                segment_renderer=ok_render, audio_concatenator=ok_concat,
                audio_decoder=lambda b: 2.0 if len(b) == len(seg_bytes) * 2 else 1.0,
                is_source_transcript_cue=True,
            )
            self.assertTrue(tx_out.audio_available)
            self.assertEqual((tx_out.cue_contract.status, tx_out.cue_contract.seeks_enabled), ("plain_audio_only", False))

            # TTS 403 handshake preserves script/evidence and stores no audio
            class _WS403(Exception):
                status = 403
            async def err_403(_t, _v, _p):
                raise _WS403("WSServerHandshakeError 403")
            fail_out = await render_episode_main_audio(
                good_script, tts_pin_receipt=pin, state_store=store, version_tag="v-403",
                segment_renderer=err_403,
            )
            self.assertEqual((fail_out.stage_outcome, fail_out.audio_available, fail_out.failure_category),
                             ("attempted", False, "provider_handshake"))
            self.assertIsNone(store.read_artifact("main-audio:ep-200:v-403"))

    # ------------------------------------------------------------------
    # H09 + H10 + H11 + TP42: End-to-end pipeline -> Chat -> UI/Audio/ZIP Export
    # ------------------------------------------------------------------
    async def test_h09_h10_h11_tp42_end_to_end_cross_consumer_join(self):
        episode_id, unit_a, unit_b, t57, _tts_pin = await self._publish_end_to_end_episode()
        pid_a1 = unit_a.passages[1].passage_id
        pid_a_qual = unit_a.passages[2].passage_id

        # H10: Chat admission + retrieval + provider call (MockTransport) + T57 validation + Stop/late rejection
        bindings = {
            "api_endpoint": "v1beta/models/gemini-3.6-flash", "model_version": "3.6-flash-07-2026",
            "price_revision": "price-rev-1", "capability_revision": "cap-1",
            "adapter_revision": ADAPTER_REVISIONS["gemini"],
            "budget_revision": "direct-gemini-usd-0.05-20000-2048-one-call",
            "grounding_revision": "grounding-rev-1", "citation_revision": "citation-rev-1",
            "pi_revision": "pi-rev-1", "real_article_revision": "real-article-rev-1",
        }
        gate = lambda ref: GateEvidence("PASS", _sha(ref), f"tp44:{ref}:2026-12-07")
        ev = AdmissionEvidence(
            provider="gemini",
            model="gemini-3.6-flash",
            model_version="3.6-flash-07-2026",
            api_endpoint="v1beta/models/gemini-3.6-flash",
            approval_ref="tp44-approval-gemini",
            approval_event=ApprovalEvent("TP44", "PASS", 1, "tp44-approval-gemini", _sha("tp44-approval-gemini")),
            reviewed_settings_revision=1,
            reviewed_bindings=bindings,
            real_article=RealArticleEvidence(
                "real_saved_complete_article", unit_a.article_id, unit_a.version_id, unit_a.source_kind,
                unit_a.unit_scope, unit_a.normalized_sha256, unit_a.completion.represented_body_sha256, True,
                "PASS", _sha("real-article-rev-1"), "tp44:real-article:2026-12-07",
            ),
            price=gate("price-rev-1"),
            capability=gate("cap-1"),
            adapter=gate(ADAPTER_REVISIONS["gemini"]),
            budget=gate("direct-gemini-usd-0.05-20000-2048-one-call"),
            grounding=gate("grounding-rev-1"),
            citation=gate("citation-rev-1"),
            pi=gate("pi-rev-1"),
            insufficiency=gate("insuff-rev-1"),
            evaluation_reference="tp44:evaluation:2026-12-07",
        )
        adm = evaluate_model_admission(ev, bindings, saved_unit=unit_a)
        self.assertTrue(adm.approved, adm.reasons)

        settings_payload = {
            "revision": 1, "registry_revision": 1,
            "config": {"max_episodes_retained": 14, "cron_schedule": "0 7 * * *",
                       "timezone_id": "Asia/Singapore", "chat_provider": "gemini", "chat_model": "gemini-3.6-flash"},
            "selected_model_status": "approved", "approved_chat_available": True,
            "model_registry": [{"provider": "gemini", "model": "gemini-3.6-flash", "approval_status": "approved",
                                "status": "approved", "reason": "current_reviewed_evidence",
                                "current_bindings": {"price_revision": "price-rev-1"},
                                "budget": {"max_calls": 1, "max_input_tokens": 20000,
                                           "max_output_and_thinking_tokens": 2048, "max_usd": 0.05}}],
            "provider_credentials": {"gemini": {"source": "managed", "status": "configured", "credential_revision": "cred-1"}},
        }
        cred = ResolvedProviderCredential("gemini", "managed", "configured", True, "cred-1", "kv-1", None, GEMINI_FIXTURE_KEY)
        price_obj = ProviderPrice("price-rev-1", "0.30", "2.50", True)
        with StateStore.open(self.state_root) as store:
            req = build_grounded_chat_request(
                request_id="req-tp42-1",
                episode_id=episode_id,
                question="How does the zero-trust gateway enforce hops for single-region benchmarks?",
                state_store=store,
                evidence_store=EvidenceStore(store),
                settings_source=settings_payload,
                attempt_id="att-tp42-1",
                attempt_number=1,
                client_idempotency_key="idem-tp42-1",
                price_revision="price-rev-1",
            )
            plan = plan_provider_call(req, cred, price_obj, admission=adm)
            validator = build_chat_answer_validator(units=(unit_a, unit_b), claim_verifier=_strict_claim_verifier, t57_receipt=t57)
            self.assertIn(pid_a1, {p.passage_id for p in req.passages})
            self.assertIn(pid_a_qual, {p.passage_id for p in req.passages})
            answer_text = f"Gateway enforces mTLS token binding across all worker hops. [{pid_a1}] [{pid_a_qual}]"
            transport = httpx.MockTransport(lambda _r: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(answer_text)))
            att_record = await run_chat_attempt(store, req, plan, cred, validator, transport=transport)
            self.assertEqual(att_record.state, "complete", att_record.terminal_reason)

            # Adverse H10: missing/disabled credential refuses call; Stop prevents late completion; unsupported answer rejected
            disabled_cred = ResolvedProviderCredential("gemini", "disabled", "disabled", False, "cred-2", None, "provider_disabled", None)
            blocked_plan = plan_provider_call(req, disabled_cred, price_obj, admission=adm)
            self.assertFalse(blocked_plan.allowed)

            req_stop = build_grounded_chat_request(
                request_id="req-tp42-2", episode_id=episode_id, question="Explain verifier?",
                state_store=store, evidence_store=EvidenceStore(store), settings_source=settings_payload,
                attempt_id="att-tp42-2", attempt_number=1, client_idempotency_key="idem-tp42-2", price_revision="price-rev-1",
            )
            # Cancelled attempt rejects late completion
            from src.chat import start_chat_attempt
            start_chat_attempt(store, req_stop)
            stopped = stop_chat_attempt(store, "att-tp42-2")
            self.assertEqual(stopped.state, "cancelled")

        # H11 + TP42: FastAPI endpoints project exact (episode_id, article_id, version_id, passage_id) across all consumers
        with self._app_patches()[0], self._app_patches()[1], self._app_patches()[2], self._app_patches()[3], self._app_patches()[4]:
            AdminAuthService(self.root).initialize_fresh_marker(environ=os.environ)
            transport = httpx.ASGITransport(app=app_main.app)
            headers = {"X-API-Key": API_KEY}
            async with httpx.AsyncClient(transport=transport, base_url="https://app.example.test", headers=headers) as client:
                r_list = await client.get("/api/episodes")
                self.assertEqual(r_list.status_code, 200)
                self.assertEqual([e["id"] for e in r_list.json()["episodes"]], [episode_id])

                r_det = await client.get(f"/api/episodes/{episode_id}")
                self.assertEqual(r_det.status_code, 200)
                det = r_det.json()
                self.assertEqual(det["presenter"], "Avery Lin")
                self.assertIsNone(det["hosts"])
                self.assertEqual(det["audio_url"], f"/audio/{episode_id}.mp3")
                self.assertEqual(det["audio_availability"]["podcast"]["status"], "available")
                self.assertTrue(all(ch.get("seconds") is not None for ch in det["chapters"]))
                # Verify exact (episode_id, article_id, version_id, passage_id) join across briefings, practice, chapters
                briefing_jobs = det["briefing_jobs"]
                joined_versions = {unit_a.version_id, unit_b.version_id}
                self.assertEqual(set(det["article_version_ids"]), joined_versions)
                self.assertEqual({j["version_id"] for j in briefing_jobs}, joined_versions)
                self.assertTrue(all(j["episode_id"] == episode_id for j in briefing_jobs))
                self.assertTrue(any(p["version_id"] == unit_a.version_id for p in det["practice_cards"]))
                self.assertEqual({tuple(v) for ch in det["chapters"] for v in ch["cited_versions"]},
                                 {(unit_a.article_id, unit_a.version_id), (unit_b.article_id, unit_b.version_id)})
                self.assertIn(pid_a1, det["passages_by_id"])

                r_chat_hist = await client.get(f"/api/episodes/{episode_id}/chat")
                self.assertEqual(r_chat_hist.status_code, 200)
                chat_data = r_chat_hist.json()
                self.assertEqual(len(chat_data["completed_turns"]), 1)
                turn = chat_data["completed_turns"][0]
                self.assertEqual(turn["episode_id"], episode_id)
                self.assertIn(unit_a.version_id, turn["cited_version_ids"])
                self.assertIn(pid_a1, turn["cited_passages"])
                self.assertTrue(any(c["passage_id"] == pid_a1 and c["version_id"] == unit_a.version_id for c in turn["citations"]))
                self.assertFalse(turn["answer_explanation"]["derived_from_thought_summary"])
                self.assertEqual([(a["attempt_id"], a["state"]) for a in chat_data["open_attempts"]], [("att-tp42-2", "cancelled")])

                # /api/chat remains fail-closed 503 under PI HOLD
                r_chat_post = await client.post("/api/chat", json={"query": "test", "episode_id": episode_id})
                self.assertEqual(r_chat_post.status_code, 503)

                # /audio/{id}.mp3 200 and Range 206
                r_aud = await client.get(f"/audio/{episode_id}.mp3")
                self.assertEqual(r_aud.status_code, 200)
                r_rng = await client.get(f"/audio/{episode_id}.mp3", headers={"Range": "bytes=0-15"})
                self.assertEqual((r_rng.status_code, len(r_rng.content)), (206, 16))

                # /api/episodes/{id}/export-zip exact saved bodies + hostile inert rendering check
                r_zip = await client.get(f"/api/episodes/{episode_id}/export-zip")
                self.assertEqual(r_zip.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
                    self.assertIsNone(zf.testzip())
                    names = zf.namelist()
                    self.assertEqual(len(names), 2)
                    joined_md = "\n".join(zf.read(n).decode("utf-8") for n in names)
                    self.assertIn(unit_a.version_id, joined_md)
                    self.assertIn(unit_b.version_id, joined_md)

                # Hostile markup in saved SourceUnit stays inert data in ZIP export
                hostile_unit, hostile_raw = _make_source_unit(
                    "art-hostile-zip", "Hostile <script>alert(1)</script> Title", "Pub",
                    "https://pub.example.test/hostile", "Body with <img src=x onerror=alert(1)>.",
                )
                with StateStore.open(self.state_root) as store:
                    with patch("src.evidence_store.admit_source_unit", return_value=SimpleNamespace(admitted=True, version_id=hostile_unit.version_id, reason="ok")):
                        EvidenceStore(store).save(hostile_unit, hostile_raw)
                    store.publish_episode("ep-144", [f"source-unit:{hostile_unit.version_id}"], ["cov-hostile"], {"id": "ep-144", "episode_number": 144})
                r_hzip = await client.get("/api/episodes/ep-144/export-zip")
                self.assertEqual(r_hzip.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(r_hzip.content)) as hzf:
                    h_md = hzf.read(hzf.namelist()[0]).decode("utf-8")
                    self.assertNotIn("<script>", h_md)
                    self.assertNotIn("<img", h_md)
                    self.assertIn("&lt;img", h_md)

                # TP45 retired routes stay 410 Gone
                self.assertEqual((await client.get("/feed.xml")).status_code, 410)
                self.assertEqual((await client.get(f"/api/export-markdown/{episode_id}")).status_code, 410)
                self.assertEqual((await client.post("/api/export-vault", json={"episode_id": episode_id})).status_code, 410)

                # Adverse H11/TP42: corrupting one SourceUnit fails detail (409) and ZIP (409) with zero ep-142 fallback
                with StateStore.open(self.state_root) as store:
                    blob_path = store.artifact_file("source-unit:" + unit_a.version_id)
                orig_blob = blob_path.read_bytes()
                try:
                    blob_path.write_bytes(b"corrupt")
                    r_bad_det = await client.get(f"/api/episodes/{episode_id}")
                    self.assertEqual(r_bad_det.status_code, 409)
                    self.assertNotIn("ep-142", r_bad_det.text)
                    r_bad_zip = await client.get(f"/api/episodes/{episode_id}/export-zip")
                    self.assertEqual(r_bad_zip.status_code, 409)
                    self.assertNotIn("zip", r_bad_zip.headers.get("content-type", ""))
                finally:
                    blob_path.write_bytes(orig_blob)

    # ------------------------------------------------------------------
    # H12: C02/C03/C05/C14 -> C10 (No-call source health & stage isolation)
    # ------------------------------------------------------------------
    async def test_h12_no_call_source_health_and_stage_isolation(self):
        snap = empty_source_health()
        snap = record_stage_outcome(snap, "run-1", "2026-10-08T06:00:00+00:00", "discovery", "healthy", None, completed=True)
        snap = record_stage_outcome(snap, "run-1", "2026-10-08T06:00:05+00:00", "transport", "healthy", None, completed=True)
        snap = record_stage_outcome(snap, "run-1", "2026-10-08T06:00:10+00:00", "admission", "unready", "unready_profile", completed=False)
        snap = record_stage_outcome(snap, "run-1", "2026-10-08T06:00:15+00:00", "generation", "unavailable", "generation_failed", completed=True)
        snap = finish_stage_attempt(snap, "run-1", "2026-10-08T06:00:20+00:00", "failed")
        # Generation failure cannot mark source stages unavailable; unready cannot overwrite historical
        self.assertEqual(snap["stages"]["discovery"]["state"], "healthy")
        self.assertEqual(snap["stages"]["admission"]["state"], "unready")
        self.assertEqual(snap["historical"]["stages"]["admission"], "never_checked")
        # Invalid cross-stage reason normalizes to unknown
        bad = record_stage_outcome(snap, "run-2", "2026-10-08T07:00:00+00:00", "discovery", "unavailable", "generation_failed", completed=True)
        self.assertEqual(bad["stages"]["discovery"]["state"], "unknown")
        save_source_health(str(self.root), snap)

        with self._app_patches()[0], self._app_patches()[1], self._app_patches()[2], self._app_patches()[3], self._app_patches()[4], patch.object(
            app_main, "ingest_all_domains", AsyncMock(side_effect=AssertionError("Health poll must not fetch"))
        ), patch.object(
            app_main, "synthesize_briefing", AsyncMock(side_effect=AssertionError("Health poll must not call model"))
        ):
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://app.example.test") as anon:
                self.assertEqual((await anon.get("/api/source-health")).status_code, 401)
            async with httpx.AsyncClient(transport=transport, base_url="https://app.example.test", headers={"X-API-Key": API_KEY}) as client:
                r1 = await client.get("/api/source-health")
                r2 = await client.get("/api/refresh/status")
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r1.json()["source_health"]["stages"]["admission"]["reason"], "unready_profile")

    # ------------------------------------------------------------------
    # H13 & H14: Lifecycle, leases, shared refs, pre/post audit failures, rotation
    # ------------------------------------------------------------------
    async def test_h13_h14_lifecycle_audit_tombstones_and_rotation(self):
        with StateStore.open(self.state_root) as store:
            # Shared source unit across ep-201 & ep-202, exclusive audio for ep-201
            shared_art = "shared-ev-1"
            store.put_artifact(shared_art, "evidence", b"shared-evidence-bytes", {"kind": "ev"})
            a201 = _mp3_bytes("ep-201")
            a202 = _mp3_bytes("ep-202")
            store.put_artifact("main-audio:ep-201:v1", "main_audio", a201, {"ep": "ep-201"})
            store.put_artifact("main-audio:ep-202:v1", "main_audio", a202, {"ep": "ep-202"})
            store.publish_episode("ep-201", [shared_art, "main-audio:ep-201:v1"], ["cov-201"], {"id": "ep-201", "episode_number": 201})
            store.publish_episode("ep-202", [shared_art, "main-audio:ep-202:v1"], ["cov-202"], {"id": "ep-202", "episode_number": 202})

            # Active lease blocks retirement (T73)
            store.acquire_lifecycle_lease("lease-1", "main-audio:ep-201:v1")
        svc = LifecycleService(self.state_root)
        blocked = svc.retire_to_limit(1)
        self.assertEqual((blocked["removed"], blocked["blocked"]), (0, 1))

        with StateStore.open(self.state_root) as store:
            store.release_lifecycle_lease("lease-1")
            # Pre-effect audit failure aborts retirement cleanly without unlink (T77)
            with patch.object(StateStore, "_insert_required_event", side_effect=OSError("audit full")):
                pre_fail = svc.retire_to_limit(1)
            self.assertEqual((pre_fail["removed"], pre_fail["blocked"]), (0, 1))
            self.assertEqual(store.active_episode_ids(), ["ep-201", "ep-202"])

        # Post-unlink result write failure keeps original pending tombstone and reconciles non-destructively (T77)
        with patch.object(StateStore, "record_lifecycle_result", side_effect=OSError("audit down after unlink")):
            post_fail = svc.retire_to_limit(1)
        self.assertEqual((post_fail["observed_removed"], post_fail["pending"]), (1, 1))
        # Subsequent retire_to_limit blocks until reconciled
        self.assertEqual(svc.retire_to_limit(1)["pending"], 1)
        reconciled = svc.reconcile_pending()
        self.assertEqual(reconciled["observed_absent"], 1)

        with StateStore.open(self.state_root) as store:
            # Shared evidence preserved while ep-202 remains active; required coverage/audit survive (T22, T74)
            self.assertIsNotNone(store.read_artifact(shared_art))
            self.assertEqual(store.coverage_owner("cov-201"), "ep-201")
            # Diagnostic rotation keeps required events intact (T76)
            for idx in range(6):
                ev = OperationEvent.build(
                    "health_detail", f"diag-{idx}", "result",
                    {"outcome": "checked", "count": idx}, component="health",
                )
                store.append_diagnostic(ev, max_records=2, max_bytes=1024)
            usage = store.operation_usage()
            self.assertLessEqual(usage["diagnostic_records"], 2)
            self.assertGreaterEqual(usage["required_records"], 1)

        stats = measure_storage(self.root)
        self.assertIn("bytes_by_class", stats)

    # ------------------------------------------------------------------
    # H15: C12/C11 -> C10/C09 (Bootstrap/Auth/MFA/CSRF/Managed provider keys)
    # ------------------------------------------------------------------
    async def test_h15_auth_mfa_csrf_and_managed_provider_keys(self):
        with self._app_patches()[0], self._app_patches()[1], self._app_patches()[2], self._app_patches()[3], self._app_patches()[4]:
            AdminAuthService(self.root).initialize_fresh_marker(environ=os.environ)
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="https://app.example.test",
                headers={"Origin": "https://app.example.test"},
            ) as client:
                # Setup sole admin with one-use bootstrap token
                r_setup = await client.post("/auth/setup", json={"username": "admin", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN})
                self.assertEqual(r_setup.status_code, 200, r_setup.text)
                csrf = r_setup.json()["csrf_token"]
                # Adverse: bootstrap replay fails closed
                r_replay = await client.post("/auth/setup", json={"username": "attacker", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN})
                self.assertEqual(r_replay.status_code, 403)

                # Enroll & verify TOTP
                r_enroll = await client.post("/auth/mfa/enroll", json={"password": ADMIN_PASS}, headers={"X-CSRF-Token": csrf})
                self.assertEqual(r_enroll.status_code, 200, r_enroll.text)
                secret = r_enroll.json()["enrollment_secret"]
                step = totp_step_for_time()
                code = compute_totp(secret, step)
                r_verify = await client.post("/auth/mfa/verify", json={"totp_code": code}, headers={"X-CSRF-Token": csrf})
                self.assertEqual(r_verify.status_code, 200, r_verify.text)
                csrf = r_verify.json()["csrf_token"]
                recovery_codes = r_verify.json()["recovery_codes"]

                # Adverse: missing/wrong CSRF blocks provider-key mutation
                r_no_csrf = await client.post("/auth/providers/gemini/managed", json={"api_key": GEMINI_FIXTURE_KEY})
                self.assertEqual(r_no_csrf.status_code, 403)

                # Normal: set managed key, verify no secret readback, rotate key, disable (no env fallback)
                r_set = await client.post("/auth/providers/gemini/managed", json={"api_key": GEMINI_FIXTURE_KEY}, headers={"X-CSRF-Token": csrf})
                self.assertEqual(r_set.status_code, 200)
                self.assertNotIn(GEMINI_FIXTURE_KEY, r_set.text)
                self.assertEqual(r_set.json()["provider_credentials"]["gemini"]["source"], "managed")

                with patch.dict(os.environ, {"TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT": PROV_KEY_NEXT_HEX, "GEMINI_API_KEY": "legacy-env-key"}):
                    r_rot = await client.post("/auth/providers/rotate-key", json={"new_key_version": "kv-2"}, headers={"X-CSRF-Token": csrf})
                    self.assertEqual(r_rot.status_code, 200)
                    r_dis = await client.post("/auth/providers/gemini/disable", headers={"X-CSRF-Token": csrf})
                    self.assertEqual(r_dis.status_code, 200)
                    self.assertEqual(r_dis.json()["provider_credentials"]["gemini"]["source"], "disabled")
                    # Explicit disable must NOT fall back to GEMINI_API_KEY in env
                    res_cred = SettingsService(self.root).resolve_provider_credential("gemini")
                    self.assertFalse(res_cred.available)
                    self.assertEqual(res_cred.source, "disabled")

                # Adverse: missing MFA key blocks MFA operations without resetting account
                await client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
                with patch.dict(os.environ, {"TECHPULSE_MFA_ENCRYPTION_KEY": ""}):
                    r_login = await client.post("/auth/login", json={"username": "admin", "password": ADMIN_PASS, "recovery_code": recovery_codes[0]})
                    self.assertEqual(r_login.status_code, 503)

    # ------------------------------------------------------------------
    # H16 & H17: C15 adoption gates + generic deployment lock
    # ------------------------------------------------------------------
    async def test_h16_h17_adoption_gates_and_generic_deployment_lock(self):
        # H16: synthetic TTS pin is not adoption_eligible; real pin passes
        synth_pin = _approved_tts_pin(synthetic=True)
        self.assertFalse(synth_pin.adoption_eligible)
        real_pin = _approved_tts_pin(synthetic=False)
        self.assertTrue(real_pin.adoption_eligible)

        # H17: private HTTP limited-trust vs public HTTPS allowlisted-proxy compose models
        priv_cfg = validate_deployment_config({
            "HOST_URL": "http://127.0.0.1:8088",
            "TECHPULSE_PRIVATE_HTTP_OPT_IN": "1",
            "PORT": "8088",
            "TECHPULSE_LISTEN_PORT": "9001",
            "STORAGE_DIR": str(self.root),
            "API_SECRET_KEY": API_KEY,
        })
        self.assertEqual(priv_cfg.listen_port, 9001)
        compose = render_compose_model(priv_cfg)
        self.assertIn("9001", compose)
        self.assertNotIn("homelab.example.invalid", compose)

        pub_cfg = validate_deployment_config({
            "HOST_URL": "https://techpulse.example.test",
            "PORT": "8080",
            "TECHPULSE_LISTEN_PORT": "8000",
            "STORAGE_DIR": str(self.root),
            "TRUSTED_PROXIES": "127.0.0.1/32",
            "API_SECRET_KEY": API_KEY,
        })
        self.assertEqual(pub_cfg.transport_policy.configured_origin, "https://techpulse.example.test")

        # Adverse H17: metacharacter port / public HTTP / untrusted proxy fail closed
        for bad_env in (
            {"HOST_URL": "http://public.example.test", "PORT": "8080", "TECHPULSE_LISTEN_PORT": "8000", "STORAGE_DIR": str(self.root)},
            {"HOST_URL": "http://127.0.0.1:8088", "TECHPULSE_PRIVATE_HTTP_OPT_IN": "1", "PORT": "8088", "TECHPULSE_LISTEN_PORT": "8000;id", "STORAGE_DIR": str(self.root)},
            {"HOST_URL": "https://techpulse.example.test", "PORT": "8080", "TECHPULSE_LISTEN_PORT": "8000", "TRUSTED_PROXIES": "invalid-cidr", "STORAGE_DIR": str(self.root)},
        ):
            with self.assertRaises(DeploymentConfigError):
                validate_deployment_config(bad_env)

    # ------------------------------------------------------------------
    # H18: Simulated #198-203 crash, partial restoration, text-only-until-commit, rollback
    # ------------------------------------------------------------------
    async def test_h18_simulated_198_203_crash_partial_restoration_text_only_and_rollback(self):
        pin = _approved_tts_pin(synthetic=False)
        cohort_ids = [f"ep-{n}" for n in range(198, 204)]
        cohort_scripts = {}
        cohort_units = {}

        with StateStore.open(self.state_root) as store:
            ev = EvidenceStore(store)
            for idx, ep_id in enumerate(cohort_ids):
                unit, raw = _make_source_unit(
                    f"art-{ep_id}",
                    f"Cohort Story {ep_id}",
                    "Cohort Pub",
                    f"https://cohort.example.test/{ep_id}",
                    f"Saved body for {ep_id}.",
                    "Cohort caveat preserved.",
                )
                verdict = SimpleNamespace(admitted=True, version_id=unit.version_id, reason="ok")
                with patch("src.evidence_store.admit_source_unit", return_value=verdict):
                    ev.save(unit, raw)
                t57 = _build_t57_receipt(unit, unit, human_frozen=True)
                briefings = generate_domain_briefings(
                    ep_id,
                    (BriefingSelectionInput(unit, "ai", f"Cohort Story {ep_id}"),),
                    _build_briefing_generator(),
                    _strict_claim_verifier,
                    generator_id="gen-v1", validator_id="val-v1",
                    t57_receipt=t57, require_human_frozen_t57=True,
                )
                nar_req = NarrationEpisodeRequest(
                    episode_id=ep_id,
                    presenter_name="Avery Lin",
                    voice_id="en-US-AriaNeural",
                    story_plans=(NarrationStoryPlan(f"story-{ep_id}", "ai", f"Chapter {ep_id}", (NarrationSourceInput(unit, "ai", f"Cohort Story {ep_id}"),)),),
                )
                script = generate_episode_narration(
                    nar_req, _build_narration_draft, _strict_claim_verifier,
                    generator_id="nar-v1", validator_id="val-v1",
                    t57_receipt=t57, require_human_frozen_t57=True,
                )
                cohort_units[ep_id] = unit
                cohort_scripts[ep_id] = script
                meta = {
                    "schema": EPISODE_SCHEMA,
                    "id": ep_id,
                    "episode_number": 198 + idx,
                    "title": f"Cohort Episode {ep_id}",
                    "summary": "Text-only before restoration.",
                    "presenter": "Avery Lin",
                    "article_version_ids": [unit.version_id],
                    "coverage_keys": [f"cov-{ep_id}"],
                    "briefing_batch": asdict(briefings),
                    "practice_cards": [asdict(c) for c in build_practice_cards(briefings.jobs)],
                    "narration_recipe": asdict(script.recipe),
                    "audio": {"status": "unavailable", "artifact_id": None, "reason": "audio_not_generated"},
                }
                store.publish_episode(ep_id, [f"source-unit:{unit.version_id}"], [f"cov-{ep_id}"], meta)

        # Simulate supervised restoration across #198-203 with distinct failure injections:
        # ep-198, ep-199: succeed & commit atomically -> playable
        # ep-200: staged & begin_effect recorded, crash BEFORE episode metadata/artifact commit -> text-only!
        # ep-201: TTS 403 handshake -> text-only!
        # ep-202: committed atomically, post-commit record_effect_result fails -> pending reconciliation, playable artifact intact
        # ep-203: corrupt staged audio bytes -> rejected before commit -> text-only!
        restored_outcomes = {}
        for ep_id in cohort_ids:
            op_id = f"restore-{ep_id}"
            seg_bytes = _mp3_bytes(f"{ep_id}-seg", frames=15)
            final_bytes = _mp3_bytes(f"{ep_id}-final", frames=30)

            async def seg_ok(_t, _v, p, b=seg_bytes):
                Path(p).write_bytes(b)

            async def concat_ok(_ps, p, _d, b=final_bytes):
                Path(p).write_bytes(b)

            def decode_fn(data: bytes, fb=final_bytes) -> float:
                return 20.0 if len(data) == len(fb) else 10.0

            with StateStore.open(self.state_root) as store:
                if ep_id == "ep-201":
                    class _WS403(Exception):
                        status = 403
                    async def seg_403(_t, _v, _p):
                        raise _WS403("403")
                    res = await render_episode_main_audio(
                        cohort_scripts[ep_id], tts_pin_receipt=pin, state_store=store, version_tag="v2",
                        segment_renderer=seg_403,
                    )
                    restored_outcomes[ep_id] = ("failed_tts_403", res.audio_available)
                    continue
                if ep_id == "ep-203":
                    async def seg_corrupt(_t, _v, p):
                        Path(p).write_bytes(b"not-mp3" * 50)
                    res = await render_episode_main_audio(
                        cohort_scripts[ep_id], tts_pin_receipt=pin, state_store=store, version_tag="v2",
                        segment_renderer=seg_corrupt,
                    )
                    restored_outcomes[ep_id] = ("failed_corrupt_bytes", res.audio_available)
                    continue

                res = await render_episode_main_audio(
                    cohort_scripts[ep_id], tts_pin_receipt=pin, state_store=store, version_tag="v2",
                    segment_renderer=seg_ok, audio_concatenator=concat_ok, audio_decoder=decode_fn,
                )
                self.assertTrue(res.audio_available)
                art_id = res.artifact.artifact_id

                # Before commit, reader MUST still see text-only (audio unavailable)
                self.assertEqual(store.episode(ep_id)["metadata"]["audio"]["status"], "unavailable")

                intent = OperationEvent.build(
                    "restoration", op_id, "intent",
                    {"episode_id": ep_id, "artifact_id": art_id, "outcome": "pending"},
                    component="restoration",
                )
                store.begin_effect(op_id, "restoration", intent)

                if ep_id == "ep-200":
                    # Crash before atomic episode commit -> must remain text-only!
                    restored_outcomes[ep_id] = ("crashed_before_commit", False)
                    continue

                rec = store.episode(ep_id)
                new_meta = dict(rec["metadata"])
                new_meta["audio"] = {"status": "available", "artifact_id": art_id, "reason": None}
                new_meta["cue_alignment"] = asdict(res.cue_contract)
                new_meta["audio_artifact_recipe"] = asdict(res.artifact.recipe)
                encoded = json.dumps(new_meta, sort_keys=True, separators=(",", ":"), allow_nan=False)
                with store._transaction():
                    store._db.execute("UPDATE episodes SET metadata_json = ? WHERE episode_id = ?", (encoded, ep_id))
                    pos = len(rec["artifacts"])
                    store._db.execute("INSERT INTO episode_artifacts VALUES (?, ?, ?)", (ep_id, art_id, pos))

                if ep_id == "ep-202":
                    # Simulate post-commit audit persistence failure
                    restored_outcomes[ep_id] = ("committed_pending_audit", True)
                    continue

                result_ev = OperationEvent.build(
                    "restoration", op_id, "result",
                    {"episode_id": ep_id, "artifact_id": art_id, "outcome": "verified_present"},
                    component="restoration",
                )
                store.record_effect_result(op_id, "verified_present", result_ev)
                restored_outcomes[ep_id] = ("restored", True)

        # Verify HTTP read & player boundaries: ep-198/199/202 playable, ep-200/201/203 strictly text-only (404 audio)
        with self._app_patches()[0], self._app_patches()[1], self._app_patches()[2], self._app_patches()[3], self._app_patches()[4], patch.object(
            app_main, "generate_episode_podcast_audio", AsyncMock(side_effect=AssertionError("Read must not regenerate"))
        ):
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://app.example.test", headers={"X-API-Key": API_KEY}) as client:
                for ep_id in ("ep-198", "ep-199", "ep-202"):
                    r_aud = await client.get(f"/audio/{ep_id}.mp3")
                    self.assertEqual(r_aud.status_code, 200, ep_id)
                    r_rng = await client.get(f"/audio/{ep_id}.mp3", headers={"Range": "bytes=0-9"})
                    self.assertEqual(r_rng.status_code, 206, ep_id)
                for ep_id in ("ep-200", "ep-201", "ep-203"):
                    r_aud = await client.get(f"/audio/{ep_id}.mp3")
                    self.assertEqual(r_aud.status_code, 404, f"{ep_id} must stay text-only until committed")
                    r_det = await client.get(f"/api/episodes/{ep_id}")
                    self.assertEqual(r_det.status_code, 200)
                    self.assertEqual(r_det.json()["audio_availability"]["podcast"]["status"], "unavailable")
                    self.assertEqual(r_det.json()["article_version_ids"], [cohort_units[ep_id].version_id])

        # Reconcile pending ep-200 (rollback/observed_absent binding) & ep-202 (observed_present) non-destructively
        with StateStore.open(self.state_root) as store:
            pending = {row["id"]: row for row in store.pending_effects() if row["kind"] == "restoration"}
            self.assertEqual(set(pending), {"restore-ep-200", "restore-ep-202"})
            store.reconcile_effect(
                "restore-ep-200",
                "observed_absent",
                OperationEvent.build(
                    "restoration", "restore-ep-200", "reconciliation",
                    {"episode_id": "ep-200", "observed_state": "observed_absent", "outcome": "observed_absent",
                     "evidence_limit": "current_inspection_only"},
                    component="restoration",
                ),
            )
            store.reconcile_effect(
                "restore-ep-202",
                "observed_present",
                OperationEvent.build(
                    "restoration", "restore-ep-202", "reconciliation",
                    {"episode_id": "ep-202", "observed_state": "observed_present", "outcome": "observed_present",
                     "evidence_limit": "current_inspection_only"},
                    component="restoration",
                ),
            )
            self.assertEqual([r for r in store.pending_effects() if r["kind"] == "restoration"], [])
            # Overall 6-episode cohort restoration incomplete because ep-200/201/203 remain text-only
            fully_restored = [ep for ep, (st, _) in restored_outcomes.items() if st == "restored"]
            self.assertEqual(fully_restored, ["ep-198", "ep-199"])
            self.assertEqual(store.episode("ep-200")["metadata"]["audio"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
