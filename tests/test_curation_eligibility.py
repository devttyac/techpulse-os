"""Unit tests for TP12 / AC-TP12 curation eligibility and coverage manifest."""

from dataclasses import replace
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.curation import (
    CANDIDATE_SCHEMA_VERSION,
    DEFAULT_EVALUATION_CANDIDATE_SPEC,
    DOMAIN_POLICY_REVISION,
    EIGHT_DOMAINS,
    CandidateResourceEnvelope,
    DiscoveryProvenance,
    LocalCandidateBinding,
    domain_ids,
    domain_policy_digest,
    evaluate_curation_batch,
    get_domain_definition,
    prepare_curation_input,
    validate_candidate_binding,
)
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
    TableCell,
    TableGrid,
    build_source_unit,
)
from src.run_coordinator import capture_zone_rules, frozen_window
from src.synthesizer import DOMAIN_ORDER, prepare_curation_eligibility_inputs


FIXTURE_PATH = ROOT / "tests" / "fixtures" / "tp12_cases.json"
_REQUIRED_CHECKS_BY_KIND = {
    "publisher_article": ("identity", "body_boundary", "continuation", "structure"),
    "technical_documentation": ("identity", "page_set", "structure"),
    "research_paper": ("identity", "all_pages", "structure", "visual_meaning"),
    "repository": ("identity", "resolved_revision", "file_scope", "structure"),
    "discussion": ("identity", "cursor_coverage", "membership_stability", "structure"),
    "publisher_transcript": ("identity", "media_identity", "speech_coverage", "visual_context", "structure"),
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _build_candidate(spec: dict) -> LocalCandidateBinding:
    return LocalCandidateBinding(
        schema_version=spec["schema_version"],
        candidate_id=spec["candidate_id"],
        model_id=spec["model_id"],
        pinned_revision=spec["pinned_revision"],
        artifact_sha256=spec["artifact_sha256"],
        license_spdx=spec["license_spdx"],
        license_reviewed=spec["license_reviewed"],
        runtime_package=spec["runtime_package"],
        runtime_version=spec["runtime_version"],
        inference_mode=spec["inference_mode"],
        max_context_tokens=spec["max_context_tokens"],
        reserved_overhead_tokens=spec["reserved_overhead_tokens"],
        resources=CandidateResourceEnvelope(**spec["resources"]),
        evaluation_status=spec["evaluation_status"],
        production_adopted=spec["production_adopted"],
        paid_fallback_allowed=spec["paid_fallback_allowed"],
    )


def _make_unit(
    *,
    article_id: str,
    source_kind: str,
    unit_scope: str,
    publisher: str,
    source_url: str,
    events: tuple[DateEvidence, ...],
    blocks: tuple[SourceBlock, ...],
    members: tuple[SourceMember, ...] = (),
    check_overrides: dict[str, CompletionCheck] | None = None,
) -> SourceUnit:
    body = "\n".join(block.text for block in blocks)
    required_ids = tuple(member.member_id for member in members)
    checks = []
    for check_id in _REQUIRED_CHECKS_BY_KIND[source_kind]:
        if check_overrides and check_id in check_overrides:
            checks.append(check_overrides[check_id])
        else:
            checks.append(CompletionCheck(check_id, "passed", f"ref:{check_id}:ok"))
    return build_source_unit(
        article_id=article_id,
        source_kind=source_kind,
        unit_scope=unit_scope,
        publication=PublicationProvenance(publisher, source_url, events),
        acquisition=AcquisitionRecipe(
            mode="controlled_http",
            client="controlled-http-fixture",
            configuration_revision="cfg-v1",
            raw_representation_sha256=_sha(f"raw:{article_id}"),
            decoding="utf-8",
            safe_header_evidence="content-type=text/html",
            extraction_policy_revision="extract-v1",
            members=members,
        ),
        completion=CompletionEvidence(
            decision_id=f"dec-{article_id}",
            profile_revision="profile-v1",
            confirmed_complete=True,
            represented_body_sha256=_sha(body),
            declared_scope=unit_scope,
            required_member_ids=required_ids,
            observed_member_ids=required_ids,
            checks=tuple(checks),
        ),
        blocks=blocks,
    )


def _unit_from_case(case: dict) -> SourceUnit:
    blocks = []
    for item in case["blocks"]:
        relations = tuple(
            BlockRelation(r["relation"], r["target_block_id"])
            for r in item.get("relations", [])
        )
        blocks.append(
            SourceBlock(
                block_id=item["block_id"],
                kind=item["kind"],
                text=item["text"],
                source_locator=SourceLocator(
                    item["locator"]["kind"],
                    dict(item["locator"]["details"]),
                ),
                relations=relations,
            )
        )
    ev = case["date_event"]
    event = DateEvidence(
        event_type=ev["event_type"],
        status=ev["status"],
        raw_value=ev["raw_value"],
        source_location=ev["source_location"],
        precision=ev["precision"],
        offset=ev["offset"],
        owner=ev["owner"],
        conflicting_values=tuple(ev["conflicting_values"]),
        explanation=ev["explanation"],
    )
    return _make_unit(
        article_id=case["article_id"],
        source_kind=case["source_kind"],
        unit_scope=case["unit_scope"],
        publisher=case["publisher"],
        source_url=case["source_url"],
        events=(event,),
        blocks=tuple(blocks),
    )


class TestCurationEligibilityTP12(unittest.TestCase):
    def setUp(self):
        self.fixture = _load_fixture()
        self.candidate = _build_candidate(self.fixture["candidate"])
        self.sgt_rules = capture_zone_rules("Asia/Singapore")
        self.sgt_window = frozen_window(
            datetime.fromisoformat(self.fixture["windows"]["sgt_oct8"]["started_utc"].replace("Z", "+00:00")),
            self.sgt_rules,
        )
        self.nyc_rules = capture_zone_rules("America/New_York")
        self.nyc_window = frozen_window(
            datetime.fromisoformat(self.fixture["windows"]["nyc_oct8"]["started_utc"].replace("Z", "+00:00")),
            self.nyc_rules,
        )
        self.utc_rules = capture_zone_rules("UTC")
        self.utc_window = frozen_window(
            datetime.fromisoformat(self.fixture["windows"]["utc_oct8"]["started_utc"].replace("Z", "+00:00")),
            self.utc_rules,
        )

    def test_eight_domains_match_synthesizer_and_digest_is_stable(self):
        self.assertEqual(list(domain_ids()), DOMAIN_ORDER)
        self.assertEqual(len(EIGHT_DOMAINS), 8)
        self.assertEqual(get_domain_definition("sec").domain_id, "sec")
        self.assertEqual(len(domain_policy_digest()), 64)
        with self.assertRaises(ValueError):
            get_domain_definition("unknown_domain")

    def test_normal_article_preserves_discovery_without_feed_category_shortcut(self):
        case = self.fixture["normal_cases"][0]
        unit = _unit_from_case(case)
        decision = prepare_curation_input(
            unit,
            self.sgt_window,
            self.sgt_rules,
            self.candidate,
            discovery=DiscoveryProvenance(
                edition=case["discovery_edition"],
                issue_id="2026-10-06",
                source_link=case["source_url"],
            ),
        )
        self.assertEqual(decision.status, "eligible")
        self.assertEqual(decision.reason, "eligible")
        inp = decision.curation_input
        self.assertIsNotNone(inp)
        self.assertTrue(inp.no_feed_category_shortcut)
        self.assertIsNone(inp.primary_domain)
        self.assertEqual(inp.discovery.edition, "devops")
        self.assertEqual(inp.domain_policy_revision, DOMAIN_POLICY_REVISION)
        self.assertEqual(inp.candidate_evaluation_status, "evaluation_only")
        self.assertFalse(inp.candidate_production_adopted)
        self.assertTrue(inp.coverage_manifest.all_blocks_covered)
        self.assertFalse(inp.coverage_manifest.truncated)
        self.assertEqual(inp.coverage_manifest.covered_block_ids, ("b1", "b2", "b3", "b4"))
        self.assertEqual(len(inp.coverage_manifest.caveats), 1)
        self.assertEqual(inp.coverage_manifest.caveats[0].source_block_id, "b4")
        self.assertEqual(inp.coverage_manifest.caveats[0].target_block_id, "b2")
        self.assertEqual(inp.coverage_manifest.chunks[0].intact_structured_block_ids, ("b3",))

    def test_timezone_window_recomputation_and_separate_semantic_cache_key(self):
        # T01 / T12: 2026-10-01T17:30:00Z is Oct 2 in Asia/Singapore (eligible)
        # and Oct 1 in America/New_York (outside_window).
        unit = _unit_from_case(self.fixture["normal_cases"][1])
        sgt_dec = prepare_curation_input(unit, self.sgt_window, self.sgt_rules, self.candidate)
        nyc_dec = prepare_curation_input(unit, self.nyc_window, self.nyc_rules, self.candidate)
        self.assertEqual(sgt_dec.status, "eligible")
        self.assertEqual(sgt_dec.window_eligibility.resolved_local_date, date(2026, 10, 2))
        self.assertEqual(nyc_dec.status, "excluded")
        self.assertEqual(nyc_dec.reason, "outside_window")
        self.assertEqual(nyc_dec.window_eligibility.resolved_local_date, date(2026, 10, 1))

        # When eligible in two different timezones, semantic_cache_key is identical
        # while window_eligibility reflects each run's frozen zone.
        oct6_unit = _unit_from_case(self.fixture["normal_cases"][0])
        dec_sgt = prepare_curation_input(oct6_unit, self.sgt_window, self.sgt_rules, self.candidate)
        dec_utc = prepare_curation_input(oct6_unit, self.utc_window, self.utc_rules, self.candidate)
        self.assertEqual(dec_sgt.status, "eligible")
        self.assertEqual(dec_utc.status, "eligible")
        self.assertEqual(
            dec_sgt.curation_input.semantic_cache_key,
            dec_utc.curation_input.semantic_cache_key,
        )
        self.assertEqual(dec_sgt.window_eligibility.timezone_id, "Asia/Singapore")
        self.assertEqual(dec_utc.window_eligibility.timezone_id, "UTC")

    def test_all_six_admitted_source_kinds_pass_eligibility(self):
        pub_day = DateEvidence(
            "publisher_publication", "known", "2026-10-05", "meta:date",
            "day", "", "example.org", (), "",
        )
        media_day = DateEvidence(
            "original_media_release", "known", "2026-10-05", "media:date",
            "day", "", "example.org", (), "",
        )
        transcript_day = DateEvidence(
            "transcript_publication", "known", "2026-10-07", "transcript:date",
            "day", "", "example.org", (), "",
        )
        units = [
            _make_unit(
                article_id="art-html",
                source_kind="publisher_article",
                unit_scope="single_html_article",
                publisher="example.org",
                source_url="https://example.org/a",
                events=(pub_day,),
                blocks=(SourceBlock("b1", "paragraph", "Article text.", SourceLocator("html", {"selector": "p"})),),
            ),
            _make_unit(
                article_id="art-doc",
                source_kind="technical_documentation",
                unit_scope="doc_page",
                publisher="example.org",
                source_url="https://example.org/d",
                events=(pub_day,),
                blocks=(SourceBlock("b1", "paragraph", "Doc text.", SourceLocator("document", {"section": "s1"})),),
            ),
            _make_unit(
                article_id="art-pdf",
                source_kind="research_paper",
                unit_scope="paper_pages_1_to_1",
                publisher="example.org",
                source_url="https://example.org/p.pdf",
                events=(pub_day,),
                members=(SourceMember("page-1", "page", "1", _sha("p1")),),
                blocks=(SourceBlock("b1", "paragraph", "Paper body.", SourceLocator("pdf", {"page": 1, "region": "body"})),),
            ),
            _make_unit(
                article_id="art-repo",
                source_kind="repository",
                unit_scope="repo_commit_files",
                publisher="example.org",
                source_url="https://example.org/repo",
                events=(pub_day,),
                members=(SourceMember("file-1", "file", "README.md", _sha("f1")),),
                blocks=(SourceBlock("b1", "code", "def f(): return 1", SourceLocator("repository", {"commit": "abc123", "path": "README.md", "start_line": 1, "end_line": 1})),),
            ),
            _make_unit(
                article_id="art-disc",
                source_kind="discussion",
                unit_scope="thread_complete",
                publisher="example.org",
                source_url="https://example.org/t/1",
                events=(pub_day,),
                members=(SourceMember("cur-1", "cursor", "p1", _sha("c1")),),
                blocks=(SourceBlock("b1", "paragraph", "Root post.", SourceLocator("discussion", {"member_id": "m1"})),),
            ),
            _make_unit(
                article_id="art-trans",
                source_kind="publisher_transcript",
                unit_scope="complete_publisher_transcript",
                publisher="example.org",
                source_url="https://example.org/ep/1",
                events=(media_day, transcript_day),
                blocks=(SourceBlock("b1", "transcript_cue", "Speaker explains design.", SourceLocator("transcript", {"speaker": "Host", "cue_start": "00:00", "cue_end": "00:15"})),),
            ),
        ]
        batch = prepare_curation_eligibility_inputs(
            units, self.sgt_window, self.sgt_rules, self.candidate
        )
        self.assertEqual(len(batch.eligible_inputs), 6)
        self.assertEqual(batch.excluded_count, 0)
        self.assertEqual(batch.deferred_count, 0)

    def test_transcript_uses_original_media_release_never_transcript_date(self):
        old_media = DateEvidence(
            "original_media_release", "known", "2026-09-25", "media:date",
            "day", "", "media.example.org", (), "",
        )
        recent_transcript = DateEvidence(
            "transcript_publication", "known", "2026-10-07", "transcript:date",
            "day", "", "media.example.org", (), "",
        )
        unit = _make_unit(
            article_id="art-old-media",
            source_kind="publisher_transcript",
            unit_scope="complete_publisher_transcript",
            publisher="media.example.org",
            source_url="https://media.example.org/ep/9",
            events=(old_media, recent_transcript),
            blocks=(SourceBlock("b1", "transcript_cue", "Cue text.", SourceLocator("transcript", {})),),
        )
        decision = prepare_curation_input(unit, self.sgt_window, self.sgt_rules, self.candidate)
        self.assertEqual(decision.status, "excluded")
        self.assertEqual(decision.reason, "outside_window")
        self.assertEqual(decision.window_eligibility.event_type, "original_media_release")

    def test_multi_chunk_coverage_keeps_tables_code_and_caveats_intact(self):
        table_grid = TableGrid(
            rows=2,
            columns=2,
            cells=(
                TableCell(0, 0, 1, 1, "Engine", "header"),
                TableCell(0, 1, 1, 1, "Latency", "header"),
                TableCell(1, 0, 1, 1, "V2", "data"),
                TableCell(1, 1, 1, 1, "12ms", "data"),
            ),
        )
        pub = DateEvidence(
            "publisher_publication", "known", "2026-10-06", "meta:date",
            "day", "", "bench.example.org", (), "",
        )
        blocks = (
            SourceBlock("b1", "heading", "Storage benchmark findings", SourceLocator("html", {"selector": "h1"})),
            SourceBlock("b2", "paragraph", "Measured p99 latency dropped under single-node SSD workloads.", SourceLocator("html", {"selector": "p1"})),
            SourceBlock("b3", "table", "Engine | Latency\nV2 | 12ms", SourceLocator("html", {"selector": "table1"}), structure=table_grid),
            SourceBlock("b4", "code", "engine.run(sync=True, batch=64)", SourceLocator("html", {"selector": "pre1"})),
            SourceBlock("b5", "qualification", "Benchmark excluded multi-region replication latency.", SourceLocator("html", {"selector": "aside1"}), relations=(BlockRelation("qualifies", "b2"),)),
        )
        unit = _make_unit(
            article_id="art-multi-chunk",
            source_kind="publisher_article",
            unit_scope="single_html_article",
            publisher="bench.example.org",
            source_url="https://bench.example.org/p99",
            events=(pub,),
            blocks=blocks,
        )
        tight_candidate = replace(
            self.candidate,
            max_context_tokens=160,
            reserved_overhead_tokens=100,  # effective_body_tokens = 60
        )
        decision = prepare_curation_input(unit, self.sgt_window, self.sgt_rules, tight_candidate)
        self.assertEqual(decision.status, "eligible")
        manifest = decision.curation_input.coverage_manifest
        self.assertGreater(len(manifest.chunks), 1)
        self.assertTrue(manifest.all_blocks_covered)
        self.assertFalse(manifest.truncated)
        self.assertEqual(manifest.covered_block_ids, ("b1", "b2", "b3", "b4", "b5"))
        # Chunk containing b2 must reference caveat b5 even if b5 is in a later chunk.
        b2_chunk = next(c for c in manifest.chunks if "b2" in c.block_ids)
        self.assertIn("b5", b2_chunk.caveat_block_ids)

    def test_candidate_binding_failures_defer_fail_closed(self):
        unit = _unit_from_case(self.fixture["normal_cases"][0])
        bad_candidates = [
            replace(self.candidate, license_reviewed=False),
            replace(self.candidate, license_spdx=""),
            replace(self.candidate, artifact_sha256="not-a-sha"),
            replace(self.candidate, runtime_version=""),
            replace(self.candidate, reserved_overhead_tokens=self.candidate.max_context_tokens),
            replace(self.candidate, resources=CandidateResourceEnvelope(0, 4, 30, 0)),
            replace(self.candidate, resources=CandidateResourceEnvelope(4096, 4, 30, 5)),
            replace(self.candidate, paid_fallback_allowed=True),
            replace(self.candidate, production_adopted=True, evaluation_status="evaluation_only"),
        ]
        for bad in bad_candidates:
            with self.assertRaises(ValueError):
                validate_candidate_binding(bad)
            decision = prepare_curation_input(unit, self.sgt_window, self.sgt_rules, bad)
            self.assertEqual(decision.status, "deferred")
            self.assertEqual(decision.reason, "candidate_binding_invalid")
            self.assertIsNone(decision.curation_input)

    def test_incomplete_body_unknown_source_and_unseen_visual_meaning_exclude(self):
        unit = _unit_from_case(self.fixture["normal_cases"][0])

        # Incomplete body (tampered confirmed_complete)
        incomplete = replace(unit, completion=replace(unit.completion, confirmed_complete=False))
        dec_inc = prepare_curation_input(incomplete, self.sgt_window, self.sgt_rules, self.candidate)
        self.assertEqual(dec_inc.status, "excluded")
        self.assertEqual(dec_inc.reason, "incomplete_or_invalid_source_unit")

        # Unknown source kind
        unknown = replace(unit, source_kind="podcast_audio_only")
        dec_unk = prepare_curation_input(unknown, self.sgt_window, self.sgt_rules, self.candidate)
        self.assertEqual(dec_unk.status, "excluded")
        self.assertEqual(dec_unk.reason, "unknown_source_kind")

        # Unseen essential visual meaning via explicit visual_limitations
        dec_vis = prepare_curation_input(
            unit,
            self.sgt_window,
            self.sgt_rules,
            self.candidate,
            visual_limitations=("figure_2_architecture_diagram_unseen",),
        )
        self.assertEqual(dec_vis.status, "excluded")
        self.assertEqual(dec_vis.reason, "unseen_essential_visual_meaning")

        # Unseen essential visual meaning via completion check evidence_ref
        pub = DateEvidence(
            "publisher_publication", "known", "2026-10-06", "printed:p1",
            "day", "", "arxiv.example.org", (), "",
        )
        paper = _make_unit(
            article_id="art-pdf-ocr-fail",
            source_kind="research_paper",
            unit_scope="paper_pages_1_to_1",
            publisher="arxiv.example.org",
            source_url="https://arxiv.example.org/2610.0001.pdf",
            events=(pub,),
            members=(SourceMember("p1", "page", "1", _sha("p1")),),
            blocks=(SourceBlock("b1", "paragraph", "Abstract and intro.", SourceLocator("pdf", {"page": 1, "region": "body"})),),
            check_overrides={
                "visual_meaning": CompletionCheck("visual_meaning", "passed", "ref:missing_ocr_on_figure_3"),
            },
        )
        dec_ocr = prepare_curation_input(paper, self.sgt_window, self.sgt_rules, self.candidate)
        self.assertEqual(dec_ocr.status, "excluded")
        self.assertEqual(dec_ocr.reason, "unseen_essential_visual_meaning")

    def test_oversize_block_and_chunk_budget_defer_without_truncation(self):
        unit = _unit_from_case(self.fixture["normal_cases"][0])
        tiny_candidate = replace(
            self.candidate,
            max_context_tokens=30,
            reserved_overhead_tokens=10,  # effective_body_tokens = 20
        )
        dec_over = prepare_curation_input(unit, self.sgt_window, self.sgt_rules, tiny_candidate)
        self.assertEqual(dec_over.status, "deferred")
        self.assertEqual(dec_over.reason, "block_exceeds_effective_context")
        self.assertIsNone(dec_over.curation_input)

        tight_candidate = replace(
            self.candidate,
            max_context_tokens=160,
            reserved_overhead_tokens=100,  # forces multiple chunks
        )
        dec_budget = prepare_curation_input(
            unit, self.sgt_window, self.sgt_rules, tight_candidate, max_chunks_budget=1
        )
        self.assertEqual(dec_budget.status, "deferred")
        self.assertEqual(dec_budget.reason, "unfinished_block_coverage_budget")
        self.assertIsNone(dec_budget.curation_input)

    def test_sponsor_unapproved_edition_and_exact_duplicate_handling(self):
        case = self.fixture["normal_cases"][0]
        unit_a = _unit_from_case(case)
        unit_b = _unit_from_case({**case, "article_id": "art-tp12-kubectl-sec-dup"})

        dec_sponsor = prepare_curation_input(
            unit_a,
            self.sgt_window,
            self.sgt_rules,
            self.candidate,
            discovery=DiscoveryProvenance(edition="tldr_devops", sponsor=True),
        )
        self.assertEqual(dec_sponsor.status, "excluded")
        self.assertEqual(dec_sponsor.reason, "sponsor_placement_excluded")

        dec_bad_ed = prepare_curation_input(
            unit_a,
            self.sgt_window,
            self.sgt_rules,
            self.candidate,
            discovery=DiscoveryProvenance(edition="tldr_fintech"),
        )
        self.assertEqual(dec_bad_ed.status, "excluded")
        self.assertEqual(dec_bad_ed.reason, "invalid_discovery_provenance")

        batch = evaluate_curation_batch([unit_a, unit_b], self.sgt_window, self.sgt_rules, self.candidate)
        self.assertEqual(len(batch.eligible_inputs), 1)
        self.assertEqual(batch.exact_duplicate_count, 1)
        self.assertEqual(batch.decisions[1].status, "excluded")
        self.assertEqual(batch.decisions[1].reason, "exact_duplicate_in_run")
        self.assertEqual(batch.decisions[1].exact_duplicate_of, unit_a.article_id)

    def test_date_failures_and_invalid_window_exclude(self):
        # Future instant after upper_utc
        future_ev = DateEvidence(
            "publisher_publication", "known", "2026-10-08T06:01:00+08:00", "meta",
            "instant", "+08:00", "example.org", (), "",
        )
        future_unit = _make_unit(
            article_id="art-future",
            source_kind="publisher_article",
            unit_scope="single_html_article",
            publisher="example.org",
            source_url="https://example.org/future",
            events=(future_ev,),
            blocks=(SourceBlock("b1", "paragraph", "Future body.", SourceLocator("html", {"selector": "p"})),),
        )
        dec_future = prepare_curation_input(future_unit, self.sgt_window, self.sgt_rules, self.candidate)
        self.assertEqual(dec_future.status, "excluded")
        self.assertEqual(dec_future.reason, "future_publication")

        # Unknown and conflict dates
        unknown_ev = DateEvidence(
            "publisher_publication", "unknown", "", "", "unknown", "", "example.org", (), "no_date",
        )
        unknown_unit = _make_unit(
            article_id="art-nodate",
            source_kind="publisher_article",
            unit_scope="single_html_article",
            publisher="example.org",
            source_url="https://example.org/nodate",
            events=(unknown_ev,),
            blocks=(SourceBlock("b1", "paragraph", "Body.", SourceLocator("html", {"selector": "p"})),),
        )
        self.assertEqual(
            prepare_curation_input(unknown_unit, self.sgt_window, self.sgt_rules, self.candidate).reason,
            "unknown_publication_date",
        )

        conflict_ev = DateEvidence(
            "publisher_publication", "conflict", "", "", "unknown", "", "example.org",
            ("2026-10-05", "2026-10-06"), "disagreement",
        )
        conflict_unit = _make_unit(
            article_id="art-conflict",
            source_kind="publisher_article",
            unit_scope="single_html_article",
            publisher="example.org",
            source_url="https://example.org/conflict",
            events=(conflict_ev,),
            blocks=(SourceBlock("b1", "paragraph", "Body.", SourceLocator("html", {"selector": "p"})),),
        )
        self.assertEqual(
            prepare_curation_input(conflict_unit, self.sgt_window, self.sgt_rules, self.candidate).reason,
            "conflicting_publication_date",
        )

        # Mismatched window vs zone_rules
        dec_bad_win = prepare_curation_input(future_unit, self.sgt_window, self.nyc_rules, self.candidate)
        self.assertEqual(dec_bad_win.status, "excluded")
        self.assertEqual(dec_bad_win.reason, "invalid_frozen_window")

    def test_forged_and_malformed_frozen_window_fails_closed(self):
        unit = _unit_from_case(self.fixture["normal_cases"][0])
        # Forged local_date/lower_date inconsistent with upper_utc
        forged_window = replace(
            self.sgt_window,
            local_date=date(2026, 10, 20),
            lower_date=date(2026, 10, 14),
        )
        dec_forged = prepare_curation_input(unit, forged_window, self.sgt_rules, self.candidate)
        self.assertEqual(dec_forged.status, "excluded")
        self.assertEqual(dec_forged.reason, "invalid_frozen_window")

        # Malformed None fields must not raise AttributeError/TypeError
        malformed_window = replace(self.sgt_window, lower_utc=None)
        dec_malformed = prepare_curation_input(unit, malformed_window, self.sgt_rules, self.candidate)
        self.assertEqual(dec_malformed.status, "excluded")
        self.assertEqual(dec_malformed.reason, "invalid_frozen_window")

        malformed_rules = replace(self.sgt_rules, data=None)
        dec_rules = prepare_curation_input(unit, self.sgt_window, malformed_rules, self.candidate)
        self.assertEqual(dec_rules.status, "excluded")
        self.assertEqual(dec_rules.reason, "invalid_frozen_window")

    def test_falsy_nonstring_edition_unhashable_fields_and_catalogue_alignment(self):
        unit = _unit_from_case(self.fixture["normal_cases"][0])

        # Bare catalogue edition ID (e.g. from src/acquisition/catalogue.py) is accepted
        dec_bare = prepare_curation_input(
            unit,
            self.sgt_window,
            self.sgt_rules,
            self.candidate,
            discovery=DiscoveryProvenance(edition="devops"),
        )
        self.assertEqual(dec_bare.status, "eligible")
        self.assertEqual(dec_bare.curation_input.discovery.edition, "devops")

        # Falsy non-string edition values must fail closed
        for bad_edition in (False, 0, [], {}):
            dec = prepare_curation_input(
                unit,
                self.sgt_window,
                self.sgt_rules,
                self.candidate,
                discovery=DiscoveryProvenance(edition=bad_edition),
            )
            self.assertEqual(dec.status, "excluded")
            self.assertEqual(dec.reason, "invalid_discovery_provenance")

        # Unhashable fields must fail closed rather than raising TypeError
        dec_mode = prepare_curation_input(
            unit, self.sgt_window, self.sgt_rules, replace(self.candidate, inference_mode=[])
        )
        self.assertEqual(dec_mode.status, "deferred")
        self.assertEqual(dec_mode.reason, "candidate_binding_invalid")

        dec_eval = prepare_curation_input(
            unit, self.sgt_window, self.sgt_rules, replace(self.candidate, evaluation_status={})
        )
        self.assertEqual(dec_eval.status, "deferred")
        self.assertEqual(dec_eval.reason, "candidate_binding_invalid")

        dec_kind = prepare_curation_input(
            replace(unit, source_kind=[]), self.sgt_window, self.sgt_rules, self.candidate
        )
        self.assertEqual(dec_kind.status, "excluded")
        self.assertEqual(dec_kind.reason, "unknown_source_kind")

        batch = evaluate_curation_batch(
            [replace(unit, article_id=[])], self.sgt_window, self.sgt_rules, self.candidate
        )
        self.assertEqual(batch.excluded_count, 1)
        self.assertEqual(batch.decisions[0].reason, "incomplete_or_invalid_source_unit")

        # Exported candidate reference spec is immutable
        with self.assertRaises(TypeError):
            DEFAULT_EVALUATION_CANDIDATE_SPEC["production_adopted"] = True

        # Distinct detail on invalid_visual_limitations
        dec_bad_vis = prepare_curation_input(
            unit, self.sgt_window, self.sgt_rules, self.candidate, visual_limitations=("",)
        )
        self.assertEqual(dec_bad_vis.status, "excluded")
        self.assertEqual(dec_bad_vis.reason, "invalid_visual_limitations")
        self.assertEqual(dec_bad_vis.detail, "invalid visual_limitations input")

    def test_offsetless_instant_with_and_without_declared_offset(self):
        # Offsetless raw_value + valid declared offset resolves properly
        ev_with_offset = DateEvidence(
            "publisher_publication", "known", "2026-10-06T09:30:00", "header/time",
            "instant", "+08:00", "example.org", (), "",
        )
        unit_ok = _make_unit(
            article_id="art-declared-offset",
            source_kind="publisher_article",
            unit_scope="single_html_article",
            publisher="example.org",
            source_url="https://example.org/declared-offset",
            events=(ev_with_offset,),
            blocks=(SourceBlock("b1", "paragraph", "Body.", SourceLocator("html", {"selector": "p"})),),
        )
        dec_ok = prepare_curation_input(unit_ok, self.sgt_window, self.sgt_rules, self.candidate)
        self.assertEqual(dec_ok.status, "eligible")
        self.assertEqual(dec_ok.window_eligibility.resolved_local_date, date(2026, 10, 6))

        # Offsetless raw_value with empty offset fails closed
        ev_no_offset = DateEvidence(
            "publisher_publication", "known", "2026-10-06T09:30:00", "header/time",
            "instant", "", "example.org", (), "",
        )
        unit_bad = _make_unit(
            article_id="art-no-offset",
            source_kind="publisher_article",
            unit_scope="single_html_article",
            publisher="example.org",
            source_url="https://example.org/no-offset",
            events=(ev_no_offset,),
            blocks=(SourceBlock("b1", "paragraph", "Body.", SourceLocator("html", {"selector": "p"})),),
        )
        dec_bad = prepare_curation_input(unit_bad, self.sgt_window, self.sgt_rules, self.candidate)
        self.assertEqual(dec_bad.status, "excluded")
        self.assertEqual(dec_bad.reason, "offsetless_publication_date")


if __name__ == "__main__":
    unittest.main()
