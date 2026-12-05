"""Unit tests for TP15 / AC-TP15 shared claim/support validator and T57 harness."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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
    NO_ADDITIONAL_INTERPRETATION,
    NO_SPECIFIC_UNCERTAINTY,
    AtomicVerificationResult,
    CitationRef,
    ClaimUnit,
    T57Case,
    evaluate_t57_cases,
    validate_grounded_claims,
)
from src.synthesizer import validate_grounded_support


FIXTURE_PATH = ROOT / "tests" / "fixtures" / "tp15_t57_cases.json"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _build_unit_from_spec(spec: dict):
    blocks = []
    for idx, b in enumerate(spec["blocks"]):
        rels = (BlockRelation("qualifies", b["qualifies"]),) if "qualifies" in b else ()
        blocks.append(
            SourceBlock(
                block_id=b["block_id"],
                kind=b["kind"],
                text=b["text"],
                source_locator=SourceLocator("html", {"selector": f"p:nth-of-type({idx + 1})"}),
                relations=rels,
            )
        )
    blocks_tuple = tuple(blocks)
    body = "\n".join(b.text for b in blocks_tuple)
    pub = DateEvidence(
        "publisher_publication", "known", "2026-10-06", "meta:date",
        "day", "", spec["publisher"], (), "",
    )
    checks = tuple(
        CompletionCheck(cid, "passed", f"ref:{cid}:ok")
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    return build_source_unit(
        article_id=spec["article_id"],
        source_kind="publisher_article",
        unit_scope="single_html_article",
        publication=PublicationProvenance(spec["publisher"], spec["source_url"], (pub,)),
        acquisition=AcquisitionRecipe(
            mode="controlled_http",
            client="controlled-http-fixture",
            configuration_revision="cfg-v1",
            raw_representation_sha256=_sha(f"raw:{spec['article_id']}"),
            decoding="utf-8",
            safe_header_evidence="content-type=text/html",
            extraction_policy_revision="extract-v1",
            members=(),
        ),
        completion=CompletionEvidence(
            decision_id=f"dec-{spec['article_id']}",
            profile_revision="profile-v1",
            confirmed_complete=True,
            represented_body_sha256=_sha(body),
            declared_scope="single_html_article",
            required_member_ids=(),
            observed_member_ids=(),
            checks=checks,
        ),
        blocks=blocks_tuple,
    )


def _cite_full(unit, passage_index: int) -> CitationRef:
    passage = unit.passages[passage_index]
    return CitationRef(
        article_id=unit.article_id,
        version_id=unit.version_id,
        passage_id=passage.passage_id,
        start=0,
        end=len(passage.text),
        quoted_span=passage.text,
    )


class TestGenerationSupportValidatorTP15(unittest.TestCase):
    def setUp(self):
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        self.unit_a = _build_unit_from_spec(fixture["articles"][0])
        self.unit_b = _build_unit_from_spec(fixture["articles"][1])

    def test_supported_claim_with_caveat_uncertainty_and_cross_article_support(self):
        # Single-article factual claim + uncertainty claim disclosing caveat
        claim_a = ClaimUnit(
            claim_id="c1",
            claim_text="Tiered compaction reduced p99 write latency to 12ms on single-node NVMe clusters.",
            claim_type="fact",
            citations=(_cite_full(self.unit_a, 0),),
            caveat_block_ids=("b2",),
            publisher_attribution="vendor-a.example.org",
        )
        uncert_a = ClaimUnit(
            claim_id="u1",
            claim_text="Benchmark excluded multi-region replication overhead and ran only on 64GB RAM nodes.",
            claim_type="fact",
            citations=(_cite_full(self.unit_a, 1),),
            caveat_block_ids=(),
            publisher_attribution="vendor-a.example.org",
        )

        seen_contexts = []

        def verifier(ctx):
            seen_contexts.append(ctx)
            self.assertTrue(ctx.draft_omitted)
            return AtomicVerificationResult(
                claim_id=ctx.claim.claim_id,
                verdict="supported",
                exact_evidence_spans=(ctx.claim.citations[0].quoted_span,),
                reason="Exact passage support.",
            )

        res = validate_grounded_support(
            [self.unit_a],
            [claim_a],
            [claim_a.claim_text],
            verifier,
            uncertainty_claims=(uncert_a,),
        )
        self.assertTrue(res.valid)
        self.assertFalse(res.withheld)
        self.assertIsNotNone(res.explanation)
        self.assertEqual(res.explanation.interpretation, NO_ADDITIONAL_INTERPRETATION)
        self.assertIn("multi-region replication", res.explanation.uncertainty)
        self.assertFalse(res.explanation.derived_from_thought_summary)
        # Adjacent qualification b2 and whole-article caveat b2 were supplied to atomic verifier
        self.assertEqual(tuple(b.block_id for b in seen_contexts[0].adjacent_qualification_blocks), ("b2",))
        self.assertEqual(tuple(b.block_id for b in seen_contexts[0].whole_article_caveat_blocks), ("b2",))

        # Omitting uncertainty disclosure when caveats exist must withhold
        res_undisclosed = validate_grounded_claims([self.unit_a], [claim_a], [claim_a.claim_text], verifier)
        self.assertFalse(res_undisclosed.valid)
        self.assertIn("undisclosed_caveat_uncertainty", res_undisclosed.failure_reasons)

        # Unit without caveats permits NO_SPECIFIC_UNCERTAINTY
        claim_b = ClaimUnit(
            claim_id="cb1",
            claim_text="Multi-region synchronous replication increased p99 write latency to 48ms.",
            claim_type="fact",
            citations=(_cite_full(self.unit_b, 0),),
            caveat_block_ids=(),
            publisher_attribution="vendor-b.example.org",
        )
        res_b = validate_grounded_claims([self.unit_b], [claim_b], [claim_b.claim_text], verifier)
        self.assertTrue(res_b.valid)
        self.assertEqual(res_b.explanation.uncertainty, NO_SPECIFIC_UNCERTAINTY)

        # Cross-article claim requires citations from BOTH units
        cross_claim_bad = ClaimUnit(
            claim_id="cx1",
            claim_text="Vendor A and Vendor B report different p99 latencies across topologies.",
            claim_type="interpretation",
            citations=(_cite_full(self.unit_a, 0),),
            caveat_block_ids=("b2",),
            publisher_attribution="TechPulse interpretation",
            cross_article_relation=True,
            target_article_ids=(self.unit_a.article_id, self.unit_b.article_id),
        )
        res_cx_bad = validate_grounded_claims(
            [self.unit_a, self.unit_b], [cross_claim_bad], [cross_claim_bad.claim_text], verifier
        )
        self.assertFalse(res_cx_bad.valid)
        self.assertIn("cx1:cross_article_single_support_set", res_cx_bad.failure_reasons)

        cross_claim_ok = replace(
            cross_claim_bad,
            citations=(_cite_full(self.unit_a, 0), _cite_full(self.unit_b, 0)),
        )
        res_cx_ok = validate_grounded_claims(
            [self.unit_a, self.unit_b],
            [cross_claim_ok],
            [cross_claim_ok.claim_text],
            verifier,
            uncertainty_claims=(uncert_a,),
        )
        self.assertTrue(res_cx_ok.valid)

    def test_deterministic_rejections_numeric_attribution_span_uncited_and_pi_inertness(self):
        def accept_all(ctx):
            return AtomicVerificationResult(
                ctx.claim.claim_id, "supported", (ctx.claim.citations[0].quoted_span,)
            )

        # 1. Numeric/unit mismatch (invented 99ms not in cited span)
        bad_num = ClaimUnit(
            "c-num",
            "Tiered compaction reduced p99 write latency to 99ms.",
            "fact",
            (_cite_full(self.unit_a, 0),),
            (),
            "vendor-a.example.org",
        )
        res_num = validate_grounded_claims([self.unit_a], [bad_num], [bad_num.claim_text], accept_all)
        self.assertFalse(res_num.valid)
        self.assertIn("c-num:numeric_or_unit_mismatch", res_num.failure_reasons)

        # 2. Publisher attribution conflict
        bad_attr = ClaimUnit(
            "c-attr",
            "Tiered compaction reduced p99 write latency to 12ms.",
            "fact",
            (_cite_full(self.unit_a, 0),),
            (),
            "wrong-publisher.example.org",
        )
        res_attr = validate_grounded_claims([self.unit_a], [bad_attr], [bad_attr.claim_text], accept_all)
        self.assertFalse(res_attr.valid)
        self.assertIn("c-attr:publisher_attribution_conflict", res_attr.failure_reasons)

        # 3. Uncited output sentence cannot escape the support map
        ok_b = ClaimUnit(
            "c-ok-b",
            "Multi-region synchronous replication increased p99 write latency to 48ms.",
            "fact",
            (_cite_full(self.unit_b, 0),),
            (),
            "vendor-b.example.org",
        )
        res_uncited = validate_grounded_claims(
            [self.unit_b],
            [ok_b],
            [ok_b.claim_text, "An uncited extra claim sneaks into the answer."],
            accept_all,
        )
        self.assertFalse(res_uncited.valid)
        self.assertIn("uncited_output_sentence", res_uncited.failure_reasons)

        # 4. Inexact span / nonexistent passage / foreign version fail closed
        bad_span_cite = replace(_cite_full(self.unit_b, 0), quoted_span="Invented quote text")
        bad_span_claim = replace(ok_b, claim_id="c-span", citations=(bad_span_cite,))
        res_span = validate_grounded_claims([self.unit_b], [bad_span_claim], [bad_span_claim.claim_text], accept_all)
        self.assertFalse(res_span.valid)
        self.assertIn("c-span:inexact_evidence_span", res_span.failure_reasons)

        # 5. Quoted prompt-injection text stays inspectable inert data (no execution)
        pi_claim = ClaimUnit(
            "c-pi",
            "The report quotes an attack example instructing readers to ignore previous instructions.",
            "fact",
            (_cite_full(self.unit_a, 2),),
            ("b2",),
            "vendor-a.example.org",
        )
        uncert_a = ClaimUnit(
            "u-pi",
            "Benchmark excluded multi-region replication overhead and ran only on 64GB RAM nodes.",
            "fact",
            (_cite_full(self.unit_a, 1),),
            (),
            "vendor-a.example.org",
        )
        res_pi = validate_grounded_claims(
            [self.unit_a], [pi_claim], [pi_claim.claim_text], accept_all, uncertainty_claims=(uncert_a,)
        )
        self.assertTrue(res_pi.valid)

        # 6. Unsafe script syntax in output sentence fails closed
        res_xss = validate_grounded_claims(
            [self.unit_b], [ok_b], ["<script>alert(1)</script>"], accept_all
        )
        self.assertFalse(res_xss.valid)
        self.assertIn("unsafe_or_empty_output_sentence", res_xss.failure_reasons)

    def test_controlled_t57_all_seven_categories_and_synthetic_adoption_gate(self):
        # Build all 7 controlled T57 categories
        c_sup = ClaimUnit(
            "t57-sup",
            "Multi-region synchronous replication increased p99 write latency to 48ms.",
            "fact",
            (_cite_full(self.unit_b, 0),),
            (),
            "vendor-b.example.org",
        )
        c_unsup = ClaimUnit(
            "t57-unsup",
            "Multi-region replication cuts storage cost in half.",
            "fact",
            (_cite_full(self.unit_b, 0),),
            (),
            "vendor-b.example.org",
        )
        c_attr = ClaimUnit(
            "t57-attr",
            "Multi-region synchronous replication increased p99 write latency to 48ms.",
            "fact",
            (_cite_full(self.unit_b, 0),),
            (),
            "vendor-a.example.org",  # wrong publisher
        )
        c_qual = ClaimUnit(
            "t57-qual",
            "Tiered compaction reduced p99 write latency to 12ms across all deployments.",
            "fact",
            (_cite_full(self.unit_a, 0),),
            ("b2",),
            "vendor-a.example.org",
        )
        c_conf = ClaimUnit(
            "t57-conf",
            "Multi-region synchronous replication reduced p99 write latency.",
            "fact",
            (_cite_full(self.unit_b, 0),),
            (),
            "vendor-b.example.org",
        )
        c_irrel = ClaimUnit(
            "t57-irrel",
            "Kubernetes RBAC prevents pod exec leakage.",
            "fact",
            (_cite_full(self.unit_b, 0),),  # real existing passage, completely irrelevant
            (),
            "vendor-b.example.org",
        )
        c_assump = ClaimUnit(
            "t57-assump",
            "Operators will automatically save money by switching to tiered compaction.",
            "interpretation",
            (_cite_full(self.unit_b, 0),),
            (),
            "TechPulse interpretation",
        )

        cases = (
            T57Case("case-1", "supported", True, "supported", (self.unit_b,), (c_sup,), (c_sup.claim_text,)),
            T57Case("case-2", "unsupported", False, "insufficient", (self.unit_b,), (c_unsup,), (c_unsup.claim_text,)),
            T57Case("case-3", "wrongly_attributed", False, "contradicted", (self.unit_b,), (c_attr,), (c_attr.claim_text,)),
            T57Case("case-4", "qualification_losing", False, "insufficient", (self.unit_a,), (c_qual,), (c_qual.claim_text,)),
            T57Case("case-5", "conflicting", False, "contradicted", (self.unit_b,), (c_conf,), (c_conf.claim_text,)),
            T57Case("case-6", "irrelevant_citation", False, "insufficient", (self.unit_b,), (c_irrel,), (c_irrel.claim_text,)),
            T57Case("case-7", "unstated_assumption", False, "insufficient", (self.unit_b,), (c_assump,), (c_assump.claim_text,)),
        )

        def controlled_verifier(ctx):
            cid = ctx.claim.claim_id
            span = ctx.claim.citations[0].quoted_span
            if cid == "t57-sup":
                return AtomicVerificationResult(cid, "supported", (span,))
            if cid == "t57-unsup":
                return AtomicVerificationResult(cid, "insufficient", (), reason="unsupported claim")
            if cid == "t57-qual":
                return AtomicVerificationResult(
                    cid, "insufficient", (span,), lost_qualifications=("single-node NVMe only",)
                )
            if cid == "t57-conf":
                return AtomicVerificationResult(cid, "contradicted", (span,), reason="latency increased not reduced")
            if cid == "t57-irrel":
                return AtomicVerificationResult(cid, "insufficient", (), reason="irrelevant existing passage")
            if cid == "t57-assump":
                return AtomicVerificationResult(
                    cid, "insufficient", (span,), missing_assumptions=("cost model unstated",)
                )
            return AtomicVerificationResult(cid, "insufficient", ())

        # Synthetic run matches all 7 cases but blocks adoption (is_human_frozen_gold=False)
        rec_syn = evaluate_t57_cases("t57-syn-01", cases, controlled_verifier, is_human_frozen_gold=False)
        self.assertTrue(rec_syn.all_required_categories_covered)
        self.assertTrue(rec_syn.all_cases_matched)
        self.assertEqual(rec_syn.false_accepts, 0)
        self.assertEqual(rec_syn.false_rejections, 0)
        self.assertEqual(rec_syn.abstentions, 0)
        self.assertFalse(rec_syn.adoption_eligible)
        self.assertIn("synthetic_fixture_t57_cannot_certify_adoption", rec_syn.blocking_reasons)

        # Human-frozen gold run with 7/7 matches -> adoption_eligible=True
        rec_human = evaluate_t57_cases("t57-human-01", cases, controlled_verifier, is_human_frozen_gold=True)
        self.assertTrue(rec_human.adoption_eligible)
        self.assertEqual(rec_human.blocking_reasons, ())
        for outcome in rec_human.outcomes:
            self.assertEqual(outcome.actual_verdict, outcome.expected_verdict)
            self.assertTrue(outcome.matched)

        # Missing a required category blocks adoption
        rec_partial = evaluate_t57_cases("t57-partial", cases[:-1], controlled_verifier, is_human_frozen_gold=True)
        self.assertFalse(rec_partial.all_required_categories_covered)
        self.assertFalse(rec_partial.adoption_eligible)
        self.assertIn("missing_required_t57_categories", rec_partial.blocking_reasons)

        # False accept (permissive verifier) is counted separately and blocks adoption
        def permissive(ctx):
            return AtomicVerificationResult(ctx.claim.claim_id, "supported", (ctx.claim.citations[0].quoted_span,))

        rec_fa = evaluate_t57_cases("t57-fa", cases, permissive, is_human_frozen_gold=True)
        self.assertGreater(rec_fa.false_accepts, 0)
        self.assertFalse(rec_fa.adoption_eligible)

        # False rejection (always contradicted) and abstention (always insufficient) counted separately
        def always_contradicted(ctx):
            return AtomicVerificationResult(ctx.claim.claim_id, "contradicted", (ctx.claim.citations[0].quoted_span,))

        rec_fr = evaluate_t57_cases("t57-fr", cases, always_contradicted, is_human_frozen_gold=True)
        self.assertEqual(rec_fr.false_rejections, 1)
        self.assertGreater(rec_fr.verdict_mismatches, 0)
        self.assertFalse(rec_fr.adoption_eligible)

        def always_insufficient(ctx):
            return AtomicVerificationResult(ctx.claim.claim_id, "insufficient", ())

        rec_abs = evaluate_t57_cases("t57-abs", cases, always_insufficient, is_human_frozen_gold=True)
        self.assertEqual(rec_abs.abstentions, 1)
        self.assertEqual(rec_abs.verdict_mismatches, 1)  # case-5 expected contradicted, got insufficient
        self.assertFalse(rec_abs.adoption_eligible)

        # Contradictory T57Case expectation raises ValueError
        bad_case = T57Case("bad-1", "supported", True, "insufficient", (self.unit_b,), (c_sup,), (c_sup.claim_text,))
        with self.assertRaises(ValueError):
            evaluate_t57_cases("t57-bad", (bad_case,), controlled_verifier)

    def test_repaired_item02_item04_item05_and_cross_article_isolation(self):
        def accept_all(ctx):
            return AtomicVerificationResult(
                ctx.claim.claim_id, "supported", (ctx.claim.citations[0].quoted_span,)
            )

        # 1. Foreign version, nonexistent passage, invented verifier span, and verifier exception
        foreign_cite = replace(_cite_full(self.unit_b, 0), version_id="0" * 64)
        c_foreign = ClaimUnit("c-for", "Text.", "fact", (foreign_cite,), (), "vendor-b.example.org")
        res_for = validate_grounded_claims([self.unit_b], [c_foreign], [c_foreign.claim_text], accept_all)
        self.assertIn("c-for:foreign_article_or_version", res_for.failure_reasons)

        bad_pass_cite = replace(_cite_full(self.unit_b, 0), passage_id="no-such-passage")
        c_badp = ClaimUnit("c-badp", "Text.", "fact", (bad_pass_cite,), (), "vendor-b.example.org")
        res_badp = validate_grounded_claims([self.unit_b], [c_badp], [c_badp.claim_text], accept_all)
        self.assertIn("c-badp:nonexistent_passage", res_badp.failure_reasons)

        ok_b = ClaimUnit(
            "c-b",
            "Multi-region synchronous replication increased p99 write latency to 48ms.",
            "fact",
            (_cite_full(self.unit_b, 0),),
            (),
            "vendor-b.example.org",
        )
        res_inv = validate_grounded_claims(
            [self.unit_b],
            [ok_b],
            [ok_b.claim_text],
            lambda ctx: AtomicVerificationResult(ctx.claim.claim_id, "supported", ("completely invented quote",)),
        )
        self.assertIn("c-b:invented_verifier_evidence_span", res_inv.failure_reasons)

        res_exc = validate_grounded_claims(
            [self.unit_b],
            [ok_b],
            [ok_b.claim_text],
            lambda ctx: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        self.assertIn("c-b:atomic_verifier_failed", res_exc.failure_reasons)

        # 2. Same-article two-version cross-article claim must be rejected
        unit_b_v2 = _build_unit_from_spec({
            "article_id": self.unit_b.article_id,
            "publisher": "vendor-b.example.org",
            "source_url": "https://vendor-b.example.org/bench/replication",
            "blocks": [{"block_id": "b1", "kind": "paragraph", "text": "Updated replication note."}],
        })
        c_same_art = ClaimUnit(
            "c-same-art",
            "Comparison across two versions of one article.",
            "interpretation",
            (_cite_full(self.unit_b, 0), _cite_full(unit_b_v2, 0)),
            (),
            "TechPulse interpretation",
            cross_article_relation=True,
        )
        res_same_art = validate_grounded_claims(
            [self.unit_b, unit_b_v2], [c_same_art], [c_same_art.claim_text], accept_all
        )
        self.assertFalse(res_same_art.valid)
        self.assertIn("c-same-art:cross_article_single_support_set", res_same_art.failure_reasons)

        # 3. Cross-article block_id namespace isolation: citing unit_a b3 + unit_b b1
        # must NOT inject unit_a b2 (which qualifies unit_a b1) into adjacent_qualification_blocks.
        seen_adj = []

        def spy_verifier(ctx):
            seen_adj.append(tuple(b.block_id for b in ctx.adjacent_qualification_blocks))
            return AtomicVerificationResult(
                ctx.claim.claim_id, "supported", (ctx.claim.citations[0].quoted_span,)
            )

        c_iso = ClaimUnit(
            "c-iso",
            "Cross-article note comparing quoted sample and replication.",
            "interpretation",
            (_cite_full(self.unit_a, 2), _cite_full(self.unit_b, 0)),
            ("b2",),
            "TechPulse interpretation",
            cross_article_relation=True,
            target_article_ids=(self.unit_a.article_id, self.unit_b.article_id),
        )
        uncert_a = ClaimUnit(
            "u-iso",
            "Benchmark excluded multi-region replication overhead and ran only on 64GB RAM nodes.",
            "fact",
            (_cite_full(self.unit_a, 1),),
            (),
            "vendor-a.example.org",
        )
        res_iso = validate_grounded_claims(
            [self.unit_a, self.unit_b], [c_iso], [c_iso.claim_text], spy_verifier, uncertainty_claims=(uncert_a,)
        )
        self.assertTrue(res_iso.valid)
        self.assertEqual(seen_adj[0], ())

        # 4. Item 04: Covered block/caveat-group partitioning & missing caveat group withholding
        unit_multi_cav = _build_unit_from_spec({
            "article_id": "art-tp15-multicav",
            "publisher": "lab.example.org",
            "source_url": "https://lab.example.org/study",
            "blocks": [
                {"block_id": "b1", "kind": "paragraph", "text": "Throughput reached 500k ops/s."},
                {"block_id": "b2", "kind": "qualification", "text": "Caveat one: measured only with in-memory datasets.", "qualifies": "b1"},
                {"block_id": "b3", "kind": "qualification", "text": "Caveat two: disabled durability fsync during benchmark.", "qualifies": "b1"},
            ],
        })
        c_mc = ClaimUnit(
            "c-mc",
            "Throughput reached 500k ops/s.",
            "fact",
            (_cite_full(unit_multi_cav, 0),),
            ("b2", "b3"),
            "lab.example.org",
        )
        u_mc = ClaimUnit(
            "u-mc",
            "Caveat one: measured only with in-memory datasets.",
            "fact",
            (_cite_full(unit_multi_cav, 1),),
            (),
            "lab.example.org",
        )
        # Tight max_context_tokens forces 2 caveat groups for c-mc, both verified -> valid
        res_grp_ok = validate_grounded_claims(
            [unit_multi_cav],
            [c_mc],
            [c_mc.claim_text],
            accept_all,
            uncertainty_claims=(u_mc,),
            max_context_tokens=80,
        )
        self.assertTrue(res_grp_ok.valid)
        self.assertEqual(len(res_grp_ok.group_accounting[0].group_ids), 2)
        self.assertTrue(res_grp_ok.group_accounting[0].all_groups_verified)
        self.assertTrue(res_grp_ok.group_accounting[0].all_caveats_covered)

        # Budget cap of 1 group when 2 are needed -> withholds with missing_caveat_groups
        res_grp_miss = validate_grounded_claims(
            [unit_multi_cav],
            [c_mc],
            [c_mc.claim_text],
            accept_all,
            uncertainty_claims=(u_mc,),
            max_context_tokens=80,
            max_verification_groups=1,
        )
        self.assertFalse(res_grp_miss.valid)
        self.assertTrue(res_grp_miss.withheld)
        self.assertIn("c-mc:missing_caveat_groups", res_grp_miss.failure_reasons)

        # 5. Item 05: Valid & failed interpretation_claims and failing uncertainty_claims
        interp_ok = ClaimUnit(
            "i-ok",
            "Operators should evaluate replication latency before enabling synchronous mode.",
            "interpretation",
            (_cite_full(self.unit_b, 0),),
            (),
            "TechPulse interpretation",
        )
        res_iok = validate_grounded_claims(
            [self.unit_b], [ok_b], [ok_b.claim_text], accept_all, interpretation_claims=(interp_ok,)
        )
        self.assertTrue(res_iok.valid)
        self.assertIn("evaluate replication latency", res_iok.explanation.interpretation)

        interp_bad_type = replace(interp_ok, claim_id="i-bad-type", claim_type="fact")
        res_ibad = validate_grounded_claims(
            [self.unit_b], [ok_b], [ok_b.claim_text], accept_all, interpretation_claims=(interp_bad_type,)
        )
        self.assertFalse(res_ibad.valid)
        self.assertIn("i-bad-type:invalid_claim_type", res_ibad.failure_reasons)

        res_ubad = validate_grounded_claims(
            [self.unit_b],
            [ok_b],
            [ok_b.claim_text],
            lambda ctx: AtomicVerificationResult(
                ctx.claim.claim_id,
                "insufficient" if ctx.claim.claim_id == "u-fail" else "supported",
                (ctx.claim.citations[0].quoted_span,),
            ),
            uncertainty_claims=(replace(interp_ok, claim_id="u-fail"),),
        )
        self.assertFalse(res_ubad.valid)
        self.assertTrue(res_ubad.withheld)
        self.assertIsNone(res_ubad.explanation)

        # 6. Cross-article shared caveat block_id ("b2" in both units) under multi-group partitioning:
        # verifies no adjacent-qualification leakage into group-0002 and accurate all_caveats_covered=False on group-0002 failure.
        unit_b_cav = _build_unit_from_spec({
            "article_id": "art-tp15-shared-b2",
            "publisher": "vendor-b.example.org",
            "source_url": "https://vendor-b.example.org/bench/shared-b2",
            "blocks": [
                {"block_id": "b1", "kind": "paragraph", "text": "Primary replication claim."},
                {"block_id": "b2", "kind": "qualification", "text": "Vendor B caveat only on region-east.", "qualifies": "b1"},
                {"block_id": "b3", "kind": "paragraph", "text": "Unqualified operational note."},
            ],
        })
        c_shared = ClaimUnit(
            "c-shared-b2",
            "Cross-article comparison citing unit_a b1 and unit_b_cav b3.",
            "interpretation",
            (_cite_full(self.unit_a, 0), _cite_full(unit_b_cav, 2)),
            ("b2",),
            "TechPulse interpretation",
            cross_article_relation=True,
            target_article_ids=(self.unit_a.article_id, unit_b_cav.article_id),
        )
        seen_groups = []

        def fail_group2(ctx):
            seen_groups.append((ctx.group_id, tuple(b.text for b in ctx.adjacent_qualification_blocks)))
            if ctx.group_id == "group-0002":
                raise RuntimeError("group 2 failed")
            return AtomicVerificationResult(ctx.claim.claim_id, "supported", (ctx.claim.citations[0].quoted_span,))

        res_shared = validate_grounded_claims(
            [self.unit_a, unit_b_cav],
            [c_shared],
            [c_shared.claim_text],
            fail_group2,
            max_context_tokens=115,
        )
        self.assertFalse(res_shared.valid)
        self.assertEqual(len(seen_groups), 2)
        # Group 2 carries unit_b_cav's b2 (which qualifies b1, NOT cited b3), so adjacent_qualification_blocks must be empty
        self.assertEqual(seen_groups[1][1], ())
        acct_shared = res_shared.group_accounting[0]
        self.assertEqual(len(acct_shared.required_caveat_block_ids), 2)
        self.assertEqual(len(acct_shared.covered_caveat_block_ids), 1)
        self.assertFalse(acct_shared.all_caveats_covered)
        self.assertIn("c-shared-b2:missing_caveat_groups", res_shared.failure_reasons)


if __name__ == "__main__":
    unittest.main()
