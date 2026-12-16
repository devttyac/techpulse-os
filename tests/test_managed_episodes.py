"""Tests for TP42 managed episode projection, TP39 chat read view, and TP45 backend routing."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import httpx

import src.main as app_main
from src.audio_contracts import (
    NARRATION_SCHEMA_VERSION,
    AudioArtifactRecipe,
    CueAlignmentContract,
    StoryChapterBinding,
    VersionedMainAudioArtifact,
    compute_audio_artifact_recipe_digest,
    compute_cue_alignment_digest,
    compute_versioned_main_audio_digest,
    main_audio_artifact_id,
    main_audio_metadata_to_dict,
)
from src.chat.event_contracts import ChatAttemptRecord
from src.content_availability import DOMAIN_ORDER
from src.evidence_contracts import (
    AcquisitionRecipe,
    BlockRelation,
    CompletionCheck,
    CompletionEvidence,
    DateEvidence,
    PublicationProvenance,
    SourceBlock,
    SourceLocator,
    SourceMember,
    SourceUnit,
    build_source_unit,
    source_unit_to_dict,
)
from src.generation.briefing import generate_domain_briefings
from src.generation.briefing_contracts import (
    BriefingDraft,
    BriefingSelectionInput,
    BriefingTakeawayDraft,
    InterviewAngleDraft,
    PracticalImplicationDraft,
)
from src.generation.support_contracts import (
    AtomicVerificationContext,
    AtomicVerificationResult,
    CitationRef,
    ClaimUnit,
    SUPPORT_SCHEMA_VERSION,
    T57CaseOutcome,
    T57EvaluationReceipt,
)
from src.generation.support_validator import _canonical_digest as _support_canonical_digest
from src.publication_pipeline import EPISODE_SCHEMA
from src.state_store import OperationEvent, StateStore, membership_digest


def _unique_mp3_bytes(tag: str) -> bytes:
    """Build valid 4-frame MP3 bytes with a unique SHA-256 per episode tag."""
    pad = tag.encode("ascii", errors="ignore")[:200].ljust(413, b"\x00")
    return (b"\xff\xfb\x90\x00" + (b"\x00" * 413)) * 3 + (b"\xff\xfb\x90\x00" + pad)


_MINIMAL_MP3_BYTES = _unique_mp3_bytes("default")
_FAKE_TTS_WHEEL_SHA256 = "b" * 64
_FAKE_TTS_PIN_DIGEST = "c" * 64
_FAKE_NARRATION_DIGEST = "d" * 64
_FAKE_SCRIPT_DIGEST = "e" * 64


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_t57_receipt() -> T57EvaluationReceipt:
    outcomes = (
        T57CaseOutcome("c1", "supported", True, True, "supported", "supported", True, "true_accept"),
        T57CaseOutcome("c2", "unsupported", False, False, "insufficient", "insufficient", True, "true_reject"),
        T57CaseOutcome("c3", "unstated_assumption", False, False, "insufficient", "insufficient", True, "true_reject"),
        T57CaseOutcome("c4", "qualification_losing", False, False, "insufficient", "insufficient", True, "true_reject"),
        T57CaseOutcome("c5", "wrongly_attributed", False, False, "contradicted", "contradicted", True, "true_reject"),
        T57CaseOutcome("c6", "conflicting", False, False, "contradicted", "contradicted", True, "true_reject"),
        T57CaseOutcome("c7", "irrelevant_citation", False, False, "insufficient", "insufficient", True, "true_reject"),
    )
    core = {
        "schema_version": SUPPORT_SCHEMA_VERSION,
        "evaluation_id": "t57-test-gold",
        "is_human_frozen_gold": True,
        "total_cases": 7,
        "matched_cases": 7,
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
    return T57EvaluationReceipt(
        schema_version=SUPPORT_SCHEMA_VERSION,
        evaluation_id="t57-test-gold",
        is_human_frozen_gold=True,
        total_cases=7,
        matched_cases=7,
        false_accepts=0,
        false_rejections=0,
        abstentions=0,
        all_required_categories_covered=True,
        all_cases_matched=True,
        adoption_eligible=True,
        outcomes=outcomes,
        blocking_reasons=(),
        receipt_digest=_support_canonical_digest(core),
        verdict_mismatches=0,
    )


def _make_source_unit(
    article_id: str,
    title: str,
    publisher: str,
    source_url: str,
    claim_text: str,
    caveat_text: str = "Applies only to single-region benchmarks.",
    *,
    source_kind: str = "publisher_article",
) -> SourceUnit:
    body_bytes = claim_text.encode("utf-8")
    body_sha = _sha256_bytes(body_bytes)
    if source_kind == "publisher_article":
        locator_head = SourceLocator("html", {"selector": "article > h1"})
        locator_main = SourceLocator("html", {"selector": "article > p:nth-of-type(1)"})
        locator_qual = SourceLocator("html", {"selector": "article > aside.caveat"})
        member_kind = "continuation"
        req_checks = ("identity", "structure", "body_boundary", "continuation")
        unit_scope = "full_article"
    else:
        locator_head = SourceLocator("repository", {"commit": "abc1234", "path": "docs/architecture.md", "start_line": 1, "end_line": 2})
        locator_main = SourceLocator("repository", {"commit": "abc1234", "path": "docs/architecture.md", "start_line": 10, "end_line": 18})
        locator_qual = SourceLocator("repository", {"commit": "abc1234", "path": "docs/architecture.md", "start_line": 19, "end_line": 22})
        member_kind = "file"
        req_checks = ("identity", "structure", "resolved_revision", "file_scope")
        unit_scope = "resolved_revision_docs"

    blocks = (
        SourceBlock(block_id="blk-0", kind="heading", text=title, source_locator=locator_head),
        SourceBlock(block_id="blk-1", kind="paragraph", text=claim_text, source_locator=locator_main),
        SourceBlock(
            block_id="blk-2",
            kind="qualification",
            text=caveat_text,
            source_locator=locator_qual,
            relations=(BlockRelation(relation="qualifies", target_block_id="blk-1"),),
        ),
    )
    body_sha = _sha256_bytes("\n".join(block.text for block in blocks).encode("utf-8"))
    pub = PublicationProvenance(
        publisher=publisher,
        source_url=source_url,
        events=(
            DateEvidence(
                event_type="publisher_publication",
                status="known",
                raw_value="2026-12-15T06:00:00Z",
                source_location="meta:published_time",
                precision="instant",
                offset="+00:00",
                owner=publisher,
                conflicting_values=(),
                explanation="Observed publisher header",
            ),
        ),
    )
    acq = AcquisitionRecipe(
        mode="fixture_html" if source_kind == "publisher_article" else "fixture_repo",
        client="test-harness",
        configuration_revision="rev-1",
        raw_representation_sha256=body_sha,
        decoding="utf-8",
        safe_header_evidence="content-type: text/html",
        extraction_policy_revision="pol-1",
        members=(SourceMember("m-1", member_kind, source_url, body_sha),),
    )
    comp = CompletionEvidence(
        decision_id="comp-1",
        profile_revision="prof-1",
        confirmed_complete=True,
        represented_body_sha256=body_sha,
        declared_scope=unit_scope,
        required_member_ids=("m-1",),
        observed_member_ids=("m-1",),
        checks=tuple(CompletionCheck(c, "passed", "blk-1") for c in req_checks),
    )
    return build_source_unit(
        article_id=article_id,
        source_kind=source_kind,
        unit_scope=unit_scope,
        publication=pub,
        acquisition=acq,
        completion=comp,
        blocks=blocks,
    )


def _generate_batch_for_units(
    episode_id: str,
    selections: list[tuple[SourceUnit, str, str]],
) -> dict[str, Any]:
    """Generate a validated DomainBriefingBatch using local deterministic callbacks."""
    selection_objs = tuple(
        BriefingSelectionInput(unit=u, primary_domain=dom, article_title=title)
        for u, dom, title in selections
    )

    def _draft_gen(req: Any) -> BriefingDraft:
        unit = req.unit
        main_passage = next(p for p in unit.passages if p.block_id == "blk-1")
        qual_passage = next(p for p in unit.passages if p.block_id == "blk-2")
        quote = main_passage.text
        qual_quote = qual_passage.text
        cite_main = CitationRef(
            article_id=unit.article_id,
            version_id=unit.version_id,
            passage_id=main_passage.passage_id,
            start=0,
            end=len(quote),
            quoted_span=quote,
        )
        cite_qual = CitationRef(
            article_id=unit.article_id,
            version_id=unit.version_id,
            passage_id=qual_passage.passage_id,
            start=0,
            end=len(qual_quote),
            quoted_span=qual_quote,
        )
        pub_name = unit.publication.publisher
        summary_claim = ClaimUnit(
            claim_id=f"{unit.article_id}-sum",
            claim_text=quote,
            claim_type="fact",
            citations=(cite_main, cite_qual),
            caveat_block_ids=("blk-2",),
            publisher_attribution=pub_name,
        )
        takeaway = BriefingTakeawayDraft(
            claim=ClaimUnit(
                claim_id=f"{unit.article_id}-t1",
                claim_text=quote,
                claim_type="fact",
                citations=(cite_main, cite_qual),
                caveat_block_ids=("blk-2",),
                publisher_attribution=pub_name,
            ),
            attribution_label="publisher_claim",
            caveats=(qual_quote,),
        )
        pi = PracticalImplicationDraft(
            claim=ClaimUnit(
                claim_id=f"{unit.article_id}-pi",
                claim_text=quote,
                claim_type="fact",
                citations=(cite_main, cite_qual),
                caveat_block_ids=("blk-2",),
                publisher_attribution=pub_name,
            ),
            attribution_label="publisher_claim",
            caveats=(qual_quote,),
        )
        angle = InterviewAngleDraft(
            question=f"How would you evaluate {req.article_title} in production?",
            talking_point_claims=(
                ClaimUnit(
                    claim_id=f"{unit.article_id}-ia1",
                    claim_text=quote,
                    claim_type="fact",
                    citations=(cite_main, cite_qual),
                    caveat_block_ids=("blk-2",),
                    publisher_attribution=pub_name,
                ),
            ),
            is_hypothetical=True,
            hypothetical_label="Hypothetical interview drill grounded in saved evidence.",
        )
        uncertainty_claim = ClaimUnit(
            claim_id=f"{unit.article_id}-unc",
            claim_text=qual_quote,
            claim_type="fact",
            citations=(cite_qual,),
            caveat_block_ids=(),
            publisher_attribution=pub_name,
        )
        return BriefingDraft(
            summary_claim=summary_claim,
            takeaways=(takeaway,),
            practical_implication=pi,
            interview_angle=angle,
            uncertainty_claims=(uncertainty_claim,),
        )

    def _verifier(ctx: AtomicVerificationContext) -> AtomicVerificationResult:
        return AtomicVerificationResult(
            claim_id=ctx.claim.claim_id,
            verdict="supported",
            exact_evidence_spans=tuple(c.quoted_span for c in ctx.claim.citations),
        )

    batch = generate_domain_briefings(
        episode_id,
        selection_objs,
        _draft_gen,
        _verifier,
        generator_id="test-gen-v1",
        validator_id="test-val-v1",
        t57_receipt=_make_t57_receipt(),
        require_human_frozen_t57=True,
    )
    return asdict(batch)


def _make_main_audio_artifact(
    episode_id: str,
    units: list[SourceUnit],
    primary_domain: str = "sec",
    presenter: str = "Avery Lin",
    audio_bytes: bytes | None = None,
) -> tuple[VersionedMainAudioArtifact, dict[str, Any]]:
    if audio_bytes is None:
        audio_bytes = _unique_mp3_bytes(episode_id)
    content_sha = _sha256_bytes(audio_bytes)
    first = units[0]
    p1 = next(p for p in first.passages if p.block_id == "blk-1")
    chapter = StoryChapterBinding(
        story_id="story-1",
        primary_domain=primary_domain,
        chapter_title="Opening Technical Story",
        segment_range=(0, 1),
        cited_versions=tuple((u.article_id, u.version_id) for u in units),
        citations=(
            CitationRef(
                article_id=first.article_id,
                version_id=first.version_id,
                passage_id=p1.passage_id,
                start=0,
                end=len(p1.text),
                quoted_span=p1.text,
            ),
        ),
        publisher_urls=tuple(u.publication.source_url for u in units),
        measured_start_seconds=0.0,
    )
    recipe_fields = {
        "schema_version": 1,
        "episode_id": episode_id,
        "version_tag": "v1",
        "script_digest": _FAKE_SCRIPT_DIGEST,
        "narration_recipe_digest": _FAKE_NARRATION_DIGEST,
        "bound_unit_versions": tuple((u.article_id, u.version_id) for u in units),
        "presenter_name": presenter,
        "voice_id": "voice-en-sg-1",
        "tts_pin_digest": _FAKE_TTS_PIN_DIGEST,
        "tts_package_name": "piper-tts",
        "tts_package_version": "1.2.0",
        "tts_wheel_sha256": _FAKE_TTS_WHEEL_SHA256,
        "audio_format": "mp3",
        "content_sha256": content_sha,
        "byte_length": len(audio_bytes),
        "measured_duration_seconds": 65.5,
        "segment_digests": (("seg-1", _sha256_bytes(b"seg-1"), 65.5),),
    }
    recipe_draft = AudioArtifactRecipe(**recipe_fields, recipe_digest="")
    recipe_digest = compute_audio_artifact_recipe_digest(recipe_draft)
    recipe = replace(recipe_draft, recipe_digest=recipe_digest)

    cue_contract = CueAlignmentContract(
        schema_version=NARRATION_SCHEMA_VERSION,
        episode_id=episode_id,
        script_digest=_FAKE_SCRIPT_DIGEST,
        recipe_digest=_FAKE_NARRATION_DIGEST,
        status="measured_aligned",
        seeks_enabled=True,
        chapters=(chapter,),
        measured_total_duration_seconds=65.5,
        timing_source="measured_segment_audio",
        unestablished_reason=None,
    )
    cue_digest = compute_cue_alignment_digest(cue_contract)

    art_id = main_audio_artifact_id(episode_id, "v1")
    art_draft = VersionedMainAudioArtifact(
        schema_version=1,
        artifact_id=art_id,
        artifact_kind="main_audio",
        episode_id=episode_id,
        version_tag="v1",
        content_sha256=content_sha,
        byte_length=len(audio_bytes),
        measured_duration_seconds=65.5,
        duration_display="01:05",
        recipe=recipe,
        cue_contract=cue_contract,
        cue_contract_digest=cue_digest,
        artifact_digest="",
    )
    artifact = replace(art_draft, artifact_digest=compute_versioned_main_audio_digest(art_draft))
    return artifact, main_audio_metadata_to_dict(artifact)


def _store_source_unit(store: StateStore, unit: SourceUnit) -> str:
    raw_bytes = "\n".join(b.text for b in unit.blocks).encode("utf-8")
    store.put_artifact(
        "source-raw:" + unit.version_id,
        "source-representation-v1",
        raw_bytes,
        {
            "kind": "source-representation-v1",
            "version_id": unit.version_id,
            "ordinal": "raw",
            "identity": "raw",
            "digest": unit.acquisition.raw_representation_sha256,
        },
    )
    for idx, member in enumerate(unit.acquisition.members):
        store.put_artifact(
            f"source-member:{unit.version_id}:{idx}",
            "source-representation-v1",
            raw_bytes,
            {
                "kind": "source-representation-v1",
                "version_id": unit.version_id,
                "ordinal": idx,
                "identity": member.member_id,
                "digest": member.sha256,
            },
        )
    aid = "source-unit:" + unit.version_id
    body = json.dumps(
        source_unit_to_dict(unit),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    store.put_artifact(
        aid,
        "complete-source-unit-v1",
        body,
        {
            "schema_version": 1,
            "kind": "complete-source-unit-v1",
            "version_id": unit.version_id,
            "article_id": unit.article_id,
        },
    )
    return aid


def _publish_managed_episode(
    state_root: Path,
    episode_id: str,
    units: list[SourceUnit],
    *,
    title: str,
    date_str: str = "2026-12-16",
    presenter: str = "Avery Lin",
    include_briefings: bool = True,
    include_audio: bool = True,
    corrupt_audio_bytes: bool = False,
    extra_metadata: dict[str, Any] | None = None,
    audited: bool = True,
) -> None:
    artifact_ids: list[str] = []
    coverage_keys: list[str] = []
    ctx = StateStore.open(state_root) if (state_root / "state.sqlite3").is_file() else StateStore.create(state_root)
    with ctx as store:
        for u in units:
            aid = _store_source_unit(store, u)
            artifact_ids.append(aid)
            coverage_keys.append(f"cov:{u.article_id}")

        meta: dict[str, Any] = {
            "id": episode_id,
            "episode_number": int(episode_id.split("-")[1]),
            "schema": EPISODE_SCHEMA,
            "title": title,
            "summary": f"Managed summary for {episode_id}",
            "date": date_str,
            "presenter": presenter,
            "timezone_id": "Asia/Singapore",
            "window": {
                "timezone_id": "Asia/Singapore",
                "local_date": date_str,
                "start_utc": f"{date_str}T00:00:00Z",
                "end_utc": f"{date_str}T23:59:59Z",
            },
            "run_id": f"run-{episode_id}",
            "settings_revision": 2,
            "article_version_ids": [u.version_id for u in units],
        }

        if include_briefings and units:
            batch_dict = _generate_batch_for_units(
                episode_id,
                [(u, "sec" if i == 0 else "ai", u.blocks[0].text) for i, u in enumerate(units)],
            )
            batch_bytes = json.dumps(batch_dict, sort_keys=True).encode("utf-8")
            batch_aid = f"briefing-batch:{episode_id}:v1"
            store.put_artifact(batch_aid, "briefings", batch_bytes, {"episode_id": episode_id})
            artifact_ids.append(batch_aid)

        if include_audio and units:
            ep_audio_bytes = _unique_mp3_bytes(episode_id)
            audio_art, audio_meta = _make_main_audio_artifact(
                episode_id, units, presenter=presenter, audio_bytes=ep_audio_bytes
            )
            payload = b"CORRUPT-MP3" if corrupt_audio_bytes else ep_audio_bytes
            store.put_artifact(audio_art.artifact_id, "main_audio", payload, audio_meta)
            artifact_ids.append(audio_art.artifact_id)
            meta["audio"] = {
                "status": "available",
                "artifact_id": audio_art.artifact_id,
                "reason": None,
            }
            meta["cue_contract"] = {"script_digest": _FAKE_SCRIPT_DIGEST}
        else:
            meta["audio"] = {"status": "unavailable", "reason": "Audio not generated"}

        if extra_metadata:
            meta.update(extra_metadata)

        if audited:
            encoded_meta = json.dumps(meta, sort_keys=True, separators=(",", ":"), allow_nan=False)
            event = OperationEvent.build(
                "publication",
                f"publication-run-{episode_id}",
                "result",
                {
                    "outcome": "committed",
                    "episode_id": episode_id,
                    "evidence_digest": membership_digest(artifact_ids),
                    "coverage_digest": membership_digest(coverage_keys),
                    "episode_revision": hashlib.sha256(encoded_meta.encode()).hexdigest(),
                    "evidence_count": len(artifact_ids),
                    "coverage_count": len(coverage_keys),
                },
                component="publisher",
                context=None,
            )
            store.publish_episode_audited(episode_id, artifact_ids, coverage_keys, meta, event)
        else:
            store.publish_episode(episode_id, artifact_ids, coverage_keys, meta)


def _write_legacy_episode(episodes_dir: Path, episode_id: str, title: str, date_str: str = "2026-12-10") -> None:
    episodes_dir.mkdir(parents=True, exist_ok=True)
    ep_num = int(episode_id.split("-")[1])
    payload = {
        "id": episode_id,
        "episode_number": ep_num,
        "title": title,
        "summary": f"Legacy summary for {episode_id}",
        "date": date_str,
        "audio_url": "",
        "hosts": "Legacy Host A & Host B",
        "chapters": [],
        "briefings": {dom: [] for dom in DOMAIN_ORDER},
    }
    (episodes_dir / f"{episode_id}.json").write_text(json.dumps(payload), encoding="utf-8")


async def _run_async(coro):
    return await coro


def test_managed_episodes_list_projection_merge_sorting_and_isolation():
    async def scenario():
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            episodes_dir = root / "episodes"

            u208 = _make_source_unit("art-208", "Zero Trust Mesh", "CloudPub", "https://example.com/208", "Zero trust mesh isolates lateral calls.")
            u209 = _make_source_unit("art-209", "Retired Draft", "CloudPub", "https://example.com/209", "Retired episode article.")
            u210 = _make_source_unit("art-210", "Agent Sandbox Controls", "SecPub", "https://example.com/210", "Sandboxed tools constrain network egress.")
            u211 = _make_source_unit("art-211", "Corrupt Sibling", "SecPub", "https://example.com/211", "Corrupt blob isolation check.")

            _publish_managed_episode(state_root, "ep-208", [u208], title="Managed Ep 208")
            _publish_managed_episode(state_root, "ep-209", [u209], title="Managed Ep 209")
            _publish_managed_episode(state_root, "ep-210", [u210], title="Managed Ep 210")
            _publish_managed_episode(state_root, "ep-211", [u211], title="Managed Ep 211")

            # Retire ep-209 and corrupt ep-211's saved SourceUnit blob on disk.
            with StateStore.open(state_root) as store:
                store.plan_lifecycle_retirement("ep-209")
                corrupt_path = store.artifact_file(f"source-unit:{u211.version_id}")
                corrupt_path.write_bytes(b"corrupt-source-unit-payload")

            # Legacy shadow files for ep-208 (shadowed by active managed) and ep-209 (shadowed by retired managed), plus ep-150.
            _write_legacy_episode(episodes_dir, "ep-208", "Stale Legacy 208")
            _write_legacy_episode(episodes_dir, "ep-209", "Stale Legacy 209")
            _write_legacy_episode(episodes_dir, "ep-150", "Retained Legacy 150")

            with (
                patch.object(app_main, "STORAGE_DIR", str(root)),
                patch.object(app_main, "EPISODES_DIR", str(episodes_dir)),
                patch.object(app_main, "AUDIO_DIR", str(root / "audio")),
            ):
                transport = httpx.ASGITransport(app=app_main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    r = await client.get("/api/episodes")
                    assert r.status_code == 200
                    items = r.json()["episodes"]
                    ids = [item["id"] for item in items]
                    assert ids == ["ep-211", "ep-210", "ep-208", "ep-150"]
                    assert "ep-209" not in ids

                    ep210 = items[1]
                    assert ep210["title"] == "Managed Ep 210", ep210
                    assert ep210["is_managed"] is True
                    assert ep210["hosts"] is None
                    assert ep210["presenter"] == "Avery Lin"
                    assert ep210["timezone_id"] == "Asia/Singapore"
                    assert ep210["article_count"] == 1
                    assert ep210["evidence_status"] == "available"
                    assert ep210["lifecycle_state"]["status"] == "active"
                    assert ep210["audit_state"]["publication_audit"] == "recorded"
                    assert "source_units" not in ep210
                    assert "briefings_by_domain" not in ep210

                    ep208 = items[2]
                    assert ep208["title"] == "Managed Ep 208"
                    assert ep208["is_managed"] is True

                    ep211 = items[0]
                    assert ep211["evidence_status"] == "unavailable"

                    ep150 = items[3]
                    assert ep150["title"] == "Retained Legacy 150"
                    assert "briefings" in ep150

                    # Retired managed episode must not fall back to legacy JSON.
                    r_ret = await client.get("/api/episodes/ep-209")
                    assert r_ret.status_code == 200
                    ret_detail = r_ret.json()
                    assert ret_detail["is_managed"] is True
                    assert ret_detail["lifecycle_state"]["retired"] is True
                    assert ret_detail["audio_url"] == ""
                    assert ret_detail["audio_availability"]["podcast"]["status"] == "unavailable"

                    # Sibling corrupt ep-211 fails closed with 409 and never falls back to ep-142.
                    r_bad = await client.get("/api/episodes/ep-211")
                    assert r_bad.status_code == 409
                    assert "ep-142" not in r_bad.text

    asyncio.run(scenario())


def test_managed_episode_detail_full_projection_and_joins():
    async def scenario():
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            u_html = _make_source_unit(
                "art-301a",
                "SPIFFE Workload Identity",
                "EngBlog",
                "https://example.com/spiffe",
                "SPIFFE assigns cryptographic SVID identities to workloads.",
                source_kind="publisher_article",
            )
            u_repo = _make_source_unit(
                "art-301b",
                "Policy Engine Repo",
                "GitHub",
                "https://github.com/org/policy-engine",
                "OPA bundles enforce declarative admission controls.",
                source_kind="repository",
            )
            _publish_managed_episode(state_root, "ep-301", [u_html, u_repo], title="Full Managed 301")

            with (
                patch.object(app_main, "STORAGE_DIR", str(root)),
                patch.object(app_main, "EPISODES_DIR", str(root / "episodes")),
                patch.object(app_main, "AUDIO_DIR", str(root / "audio")),
            ):
                transport = httpx.ASGITransport(app=app_main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    r = await client.get("/api/episodes/ep-301")
                    assert r.status_code == 200, r.text
                    body = r.json()

                    assert body["id"] == "ep-301"
                    assert body["is_managed"] is True
                    assert body["presenter"] == "Avery Lin"
                    assert body["hosts"] is None
                    assert body["cue_alignment_status"] == "measured_aligned"
                    assert body["seeks_enabled"] is True
                    assert body["audio_url"] == "/audio/ep-301.mp3"
                    assert body["audio_availability"]["podcast"]["status"] == "available"
                    assert len(body["chapters"]) == 1
                    assert body["chapters"][0]["measured_start_seconds"] == 0.0
                    assert body["chapters"][0]["seconds"] == 0.0

                    assert len(body["source_units"]) == 2
                    p0 = body["source_units"][0]["passages"][1]
                    assert p0["source_locator"]["kind"] == "html"
                    assert "article > p" in p0["locator_summary"]
                    assert len(p0["qualifying_blocks"]) >= 1
                    assert p0["passage_id"] in body["passages_by_id"]

                    assert len(body["briefing_jobs"]) == 2
                    assert len(body["briefings_by_domain"]["sec"]) == 1
                    assert len(body["briefings_by_domain"]["ai"]) == 1
                    assert len(body["practice_cards"]) == 2, (
                        body["practice_cards"],
                        [(j["status"], j.get("failure_reason")) for j in body["briefing_jobs"]],
                    )
                    assert body["practice_cards"][0]["is_hypothetical"] is True
                    assert "Hypothetical" in body["practice_cards"][0]["hypothetical_label"]

                    assert body["content_availability"]["domains"]["sec"]["status"] == "available"
                    assert body["content_availability"]["domains"]["gov"]["status"] == "no_selected_articles"
                    assert body["lifecycle_state"]["status"] == "active"
                    assert body["audit_state"]["publication_audit"] == "recorded"

                    # Audio and export ZIP work cleanly for the same bound units.
                    r_audio = await client.get("/audio/ep-301.mp3")
                    assert r_audio.status_code == 200
                    assert r_audio.content == _unique_mp3_bytes("ep-301")

                    r_zip = await client.get(body["export_zip_url"])
                    assert r_zip.status_code == 200
                    assert "application/zip" in r_zip.headers.get("content-type", "")

    asyncio.run(scenario())


def test_managed_episode_fail_closed_and_audio_degradation():
    async def scenario():
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            u1 = _make_source_unit("art-302", "Degraded Audio Episode", "EngBlog", "https://example.com/302", "Articles remain readable when audio corrupts.")
            _publish_managed_episode(
                state_root,
                "ep-302",
                [u1],
                title="Degraded Audio 302",
                corrupt_audio_bytes=True,
                extra_metadata={
                    "chapters": [
                        {
                            "story_id": "s1",
                            "primary_domain": "sec",
                            "title": "Chapter One",
                            "cited_versions": [[u1.article_id, u1.version_id]],
                            "citations": [],
                            "publisher_urls": [u1.publication.source_url],
                            "seconds": 12.0,
                        }
                    ]
                },
            )

            # Corrupt hosts metadata must fail closed with 409 in managed episode.
            u_hosts = _make_source_unit("art-304", "Legacy Hosts Forbidden", "EngBlog", "https://example.com/304", "Single presenter required.")
            _publish_managed_episode(
                state_root,
                "ep-304",
                [u_hosts],
                title="Bad Hosts",
                include_audio=False,
                extra_metadata={"hosts": "Host A & Host B"},
            )

            # Mismatched article_version_ids must fail closed with 409.
            u_ver = _make_source_unit("art-305", "Version Mismatch", "EngBlog", "https://example.com/305", "Join validation check.")
            _publish_managed_episode(
                state_root,
                "ep-305",
                [u_ver],
                title="Version Mismatch",
                include_briefings=False,
                include_audio=False,
                extra_metadata={"article_version_ids": ["f" * 64]},
            )

            # Unbacked practice card must fail closed with 409.
            u_card = _make_source_unit("art-306", "Bad Card", "EngBlog", "https://example.com/306", "Card validation check.")
            _publish_managed_episode(
                state_root,
                "ep-306",
                [u_card],
                title="Bad Card",
                include_audio=False,
                extra_metadata={"practice_cards": [{"card_id": "fake-card", "episode_id": "ep-306"}]},
            )

            # Briefing citing foreign article/version must fail closed with 409.
            u_foreign = _make_source_unit("art-307", "Foreign Citation", "EngBlog", "https://example.com/307", "Foreign join test.")
            foreign_batch = _generate_batch_for_units(
                "ep-307",
                [(u1, "sec", "Wrong Unit")],
            )
            _publish_managed_episode(
                state_root,
                "ep-307",
                [u_foreign],
                title="Foreign Citation",
                include_briefings=False,
                include_audio=False,
                extra_metadata={"briefing_batch": foreign_batch},
            )

            with (
                patch.object(app_main, "STORAGE_DIR", str(root)),
                patch.object(app_main, "EPISODES_DIR", str(root / "episodes")),
                patch.object(app_main, "AUDIO_DIR", str(root / "audio")),
            ):
                transport = httpx.ASGITransport(app=app_main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    # Corrupt audio leaves articles and briefings readable, but suppresses audio & seeks.
                    r_deg = await client.get("/api/episodes/ep-302")
                    assert r_deg.status_code == 200
                    deg = r_deg.json()
                    assert len(deg["source_units"]) == 1
                    assert len(deg["briefing_jobs"]) == 1
                    assert deg["audio_url"] == ""
                    assert deg["audio_availability"]["podcast"]["status"] == "unavailable"
                    assert deg["seeks_enabled"] is False
                    assert deg["cue_alignment_status"] == "unmeasured_pending_audio"
                    assert deg["chapters"][0]["seconds"] is None

                    for bad_id in ("ep-304", "ep-305", "ep-306", "ep-307"):
                        r_bad = await client.get(f"/api/episodes/{bad_id}")
                        assert r_bad.status_code == 409, f"{bad_id} returned {r_bad.status_code}: {r_bad.text}"

    asyncio.run(scenario())


def test_managed_episode_lifecycle_tombstones_and_retired_media():
    async def scenario():
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            u = _make_source_unit("art-303", "Retire Media", "EngBlog", "https://example.com/303", "Media tombstones tracked explicitly.")
            _publish_managed_episode(state_root, "ep-303", [u], title="Retire 303")
            with StateStore.open(state_root) as store:
                store.plan_lifecycle_retirement("ep-303")

            with (
                patch.object(app_main, "STORAGE_DIR", str(root)),
                patch.object(app_main, "EPISODES_DIR", str(root / "episodes")),
                patch.object(app_main, "AUDIO_DIR", str(root / "audio")),
            ):
                transport = httpx.ASGITransport(app=app_main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    r_detail = await client.get("/api/episodes/ep-303")
                    assert r_detail.status_code == 200
                    d = r_detail.json()
                    assert d["lifecycle_state"]["retired"] is True
                    assert d["lifecycle_state"]["cleanup_incomplete"] is True
                    assert d["lifecycle_state"]["reconciliation_required"] is True
                    assert len(d["lifecycle_state"]["pending_tombstones"]) >= 1
                    assert d["audit_state"]["lifecycle_audit"] == "incomplete_pending_reconciliation"
                    assert d["audio_url"] == ""
                    assert d["audio_availability"]["podcast"]["status"] == "unavailable"

                    r_media = await client.get("/audio/ep-303.mp3")
                    assert r_media.status_code == 404

    asyncio.run(scenario())


def test_episode_chat_history_endpoint_and_auth():
    async def scenario():
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "state"
            u = _make_source_unit("art-401", "Chat Grounding", "EngBlog", "https://example.com/401", "Bounded memory checks require explicit proofs.")
            _publish_managed_episode(state_root, "ep-401", [u], title="Chat Episode 401", include_audio=False)
            p1 = next(p for p in u.passages if p.block_id == "blk-1")

            with StateStore.open(state_root) as store:
                rec1 = ChatAttemptRecord(
                    attempt_id="att-401-1",
                    request_id="req-401-1",
                    attempt_number=1,
                    episode_id="ep-401",
                    client_idempotency_key="idem-1",
                    request_digest="a" * 64,
                    question="What do bounded memory checks require?",
                    settings_revision=1,
                    registry_revision=1,
                    credential_revision="cred-1",
                    state="started",
                    generation=1,
                    terminal_reason=None,
                    created_at_utc="2026-12-16T09:00:00Z",
                    terminal_at_utc=None,
                    answer_json=None,
                    answer_digest=None,
                    finish_reason=None,
                    actual_provider=None,
                    actual_model=None,
                    usage_json=None,
                    actual_cost_usd=None,
                )
                store.begin_chat_attempt(asdict(rec1))
                store.append_chat_event(
                    "att-401-1",
                    1,
                    2,
                    "provider_summary",
                    "provider_summary",
                    "ok",
                    "model_selected",
                    "Checking citations in saved passage",
                    "2026-12-16T09:00:01Z",
                )
                ans_digest_1 = _sha256_bytes(b"ans-401-1")
                answer_payload = {
                    "attempt_id": "att-401-1",
                    "request_id": "req-401-1",
                    "episode_id": "ep-401",
                    "status": "validated",
                    "answer_digest": ans_digest_1,
                    "question": "What do bounded memory checks require?",
                    "answer_text": "Bounded memory checks require explicit proofs.",
                    "bound_unit_versions": [[u.article_id, u.version_id]],
                    "cited_article_ids": [u.article_id],
                    "cited_version_ids": [u.version_id],
                    "cited_passages": [p1.passage_id],
                    "claims": [
                        {
                            "claim_id": "c-1",
                            "claim_text": "Bounded memory checks require explicit proofs.",
                            "claim_type": "fact",
                            "citations": [
                                {
                                    "article_id": u.article_id,
                                    "version_id": u.version_id,
                                    "passage_id": p1.passage_id,
                                    "start": 0,
                                    "end": len(p1.text),
                                    "quoted_span": p1.text,
                                }
                            ],
                        }
                    ],
                    "explanation": {
                        "evidence_support": [p1.text],
                        "interpretation": "Directly stated in saved passage.",
                        "uncertainty": "No additional uncertainty.",
                        "derived_from_thought_summary": False,
                    },
                }
                encoded_answer = json.dumps(answer_payload, sort_keys=True)
                store.finish_chat_attempt(
                    "att-401-1",
                    1,
                    answer_json=encoded_answer,
                    answer_digest=ans_digest_1,
                    finish_reason="stop",
                    actual_provider="google",
                    actual_model="gemini-test",
                    usage_json=json.dumps({"input_tokens": 120, "output_tokens": 24}),
                    actual_cost_usd="0.0002",
                    observed_at_utc="2026-12-16T09:00:02Z",
                )

                # Second open attempt without terminal completion.
                rec2 = ChatAttemptRecord(
                    attempt_id="att-401-2",
                    request_id="req-401-2",
                    attempt_number=2,
                    episode_id="ep-401",
                    client_idempotency_key="idem-2",
                    request_digest="b" * 64,
                    question="Pending follow-up question?",
                    settings_revision=1,
                    registry_revision=1,
                    credential_revision="cred-1",
                    state="started",
                    generation=1,
                    terminal_reason=None,
                    created_at_utc="2026-12-16T09:01:00Z",
                    terminal_at_utc=None,
                    answer_json=None,
                    answer_digest=None,
                    finish_reason=None,
                    actual_provider=None,
                    actual_model=None,
                    usage_json=None,
                    actual_cost_usd=None,
                )
                store.begin_chat_attempt(asdict(rec2))

            with (
                patch.dict(os.environ, {"API_SECRET_KEY": "test-secret-key-12345"}),
                patch.object(app_main, "STORAGE_DIR", str(root)),
                patch.object(app_main, "EPISODES_DIR", str(root / "episodes")),
                patch.object(app_main, "AUDIO_DIR", str(root / "audio")),
            ):
                transport = httpx.ASGITransport(app=app_main.app)
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                    # Unauthenticated fails closed with 401.
                    r_unauth = await client.get("/api/episodes/ep-401/chat")
                    assert r_unauth.status_code == 401

                    headers = {"X-API-Key": "test-secret-key-12345"}
                    r_unknown = await client.get("/api/episodes/ep-999/chat", headers=headers)
                    assert r_unknown.status_code == 404, r_unknown.text

                    r_chat = await client.get("/api/episodes/ep-401/chat", headers=headers)
                    assert r_chat.status_code == 200
                    data = r_chat.json()
                    assert data["episode_id"] == "ep-401"
                    assert data["history_complete"] is True
                    assert len(data["completed_turns"]) == 1
                    turn = data["completed_turns"][0]
                    assert turn["answer_explanation"]["interpretation"] == "Directly stated in saved passage."
                    assert turn["actual_cost_usd"] == "0.0002"
                    assert turn["usage"]["input_tokens"] == 120
                    assert len(data["open_attempts"]) == 1
                    assert data["open_attempts"][0]["attempt_id"] == "att-401-2"
                    assert len(data["attempts"]) == 2
                    assert "sk-secret" not in r_chat.text
                    assert data["events_by_attempt"]["att-401-1"][1]["kind"] == "provider_summary"
                    from src.episode_projection import _scrub_text
                    assert "[redacted]" in _scrub_text("tok sk-secretvalue1234567890")
                    assert "[redacted]" in _scrub_text("key AIzaSyTestValue1234567890123456")

                    # Foreign passage citation in a completed turn marks history_complete False and drops ungrounded turn.
                    with StateStore.open(state_root) as store:
                        bad_digest = _sha256_bytes(b"bad-ans-401-3")
                        bad_answer = json.dumps({
                            "attempt_id": "att-401-3",
                            "request_id": "req-401-3",
                            "episode_id": "ep-401",
                            "status": "validated",
                            "answer_digest": bad_digest,
                            "question": "Spoofed citation?",
                            "answer_text": "Spoofed",
                            "bound_unit_versions": [[u.article_id, u.version_id]],
                            "claims": [
                                {
                                    "claim_id": "c-bad",
                                    "claim_text": "Spoofed",
                                    "claim_type": "fact",
                                    "citations": [
                                        {
                                            "article_id": u.article_id,
                                            "version_id": u.version_id,
                                            "passage_id": "nonexistent-passage",
                                            "start": 0,
                                            "end": 5,
                                            "quoted_span": "Bound",
                                        }
                                    ],
                                }
                            ],
                        })
                        store.begin_chat_attempt(
                            asdict(
                                ChatAttemptRecord(
                                    attempt_id="att-401-3",
                                    request_id="req-401-3",
                                    attempt_number=3,
                                    episode_id="ep-401",
                                    client_idempotency_key="idem-3",
                                    request_digest="c" * 64,
                                    question="Spoofed citation?",
                                    settings_revision=1,
                                    registry_revision=1,
                                    credential_revision="cred-1",
                                    state="started",
                                    generation=1,
                                    terminal_reason=None,
                                    created_at_utc="2026-12-16T09:02:00Z",
                                    terminal_at_utc=None,
                                    answer_json=None,
                                    answer_digest=None,
                                    finish_reason=None,
                                    actual_provider=None,
                                    actual_model=None,
                                    usage_json=None,
                                    actual_cost_usd=None,
                                )
                            )
                        )
                        store.finish_chat_attempt(
                            "att-401-3",
                            1,
                            answer_json=bad_answer,
                            answer_digest=bad_digest,
                            finish_reason="stop",
                            actual_provider="google",
                            actual_model="gemini-test",
                            usage_json=json.dumps({"input_tokens": 10, "output_tokens": 2}),
                            actual_cost_usd="0.0001",
                            observed_at_utc="2026-12-16T09:02:01Z",
                        )

                    r_bad_turn = await client.get("/api/episodes/ep-401/chat", headers=headers)
                    assert r_bad_turn.status_code == 200
                    bad_data = r_bad_turn.json()
                    assert bad_data["history_complete"] is False
                    assert len(bad_data["completed_turns"]) == 1

    asyncio.run(scenario())


def test_chat_request_requires_episode_id_and_static_mount():
    assert app_main.ChatRequest.model_fields["episode_id"].is_required() is True

    async def scenario():
        with patch.dict(os.environ, {"API_SECRET_KEY": "test-secret-key-12345"}):
            headers = {"X-API-Key": "test-secret-key-12345"}
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r_missing = await client.post("/api/chat", json={"query": "Explain SPIFFE"}, headers=headers)
                assert r_missing.status_code == 422

                r_unknown = await client.post(
                    "/api/chat", json={"query": "Explain SPIFFE", "episode_id": "unknown"}, headers=headers
                )
                assert r_unknown.status_code == 422

                r_blank = await client.post(
                    "/api/chat", json={"query": "Explain SPIFFE", "episode_id": "   "}, headers=headers
                )
                assert r_blank.status_code == 422

                r_valid = await client.post(
                    "/api/chat", json={"query": "Explain SPIFFE", "episode_id": "ep-301"}, headers=headers
                )
                assert r_valid.status_code == 503
                assert "not approved" in r_valid.json()["detail"]

                r_static = await client.get("/static/favicon.svg")
                assert r_static.status_code == 200

                r_health = await client.get("/healthz")
                assert r_health.status_code == 200

                r_auth_status = await client.get("/auth/status")
                assert r_auth_status.status_code == 200

                r_feed = await client.get("/feed.xml")
                assert r_feed.status_code in (200, 404, 410)

    asyncio.run(scenario())


def test_read_episode_chat_history_rejects_non_dict_answer_json():
    from src.chat.contracts import ChatTurn
    from src.chat.event_contracts import ChatConversationView
    import src.episode_projection as ep_proj

    with TemporaryDirectory() as tmp:
        state_root = Path(tmp) / "state"
        u = _make_source_unit("art-402", "NonDict Guard", "EngBlog", "https://example.com/402", "Guard test body.")
        _publish_managed_episode(state_root, "ep-402", [u], title="Chat Guard 402", include_audio=False)

        synthetic_turn = ChatTurn(
            turn_id="att-402-1",
            episode_id="ep-402",
            question="Test?",
            answer="Ok",
            completed=True,
            turn_index=1,
        )
        synthetic_view = ChatConversationView(
            episode_id="ep-402",
            completed_turns=(synthetic_turn,),
            open_attempts=(),
            events=(),
            history_complete=True,
        )
        raw_row = {
            "attempt_id": "att-402-1",
            "request_id": "req-402-1",
            "attempt_number": 1,
            "episode_id": "ep-402",
            "client_idempotency_key": "idem-402",
            "question": "Test?",
            "state": "complete",
            "generation": 2,
            "terminal_reason": "validated",
            "created_at_utc": "2026-12-16T09:00:00Z",
            "terminal_at_utc": "2026-12-16T09:00:02Z",
            "actual_provider": "google",
            "actual_model": "gemini-test",
            "finish_reason": "stop",
            "usage_json": None,
            "actual_cost_usd": "0.0001",
            "settings_revision": 1,
            "registry_revision": 1,
            "credential_revision": "cred-1",
            "answer_json": "[]",
        }
        with (
            patch.object(ep_proj, "read_chat_conversation", return_value=synthetic_view),
            patch.object(StateStore, "read_chat_attempts", return_value=[raw_row]),
        ):
            payload, managed = ep_proj.read_episode_chat_history(state_root, "ep-402")
            assert managed is True
            assert payload["history_complete"] is False
            assert payload["completed_turns"] == []


if __name__ == "__main__":
    test_managed_episodes_list_projection_merge_sorting_and_isolation()
    print("✓ managed episodes list projection, merge, sorting, and sibling isolation")
    test_managed_episode_detail_full_projection_and_joins()
    print("✓ managed episode detail full projection, chapters, briefings, practice cards, audio, and export")
    test_managed_episode_fail_closed_and_audio_degradation()
    print("✓ managed episode fail-closed checks and TP22 audio corruption degradation")
    test_managed_episode_lifecycle_tombstones_and_retired_media()
    print("✓ managed episode lifecycle tombstones and retired media suppression")
    test_episode_chat_history_endpoint_and_auth()
    print("✓ managed episode chat history read view, auth, secret scrubbing, and grounding checks")
    test_chat_request_requires_episode_id_and_static_mount()
    print("✓ ChatRequest required episode_id and /static mount")
    test_read_episode_chat_history_rejects_non_dict_answer_json()
    print("✓ read_episode_chat_history fails closed on non-dict answer_json")
    print("ALL MANAGED EPISODE TESTS PASSED")
