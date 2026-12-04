"""Unit tests for TP14 / AC-TP14 curation ranking, caps, and 80/40 pilot gate."""

from dataclasses import replace
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.curation import (
    ArticleCurationAssessment,
    CandidateResourceEnvelope,
    LocalCandidateBinding,
    NoveltyDecision,
    PilotArticleCase,
    PilotComparisonCase,
    PilotResourceMeasurement,
    PilotThresholds,
    WholeArticleJudgment,
    domain_ids,
    evaluate_pilot_80_40,
    prepare_curation_input,
    select_ranked_candidates,
    validate_pilot_thresholds,
    validate_resource_measurement,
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
from src.run_coordinator import capture_zone_rules, frozen_window
from src.synthesizer import select_ranked_curation_candidates


FIXTURE_PATH = ROOT / "tests" / "fixtures" / "tp14_cases.json"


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


def _make_eligible_and_assessment(
    article_id: str,
    primary_domain: str,
    *,
    pub_raw: str,
    precision: str,
    offset: str,
    usefulness_band: str,
    novelty_decision: str,
    matched_event_id: str = "",
    candidate: LocalCandidateBinding,
    window,
    rules,
):
    blocks = (
        SourceBlock("b1", "paragraph", f"Full body for {article_id}.", SourceLocator("html", {"selector": "p1"})),
    )
    body = blocks[0].text
    ev = DateEvidence(
        "publisher_publication", "known", pub_raw, "meta:date",
        precision, offset, "example.org", (), "",
    )
    checks = tuple(
        CompletionCheck(cid, "passed", f"ref:{cid}:ok")
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    unit = build_source_unit(
        article_id=article_id,
        source_kind="publisher_article",
        unit_scope="single_html_article",
        publication=PublicationProvenance("example.org", f"https://example.org/{article_id}", (ev,)),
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
            represented_body_sha256=_sha(body),
            declared_scope="single_html_article",
            required_member_ids=(),
            observed_member_ids=(),
            checks=checks,
        ),
        blocks=blocks,
    )
    dec = prepare_curation_input(unit, window, rules, candidate)
    assert dec.status == "eligible" and dec.curation_input is not None
    inp = dec.curation_input

    semantic = WholeArticleJudgment(
        schema_version=1,
        article_id=unit.article_id,
        version_id=unit.version_id,
        status="assessed",
        primary_domain=primary_domain,
        secondary_tags=(),
        usefulness_band=usefulness_band,
        supporting_passage_ids=(unit.passages[0].passage_id,),
        caveat_block_ids=(),
        reason="Supported whole-article main purpose.",
        rationale_basis="whole_article_main_purpose",
        covered_chunk_ids=("chunk-0001",),
        semantic_cache_key=inp.semantic_cache_key,
    )
    novelty = NoveltyDecision(
        schema_version=1,
        article_id=unit.article_id,
        version_id=unit.version_id,
        history_revision="hist-v1",
        decision=novelty_decision,
        matched_event_id=matched_event_id,
        matched_target_id="",
        absent_before_info="New detail" if novelty_decision == "meaningful_update" else "",
        practical_effect="New action" if novelty_decision == "meaningful_update" else "",
        supporting_passage_ids=(unit.passages[0].passage_id,) if novelty_decision == "meaningful_update" else (),
        compared_target_ids=(),
        total_required_comparisons=0,
        completed_comparisons=0,
        cache_hits=0,
        reason="ok",
    )
    assmt = ArticleCurationAssessment(
        schema_version=1,
        article_id=unit.article_id,
        version_id=unit.version_id,
        semantic=semantic,
        novelty=novelty,
        eligible_for_ranking=novelty_decision in ("new", "meaningful_update"),
        disposition="qualified" if novelty_decision in ("new", "meaningful_update") else novelty_decision,
        reason="ok",
    )
    return inp, assmt


def _build_passing_80_40_cases():
    articles = []
    for dom in domain_ids():
        for i in range(8):
            articles.append(
                PilotArticleCase(
                    case_id=f"qual-{dom}-{i}",
                    is_qualifying=True,
                    gold_primary_domain=dom,
                    acceptable_primary_domains=(dom,),
                    predicted_primary_domain=dom,
                    selected=(i < 2),
                    predicted_useful=True,
                    disposition="selected" if i < 2 else "cap_limited_nonselection",
                )
            )
    for i in range(16):
        articles.append(
            PilotArticleCase(
                case_id=f"rej-{i}",
                is_qualifying=False,
                gold_primary_domain=None,
                acceptable_primary_domains=(),
                predicted_primary_domain=None,
                selected=False,
                predicted_useful=False,
                disposition="rejected",
            )
        )

    comparisons = []
    for i in range(10):
        comparisons.append(PilotComparisonCase(f"rep-ord-{i}", "ordinary_repeat", "repeated"))
    for i in range(10):
        comparisons.append(PilotComparisonCase(f"rep-sup-{i}", "superficial_repeat", "repeated"))
    for i in range(10):
        comparisons.append(PilotComparisonCase(f"dist-{i}", "distinct_event", "new"))
    for i in range(10):
        comparisons.append(PilotComparisonCase(f"upd-{i}", "genuine_update", "meaningful_update"))
    return tuple(articles), tuple(comparisons)


class TestCurationRankingAndPilotTP14(unittest.TestCase):
    def setUp(self):
        self.fixture = _load_fixture()
        self.candidate = _build_candidate(self.fixture["candidate"])
        self.measurement = PilotResourceMeasurement(**self.fixture["resource_measurement_ok"])
        self.sgt_rules = capture_zone_rules("Asia/Singapore")
        self.sgt_window = frozen_window(
            datetime.fromisoformat("2026-10-07T22:00:00+00:00"),
            self.sgt_rules,
        )

    def test_ranking_priority_event_dedup_and_two_per_primary_cap(self):
        # 4 qualified candidates in 'sec' + 1 complementary same-event candidate:
        # 1) new + actionable + Oct 5 -> rank 1
        # 2) new + actionable + Oct 5 (same event group as #1) -> complementary, no slot used
        # 3) new + explanatory + Oct 7 -> rank 2 (new beats meaningful_update)
        # 4) meaningful_update + actionable + Oct 7 -> cap_limited_nonselection (cap 2 reached)
        i1, a1 = _make_eligible_and_assessment(
            "art-sec-1", "sec", pub_raw="2026-10-05T10:00:00+08:00", precision="instant", offset="+08:00",
            usefulness_band="substantive_actionable", novelty_decision="new",
            candidate=self.candidate, window=self.sgt_window, rules=self.sgt_rules,
        )
        i2, a2 = _make_eligible_and_assessment(
            "art-sec-2-comp", "sec", pub_raw="2026-10-05T09:00:00+08:00", precision="instant", offset="+08:00",
            usefulness_band="substantive_actionable", novelty_decision="new",
            candidate=self.candidate, window=self.sgt_window, rules=self.sgt_rules,
        )
        i3, a3 = _make_eligible_and_assessment(
            "art-sec-3-expl", "sec", pub_raw="2026-10-07", precision="day", offset="",
            usefulness_band="substantive_explanatory", novelty_decision="new",
            candidate=self.candidate, window=self.sgt_window, rules=self.sgt_rules,
        )
        i4, a4 = _make_eligible_and_assessment(
            "art-sec-4-upd", "sec", pub_raw="2026-10-07T18:00:00+08:00", precision="instant", offset="+08:00",
            usefulness_band="substantive_actionable", novelty_decision="meaningful_update",
            matched_event_id="evt-prior-1",
            candidate=self.candidate, window=self.sgt_window, rules=self.sgt_rules,
        )

        receipt = select_ranked_curation_candidates(
            [a4, a3, a2, a1],
            [i1, i2, i3, i4],
            self.candidate,
            max_per_primary=2,
            complementary_event_groups={"art-sec-1": "evt-cve-99", "art-sec-2-comp": "evt-cve-99"},
        )
        self.assertEqual(len(receipt.selected), 2)
        self.assertEqual([s.article_id for s in receipt.selected], ["art-sec-1", "art-sec-3-expl"])
        self.assertEqual(receipt.selected[0].complementary_article_ids, ("art-sec-2-comp",))
        self.assertEqual(len(receipt.event_duplicates), 1)
        self.assertEqual(receipt.event_duplicates[0].article_id, "art-sec-2-comp")
        self.assertEqual(len(receipt.cap_limited), 1)
        self.assertEqual(receipt.cap_limited[0].article_id, "art-sec-4-upd")
        self.assertEqual(receipt.cap_limited[0].disposition, "cap_limited_nonselection")
        self.assertEqual(len(receipt.selected_for_domain("sec")), 2)
        self.assertEqual(len(receipt.selected_for_domain("finops")), 0)

        # Legacy 3-per-domain cap is retired and rejected.
        with self.assertRaises(ValueError):
            select_ranked_candidates([a1], [i1], self.candidate, max_per_primary=3)

    def test_pilot_80_40_passes_metrics_but_synthetic_blocks_production_adoption(self):
        articles, comparisons = _build_passing_80_40_cases()
        receipt = evaluate_pilot_80_40(
            "pilot-synthetic-01",
            self.candidate,
            articles,
            comparisons,
            self.measurement,
            is_human_frozen_gold=False,
        )
        self.assertTrue(receipt.t53_passed)
        self.assertTrue(receipt.t54_passed)
        self.assertTrue(receipt.all_metrics_passed)
        self.assertTrue(receipt.resources_within_envelope)
        # Synthetic-only fixture run cannot certify production adoption.
        self.assertFalse(receipt.adoption_eligible)
        self.assertIn("synthetic_fixture_pilot_cannot_certify_production_adoption", receipt.blocking_reasons)
        self.assertEqual(receipt.t53_erroneous_exclusions.denominator, 64)
        self.assertEqual(receipt.t54_missed_repeats.denominator, 20)
        self.assertEqual(receipt.t54_incorrect_merges.denominator, 10)
        self.assertEqual(receipt.t54_false_updates.denominator, 30)
        self.assertEqual(receipt.t54_missed_updates.denominator, 10)
        self.assertEqual(len(receipt.t53_per_domain), 8)

        # When marked human-frozen gold with all metrics + resources passing, adoption_eligible=True.
        human_receipt = evaluate_pilot_80_40(
            "pilot-human-01",
            self.candidate,
            articles,
            comparisons,
            self.measurement,
            is_human_frozen_gold=True,
        )
        self.assertTrue(human_receipt.adoption_eligible)
        self.assertEqual(human_receipt.blocking_reasons, ())

    def test_pilot_blocks_empty_pass_t54_breach_resource_breach_and_threshold_weakening(self):
        articles, comparisons = _build_passing_80_40_cases()

        # 1. Empty selection cannot pass T53 even if abstaining avoids wrong assignments.
        empty_articles = tuple(
            replace(c, predicted_primary_domain=None, selected=False, disposition="abstained")
            if c.is_qualifying else c
            for c in articles
        )
        rec_empty = evaluate_pilot_80_40(
            "pilot-empty",
            self.candidate,
            empty_articles,
            comparisons,
            self.measurement,
            is_human_frozen_gold=True,
        )
        self.assertFalse(rec_empty.t53_passed)
        self.assertFalse(rec_empty.adoption_eligible)
        self.assertIn("t53_assigned_accuracy_failed", rec_empty.blocking_reasons)
        self.assertIn("t53_selected_usefulness_failed", rec_empty.blocking_reasons)
        self.assertIn("t53_erroneous_exclusions_failed", rec_empty.blocking_reasons)

        # 2. T54 single-category breach (2/10 = 20% incorrect merges > 10%) cannot be compensated.
        bad_comps = list(comparisons)
        bad_comps[20] = replace(bad_comps[20], predicted_decision="repeated")
        bad_comps[21] = replace(bad_comps[21], predicted_decision="repeated")
        rec_t54 = evaluate_pilot_80_40(
            "pilot-t54-fail",
            self.candidate,
            articles,
            tuple(bad_comps),
            self.measurement,
            is_human_frozen_gold=True,
        )
        self.assertTrue(rec_t54.t53_passed)
        self.assertFalse(rec_t54.t54_passed)
        self.assertFalse(rec_t54.adoption_eligible)
        self.assertIn("t54_incorrect_merges_failed", rec_t54.blocking_reasons)
        self.assertEqual(rec_t54.t54_incorrect_merges.numerator, 2)
        self.assertEqual(rec_t54.t54_incorrect_merges.denominator, 10)

        # 3. F04 resource breach (peak RAM exceeds candidate envelope) blocks adoption.
        heavy_ram = replace(self.measurement, peak_ram_mb=8192)
        rec_ram = evaluate_pilot_80_40(
            "pilot-ram-fail",
            self.candidate,
            articles,
            comparisons,
            heavy_ram,
            is_human_frozen_gold=True,
        )
        self.assertFalse(rec_ram.resources_within_envelope)
        self.assertFalse(rec_ram.adoption_eligible)
        self.assertIn("peak_ram_exceeds_candidate_envelope", rec_ram.blocking_reasons)

        # 4. Owner may tighten thresholds, never weaken Contract targets.
        stricter = validate_pilot_thresholds(
            PilotThresholds(min_assigned_accuracy=0.95, max_t54_error_rate=0.05)
        )
        self.assertEqual(stricter.min_assigned_accuracy, 0.95)
        for weakened in (
            PilotThresholds(min_assigned_accuracy=0.85),
            PilotThresholds(min_selected_usefulness=0.80),
            PilotThresholds(max_erroneous_exclusion_rate=0.25),
            PilotThresholds(max_t54_error_rate=0.15),
        ):
            with self.assertRaises(ValueError):
                validate_pilot_thresholds(weakened)

        # 5. Missing/unreviewed F03 candidate license blocks pilot evaluation.
        unreviewed = replace(self.candidate, license_reviewed=False)
        with self.assertRaises(ValueError):
            evaluate_pilot_80_40("pilot-bad-cand", unreviewed, articles, comparisons, self.measurement)

    def test_pre_admission_loss_separation_and_t54_ordinary_superficial_split(self):
        articles, comparisons = _build_passing_80_40_cases()

        # Item 04: pre_admission_loss and legitimate_missing_history_uncertainty stay
        # separate from erroneous_exclusions, while qualifying pre_admission_loss is reported.
        mod_articles = list(articles)
        mod_articles[2] = replace(
            mod_articles[2],
            predicted_primary_domain=None,
            selected=False,
            predicted_useful=False,
            disposition="pre_admission_loss",
        )
        mod_articles[3] = replace(
            mod_articles[3],
            predicted_primary_domain=None,
            selected=False,
            predicted_useful=False,
            disposition="legitimate_missing_history_uncertainty",
        )
        rec = evaluate_pilot_80_40(
            "pilot-preadm-sep",
            self.candidate,
            tuple(mod_articles),
            comparisons,
            self.measurement,
            is_human_frozen_gold=True,
        )
        self.assertEqual(rec.t53_erroneous_exclusions.numerator, 0)
        self.assertEqual(rec.t53_qualifying_pre_admission_losses, 1)
        self.assertTrue(rec.t53_passed)

        # Item 05: 20 ordinary_repeat + 0 superficial_repeat must be rejected.
        skewed_comps = tuple(
            replace(c, gold_category="ordinary_repeat") if c.gold_category == "superficial_repeat" else c
            for c in comparisons
        )
        with self.assertRaises(ValueError):
            evaluate_pilot_80_40("pilot-skewed-t54", self.candidate, articles, skewed_comps, self.measurement)

    def test_ranking_tamper_resistance_determinism_and_tie_breakers(self):
        i1, a1 = _make_eligible_and_assessment(
            "art-b", "ai", pub_raw="2026-10-06", precision="day", offset="",
            usefulness_band="substantive_actionable", novelty_decision="new",
            candidate=self.candidate, window=self.sgt_window, rules=self.sgt_rules,
        )
        i2, a2 = _make_eligible_and_assessment(
            "art-a", "ai", pub_raw="2026-10-06T08:00:00+08:00", precision="instant", offset="+08:00",
            usefulness_band="substantive_actionable", novelty_decision="new",
            candidate=self.candidate, window=self.sgt_window, rules=self.sgt_rules,
        )

        # Instant precision on same date sorts before day-only (no invented midnight)
        rec_tie = select_ranked_candidates([a1, a2], [i1, i2], self.candidate)
        self.assertEqual([s.article_id for s in rec_tie.selected], ["art-a", "art-b"])

        # Tampered semantic=None, spliced judgment, truthy int eligible_for_ranking,
        # and missing matched_event_id on meaningful_update all fail closed as invalid_candidate.
        bad_none_sem = ArticleCurationAssessment(1, "art-bad-1", "v1", None, None, False, "abstained", "x")
        spliced = replace(a1, semantic=a2.semantic)
        truthy_flag = replace(a1, eligible_for_ranking=1)
        bad_upd = replace(
            a1,
            novelty=replace(a1.novelty, decision="meaningful_update", matched_event_id=""),
        )
        for bad_item in (bad_none_sem, spliced, truthy_flag, bad_upd):
            rec_bad = select_ranked_candidates([bad_item], [i1, i2], self.candidate)
            self.assertEqual(len(rec_bad.selected), 0)
            self.assertEqual(len(rec_bad.invalid_candidates), 1)

        # Duplicate (article_id, version_id) in eligible_inputs raises ValueError.
        with self.assertRaises(ValueError):
            select_ranked_candidates([a1], [i1, i1], self.candidate)

        # Receipt digest is invariant to permutation of non-qualified assessments.
        nq1 = replace(a1, eligible_for_ranking=False, disposition="abstained", reason="r1")
        nq2 = replace(a2, eligible_for_ranking=False, disposition="abstained", reason="r2")
        r_order1 = select_ranked_candidates([nq1, nq2], [i1, i2], self.candidate)
        r_order2 = select_ranked_candidates([nq2, nq1], [i1, i2], self.candidate)
        self.assertEqual(r_order1.receipt_digest, r_order2.receipt_digest)

    def test_pilot_cross_field_consistency_and_direct_resource_validator(self):
        articles, comparisons = _build_passing_80_40_cases()

        # Contradictory unassigned cap_limited_nonselection must raise ValueError.
        gaming = list(articles)
        gaming[2] = replace(gaming[2], predicted_primary_domain=None, disposition="cap_limited_nonselection")
        with self.assertRaises(ValueError):
            evaluate_pilot_80_40("pilot-gaming", self.candidate, tuple(gaming), comparisons, self.measurement)

        # Domainless selected case must raise ValueError.
        domainless = list(articles)
        domainless[0] = replace(domainless[0], predicted_primary_domain=None, selected=True, disposition="selected")
        with self.assertRaises(ValueError):
            evaluate_pilot_80_40("pilot-domainless", self.candidate, tuple(domainless), comparisons, self.measurement)

        # Abstained case carrying predicted_primary_domain must raise ValueError.
        bad_abs = list(articles)
        bad_abs[2] = replace(bad_abs[2], predicted_primary_domain="ai", selected=False, disposition="abstained")
        with self.assertRaises(ValueError):
            evaluate_pilot_80_40("pilot-bad-abs", self.candidate, tuple(bad_abs), comparisons, self.measurement)

        # Falsy non-None thresholds must raise ValueError.
        with self.assertRaises(ValueError):
            evaluate_pilot_80_40(
                "pilot-falsy-thresh", self.candidate, articles, comparisons, self.measurement, thresholds=False
            )

        # Direct validate_resource_measurement validates candidate & positive int total_units.
        with self.assertRaises(ValueError):
            validate_resource_measurement(self.measurement, replace(self.candidate, license_reviewed=False), 120)
        with self.assertRaises(ValueError):
            validate_resource_measurement(self.measurement, self.candidate, 0)
        with self.assertRaises(ValueError):
            validate_resource_measurement(self.measurement, self.candidate, "120")

        # Remaining F04 resource breaches (CPU, elapsed time, paid cost) fail closed.
        ok_cpu, r_cpu = validate_resource_measurement(
            replace(self.measurement, cpu_threads_used=8), self.candidate, 120
        )
        self.assertFalse(ok_cpu)
        self.assertIn("cpu_threads_exceed_candidate_envelope", r_cpu)

        ok_paid, r_paid = validate_resource_measurement(
            replace(self.measurement, total_paid_usd=1), self.candidate, 120
        )
        self.assertFalse(ok_paid)
        self.assertIn("non_zero_paid_curation_cost", r_paid)


if __name__ == "__main__":
    unittest.main()
