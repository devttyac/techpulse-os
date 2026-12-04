"""Unit tests for TP13 / AC-TP13 semantic judgment, history comparison, and caches."""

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
    CandidateResourceEnvelope,
    ComparisonCache,
    DiscoveryProvenance,
    EventDossier,
    HistorySnapshot,
    LocalCandidateBinding,
    PairComparisonResult,
    SemanticAssessmentCache,
    SemanticChunkAssessment,
    assess_whole_article,
    evaluate_novelty,
    prepare_curation_input,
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
    build_source_unit,
)
from src.run_coordinator import capture_zone_rules, frozen_window
from src.synthesizer import assess_curation_candidates as synth_assess_curation_candidates


FIXTURE_PATH = ROOT / "tests" / "fixtures" / "tp13_cases.json"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_candidate(*, max_context=4096, reserved=1024) -> LocalCandidateBinding:
    return LocalCandidateBinding(
        schema_version=1,
        candidate_id="qwen3-1.7b-tp13-fixture",
        model_id="Qwen/Qwen3-1.7B",
        pinned_revision="fixture-rev-tp13",
        artifact_sha256="1" * 64,
        license_spdx="Apache-2.0",
        license_reviewed=True,
        runtime_package="transformers",
        runtime_version="4.51.0-fixture",
        inference_mode="non_thinking_text_only",
        max_context_tokens=max_context,
        reserved_overhead_tokens=reserved,
        resources=CandidateResourceEnvelope(4096, 4, 30, 0),
        evaluation_status="evaluation_only",
        production_adopted=False,
        paid_fallback_allowed=False,
    )


def _make_article_unit(article_id: str, blocks: tuple[SourceBlock, ...]):
    body = "\n".join(b.text for b in blocks)
    pub = DateEvidence(
        "publisher_publication", "known", "2026-10-06", "meta:date",
        "day", "", "example.org", (), "",
    )
    checks = tuple(
        CompletionCheck(cid, "passed", f"ref:{cid}:ok")
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    return build_source_unit(
        article_id=article_id,
        source_kind="publisher_article",
        unit_scope="single_html_article",
        publication=PublicationProvenance("example.org", f"https://example.org/{article_id}", (pub,)),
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


class TestCurationSemanticHistoryTP13(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        self.candidate = _make_candidate()
        self.sgt_rules = capture_zone_rules("Asia/Singapore")
        self.sgt_window = frozen_window(
            datetime.fromisoformat("2026-10-07T22:00:00+00:00"),
            self.sgt_rules,
        )
        self.utc_rules = capture_zone_rules("UTC")
        self.utc_window = frozen_window(
            datetime.fromisoformat("2026-10-08T02:00:00+00:00"),
            self.utc_rules,
        )
        self.dossiers = tuple(
            EventDossier(
                dossier_id=d["dossier_id"],
                event_id=d["event_id"],
                episode_id=d["episode_id"],
                article_id=d["article_id"],
                version_id=d["version_id"],
                supported_facts=tuple(d["supported_facts"]),
                qualifications=tuple(d["qualifications"]),
                lexical_terms=tuple(d["lexical_terms"]),
            )
            for d in self.fixture["dossiers"]
        )
        self.history = HistorySnapshot(
            history_revision=self.fixture["history_revision"],
            history_complete=True,
            dossiers=self.dossiers,
        )

    def _eligible(self, article_id: str, blocks: tuple[SourceBlock, ...], *, candidate=None, window=None, rules=None):
        unit = _make_article_unit(article_id, blocks)
        dec = prepare_curation_input(
            unit,
            window or self.sgt_window,
            rules or self.sgt_rules,
            candidate or self.candidate,
            discovery=DiscoveryProvenance(edition="devops"),
        )
        self.assertEqual(dec.status, "eligible")
        return dec.curation_input

    def test_normal_whole_article_meaningful_update_and_new_via_synthesizer_handoff(self):
        c0, c1 = self.fixture["expected_domain_cases"]
        inp_upd = self._eligible(
            c0["article_id"],
            (
                SourceBlock("b1", "heading", c0["title"], SourceLocator("html", {"selector": "h1"})),
                SourceBlock("b2", "paragraph", c0["body"], SourceLocator("html", {"selector": "p1"})),
                SourceBlock(
                    "b3", "qualification", "Applies to Kubernetes 1.29-1.31.",
                    SourceLocator("html", {"selector": "aside"}),
                    relations=(BlockRelation("qualifies", "b2"),),
                ),
            ),
        )
        inp_new = self._eligible(
            c1["article_id"],
            (
                SourceBlock("b1", "heading", c1["title"], SourceLocator("html", {"selector": "h1"})),
                SourceBlock("b2", "paragraph", c1["body"], SourceLocator("html", {"selector": "p1"})),
            ),
        )

        def assessor(curation_input, chunk):
            if curation_input.article_id == c0["article_id"]:
                return SemanticChunkAssessment(
                    chunk_id=chunk.chunk_id,
                    block_ids=chunk.block_ids,
                    proposed_primary_domain="sec",
                    secondary_tags=("devops", "sec"),  # duplicate primary must be filtered out
                    usefulness_band="substantive_actionable",
                    supporting_passage_ids=(chunk.passage_ids[1],),
                    caveat_block_ids=("b3",),
                    rationale_basis="whole_article_main_purpose",
                    explanation="Main purpose is mitigating kubectl exec credential leakage.",
                )
            return SemanticChunkAssessment(
                chunk_id=chunk.chunk_id,
                block_ids=chunk.block_ids,
                proposed_primary_domain="finops",
                secondary_tags=("ai", "cloud"),
                usefulness_band="substantive_explanatory",
                supporting_passage_ids=(chunk.passage_ids[1],),
                caveat_block_ids=(),
                rationale_basis="whole_article_main_purpose",
                explanation="Main purpose is measuring spot GPU preemption cost tradeoffs.",
            )

        def comparator(curation_input, target, full_body):
            target_id = target.dossier_id if isinstance(target, EventDossier) else target.article_id
            target_kind = "dossier" if isinstance(target, EventDossier) else "same_run"
            if curation_input.article_id == c0["article_id"] and target_id == "dos-kubectl-001":
                return PairComparisonResult(
                    target_id=target_id,
                    target_kind=target_kind,
                    verdict="same",
                    supporting_passage_ids=(curation_input.unit.passages[1].passage_id,),
                    absent_before_info=c0["absent_before_info"],
                    practical_effect=c0["practical_effect"],
                    reason="Upstream fix changes operator mitigation.",
                )
            return PairComparisonResult(
                target_id=target_id,
                target_kind=target_kind,
                verdict="distinct",
                supporting_passage_ids=(),
                reason="Distinct event.",
            )

        results = synth_assess_curation_candidates(
            [inp_upd, inp_new],
            self.history,
            assessor,
            comparator,
        )
        self.assertEqual(len(results), 2)

        r0 = results[0]
        self.assertTrue(r0.eligible_for_ranking)
        self.assertEqual(r0.disposition, "qualified")
        self.assertEqual(r0.semantic.primary_domain, "sec")
        self.assertEqual(r0.semantic.secondary_tags, ("devops",))
        self.assertEqual(r0.semantic.usefulness_band, "substantive_actionable")
        self.assertEqual(r0.semantic.caveat_block_ids, ("b3",))
        self.assertEqual(r0.novelty.decision, "meaningful_update")
        self.assertEqual(r0.novelty.matched_event_id, "evt-kubectl-exec-cve")
        self.assertEqual(r0.novelty.completed_comparisons, 2)

        r1 = results[1]
        self.assertTrue(r1.eligible_for_ranking)
        self.assertEqual(r1.semantic.primary_domain, "finops")
        self.assertEqual(r1.semantic.secondary_tags, ("ai", "cloud"))
        self.assertEqual(r1.novelty.decision, "new")
        # Must compare against 2 dossiers + 1 prior qualified same-run candidate = 3
        self.assertEqual(r1.novelty.total_required_comparisons, 3)
        self.assertEqual(r1.novelty.completed_comparisons, 3)

    def test_keyword_mention_and_conflicting_chunks_cannot_become_supported_primary(self):
        tight_candidate = _make_candidate(max_context=120, reserved=80)  # effective_body_tokens=40
        inp = self._eligible(
            "art-tp13-conflict",
            (
                SourceBlock("b1", "paragraph", "Kubernetes security vulnerability advisory with concrete RBAC mitigation steps.", SourceLocator("html", {"selector": "p1"})),
                SourceBlock("b2", "paragraph", "Distributed SQL query engine planner cost-based optimization benchmark.", SourceLocator("html", {"selector": "p2"})),
            ),
            candidate=tight_candidate,
        )
        self.assertGreaterEqual(len(inp.coverage_manifest.chunks), 2)

        # Keyword-mention rationale must abstain, never produce a primary domain.
        def keyword_assessor(curation_input, chunk):
            return SemanticChunkAssessment(
                chunk_id=chunk.chunk_id,
                block_ids=chunk.block_ids,
                proposed_primary_domain="devops",
                secondary_tags=(),
                usefulness_band="substantive_explanatory",
                supporting_passage_ids=(chunk.passage_ids[0],),
                caveat_block_ids=(),
                rationale_basis="keyword_mention",
                explanation="Mentions Kubernetes.",
            )

        res_kw = assess_whole_article(inp, keyword_assessor)
        self.assertEqual(res_kw.status, "abstained")
        self.assertIsNone(res_kw.primary_domain)
        self.assertEqual(res_kw.reason, "unsupported_rationale_basis")

        # Conflicting chunk primaries must abstain (never majority-vote away).
        def conflicting_assessor(curation_input, chunk):
            domain = "sec" if chunk.chunk_id == "chunk-0001" else "data"
            return SemanticChunkAssessment(
                chunk_id=chunk.chunk_id,
                block_ids=chunk.block_ids,
                proposed_primary_domain=domain,
                secondary_tags=(),
                usefulness_band="substantive_explanatory",
                supporting_passage_ids=(chunk.passage_ids[0],),
                caveat_block_ids=(),
                rationale_basis="whole_article_main_purpose",
                explanation=f"Chunk argues for {domain}.",
            )

        res_conflict = assess_whole_article(inp, conflicting_assessor)
        self.assertEqual(res_conflict.status, "abstained")
        self.assertIsNone(res_conflict.primary_domain)
        self.assertEqual(res_conflict.reason, "conflicting_chunk_primary_domains")

    def test_insufficient_substance_abstention_and_invalid_citations_fail_closed(self):
        inp = self._eligible(
            "art-tp13-fluff",
            (SourceBlock("b1", "paragraph", "AI will transform everything in the coming decade.", SourceLocator("html", {"selector": "p1"})),),
        )

        def fluff_assessor(curation_input, chunk):
            return SemanticChunkAssessment(
                chunk_id=chunk.chunk_id,
                block_ids=chunk.block_ids,
                proposed_primary_domain="ai",
                secondary_tags=(),
                usefulness_band="insufficient_substance",
                supporting_passage_ids=(chunk.passage_ids[0],),
                caveat_block_ids=(),
                rationale_basis="whole_article_main_purpose",
                explanation="Vague prediction without supporting mechanisms.",
            )

        res_fluff = assess_whole_article(inp, fluff_assessor)
        self.assertEqual(res_fluff.status, "abstained")
        self.assertIsNone(res_fluff.primary_domain)
        self.assertEqual(res_fluff.usefulness_band, "insufficient_substance")

        # Fabricated passage citation fails closed (deferred)
        def bad_cite_assessor(curation_input, chunk):
            return SemanticChunkAssessment(
                chunk_id=chunk.chunk_id,
                block_ids=chunk.block_ids,
                proposed_primary_domain="ai",
                secondary_tags=(),
                usefulness_band="substantive_explanatory",
                supporting_passage_ids=("nonexistent-passage-id",),
                caveat_block_ids=(),
                rationale_basis="whole_article_main_purpose",
                explanation="Cites fabricated passage.",
            )

        res_cite = assess_whole_article(inp, bad_cite_assessor)
        self.assertEqual(res_cite.status, "deferred")
        self.assertEqual(res_cite.reason, "invalid_supporting_passage_citation")

    def test_exact_valid_semantic_cache_reuses_across_timezone_and_misses_on_policy_or_body_change(self):
        blocks = (SourceBlock("b1", "paragraph", "Concrete kernel eBPF verifier optimization.", SourceLocator("html", {"selector": "p1"})),)
        inp_sgt = self._eligible("art-tp13-cache", blocks, window=self.sgt_window, rules=self.sgt_rules)
        inp_utc = self._eligible("art-tp13-cache", blocks, window=self.utc_window, rules=self.utc_rules)
        cache = SemanticAssessmentCache()
        calls = []

        def assessor(curation_input, chunk):
            calls.append(chunk.chunk_id)
            return SemanticChunkAssessment(
                chunk_id=chunk.chunk_id,
                block_ids=chunk.block_ids,
                proposed_primary_domain="arch",
                secondary_tags=(),
                usefulness_band="substantive_explanatory",
                supporting_passage_ids=(chunk.passage_ids[0],),
                caveat_block_ids=(),
                rationale_basis="whole_article_main_purpose",
                explanation="Explains eBPF verifier internals.",
            )

        first = assess_whole_article(inp_sgt, assessor, cache=cache)
        second = assess_whole_article(inp_utc, assessor, cache=cache)
        self.assertEqual(len(calls), 1)
        self.assertFalse(first.from_cache)
        self.assertTrue(second.from_cache)
        self.assertEqual(second.primary_domain, "arch")

        # Body change produces new semantic_cache_key and misses cache.
        inp_changed = self._eligible(
            "art-tp13-cache",
            (SourceBlock("b1", "paragraph", "Updated kernel eBPF verifier optimization.", SourceLocator("html", {"selector": "p1"})),),
        )
        third = assess_whole_article(inp_changed, assessor, cache=cache)
        self.assertEqual(len(calls), 2)
        self.assertFalse(third.from_cache)

        # Candidate binding change produces new semantic_cache_key and misses cache.
        other_candidate = replace(self.candidate, pinned_revision="fixture-rev-tp13-v2")
        inp_other_cand = self._eligible("art-tp13-cache", blocks, candidate=other_candidate)
        fourth = assess_whole_article(inp_other_cand, assessor, cache=cache)
        self.assertEqual(len(calls), 3)
        self.assertFalse(fourth.from_cache)

    def test_missing_history_superficial_change_unfinished_budget_and_full_body_retrieval(self):
        inp = self._eligible(
            "art-tp13-hist",
            (SourceBlock("b1", "paragraph", "Retitled coverage of kubectl exec credential leakage.", SourceLocator("html", {"selector": "p1"})),),
        )

        # 1. Incomplete history -> uncertain (never new)
        incomplete_history = replace(self.history, history_complete=False)
        res_missing = evaluate_novelty(inp, incomplete_history, lambda *_: None)
        self.assertEqual(res_missing.decision, "uncertain")
        self.assertEqual(res_missing.reason, "missing_required_event_history")

        # 2. Superficial URL/headline/hash change -> repeated (never meaningful_update)
        def superficial_comparator(curation_input, target, full_body):
            if isinstance(target, EventDossier) and target.dossier_id == "dos-kubectl-001":
                return PairComparisonResult(
                    target_id=target.dossier_id,
                    target_kind="dossier",
                    verdict="same",
                    supporting_passage_ids=(curation_input.unit.passages[0].passage_id,),
                    absent_before_info="New headline only",
                    practical_effect="None",
                    superficial_change_only=True,
                    reason="Retitled repeat of same advisory.",
                )
            return PairComparisonResult(target.dossier_id, "dossier", "distinct", ())

        res_rep = evaluate_novelty(inp, self.history, superficial_comparator)
        self.assertEqual(res_rep.decision, "repeated")
        self.assertEqual(res_rep.matched_event_id, "evt-kubectl-exec-cve")

        # 3. Unfinished comparison budget -> deferred (never new)
        res_budget = evaluate_novelty(
            inp,
            self.history,
            lambda ci, t, fb: PairComparisonResult(t.dossier_id, "dossier", "distinct", ()),
            max_comparisons_budget=1,  # 2 dossiers required
        )
        self.assertEqual(res_budget.decision, "deferred")
        self.assertEqual(res_budget.reason, "unfinished_history_comparison_budget")
        self.assertEqual(res_budget.completed_comparisons, 1)
        self.assertEqual(res_budget.total_required_comparisons, 2)

        # 4. Needs full saved comparison body -> missing body yields uncertain
        def needs_body_comparator(curation_input, target, full_body):
            if full_body is None and target.dossier_id == "dos-kubectl-001":
                return PairComparisonResult(
                    target_id=target.dossier_id,
                    target_kind="dossier",
                    verdict="uncertain",
                    supporting_passage_ids=(),
                    needs_full_body=True,
                    used_full_body=False,
                )
            return PairComparisonResult(
                target_id=target.dossier_id,
                target_kind="dossier",
                verdict="distinct",
                supporting_passage_ids=(),
                used_full_body=full_body is not None,
            )

        res_no_body = evaluate_novelty(inp, self.history, needs_body_comparator)
        self.assertEqual(res_no_body.decision, "uncertain")
        self.assertEqual(res_no_body.reason, "missing_required_comparison_body")

        # Supply exact matching full saved body -> succeeds and caches comparison
        saved_prior = _make_article_unit(
            "art-prior-kubectl",
            (SourceBlock("b1", "paragraph", "Prior advisory text.", SourceLocator("html", {"selector": "p1"})),),
        )
        exact_dossier = replace(self.dossiers[0], version_id=saved_prior.version_id)
        exact_history = replace(self.history, dossiers=(exact_dossier, self.dossiers[1]))
        comp_cache = ComparisonCache()
        res_with_body = evaluate_novelty(
            inp,
            exact_history,
            needs_body_comparator,
            full_body_lookup=lambda vid: saved_prior if vid == saved_prior.version_id else None,
            cache=comp_cache,
        )
        self.assertEqual(res_with_body.decision, "new")
        self.assertEqual(res_with_body.completed_comparisons, 2)
        self.assertEqual(len(comp_cache), 2)

        # Second call reuses exact-valid comparison cache (2 cache hits, 0 comparator calls)
        res_cached = evaluate_novelty(
            inp,
            exact_history,
            lambda *_: (_ for _ in ()).throw(AssertionError("should hit cache")),
            cache=comp_cache,
        )
        self.assertEqual(res_cached.decision, "new")
        self.assertEqual(res_cached.cache_hits, 2)

    def test_tampered_curation_input_dropped_chunk_and_forged_cache_key_fail_closed(self):
        tight_candidate = _make_candidate(max_context=120, reserved=80)
        inp = self._eligible(
            "art-tp13-tamper",
            (
                SourceBlock("b1", "paragraph", "First substantial section about kernel memory safety.", SourceLocator("html", {"selector": "p1"})),
                SourceBlock("b2", "paragraph", "Second substantial section about allocator isolation.", SourceLocator("html", {"selector": "p2"})),
            ),
            candidate=tight_candidate,
        )
        self.assertGreaterEqual(len(inp.coverage_manifest.chunks), 2)

        def ok_assessor(curation_input, chunk):
            return SemanticChunkAssessment(
                chunk_id=chunk.chunk_id,
                block_ids=chunk.block_ids,
                proposed_primary_domain="sec",
                secondary_tags=(),
                usefulness_band="substantive_explanatory",
                supporting_passage_ids=(chunk.passage_ids[0],),
                caveat_block_ids=(),
                rationale_basis="whole_article_main_purpose",
                explanation="Kernel safety analysis.",
            )

        # 1. Non-CoverageManifest object must fail closed without AttributeError
        res_obj = assess_whole_article(replace(inp, coverage_manifest=object()), ok_assessor)
        self.assertEqual(res_obj.status, "deferred")
        self.assertIn("invalid_curation_input", res_obj.reason)

        # 2. Dropped chunk from 2-chunk manifest must fail closed
        dropped_manifest = replace(inp.coverage_manifest, chunks=(inp.coverage_manifest.chunks[0],))
        res_drop = assess_whole_article(replace(inp, coverage_manifest=dropped_manifest), ok_assessor)
        self.assertEqual(res_drop.status, "deferred")
        self.assertIn("invalid_curation_input", res_drop.reason)

        # 3. Forged semantic_cache_key must fail closed and never hit cache
        cache = SemanticAssessmentCache()
        assess_whole_article(inp, ok_assessor, cache=cache)
        forged_inp = replace(inp, semantic_cache_key="0" * 64)
        self.assertIsNone(cache.get(forged_inp))
        res_forged = assess_whole_article(forged_inp, ok_assessor, cache=cache)
        self.assertEqual(res_forged.status, "deferred")
        self.assertIn("invalid_curation_input", res_forged.reason)

    def test_novelty_tampered_input_unenforced_full_body_same_run_duplicate_and_same_plus_uncertain(self):
        inp = self._eligible(
            "art-tp13-edge",
            (SourceBlock("b1", "paragraph", "Concrete update on storage engine compaction.", SourceLocator("html", {"selector": "p1"})),),
        )

        # 1. Non-JSON / forged candidate_binding_digest and mismatched identity fail closed
        res_nan = evaluate_novelty(
            replace(inp, candidate_binding_digest=float("nan")),
            self.history,
            lambda *_: None,
        )
        self.assertEqual(res_nan.decision, "uncertain")
        self.assertEqual(res_nan.reason, "invalid_curation_input")

        res_id = evaluate_novelty(
            replace(inp, article_id="forged-id"),
            self.history,
            lambda *_: None,
        )
        self.assertEqual(res_id.decision, "uncertain")
        self.assertEqual(res_id.reason, "invalid_curation_input")

        # 2. Full-body retry that returns used_full_body=False fails closed as uncertain
        saved_prior = _make_article_unit(
            "art-prior-kubectl",
            (SourceBlock("b1", "paragraph", "Prior advisory text.", SourceLocator("html", {"selector": "p1"})),),
        )
        exact_dossier = replace(self.dossiers[0], version_id=saved_prior.version_id)
        exact_history = replace(self.history, dossiers=(exact_dossier,))

        def lazy_comparator(curation_input, target, full_body):
            if full_body is None:
                return PairComparisonResult(
                    target_id=target.dossier_id,
                    target_kind="dossier",
                    verdict="uncertain",
                    supporting_passage_ids=(),
                    needs_full_body=True,
                    used_full_body=False,
                )
            # Ignores full_body and claims distinct with used_full_body=False
            return PairComparisonResult(
                target_id=target.dossier_id,
                target_kind="dossier",
                verdict="distinct",
                supporting_passage_ids=(),
                needs_full_body=True,
                used_full_body=False,
            )

        res_lazy = evaluate_novelty(
            inp,
            exact_history,
            lazy_comparator,
            full_body_lookup=lambda vid: saved_prior if vid == saved_prior.version_id else None,
        )
        self.assertEqual(res_lazy.decision, "uncertain")
        self.assertEqual(res_lazy.reason, "full_body_comparison_not_used")

        # 3. Duplicate same-run inputs cannot both qualify as new
        def ok_assessor(curation_input, chunk):
            return SemanticChunkAssessment(
                chunk_id=chunk.chunk_id,
                block_ids=chunk.block_ids,
                proposed_primary_domain="data",
                secondary_tags=(),
                usefulness_band="substantive_explanatory",
                supporting_passage_ids=(chunk.passage_ids[0],),
                caveat_block_ids=(),
                rationale_basis="whole_article_main_purpose",
                explanation="Storage compaction mechanics.",
            )

        def distinct_comparator(curation_input, target, full_body):
            tid = target.dossier_id if isinstance(target, EventDossier) else target.article_id
            tkind = "dossier" if isinstance(target, EventDossier) else "same_run"
            return PairComparisonResult(tid, tkind, "distinct", ())

        dup_results = synth_assess_curation_candidates(
            [inp, inp], self.history, ok_assessor, distinct_comparator
        )
        self.assertTrue(dup_results[0].eligible_for_ranking)
        self.assertFalse(dup_results[1].eligible_for_ranking)
        self.assertEqual(dup_results[1].disposition, "repeated")
        self.assertEqual(dup_results[1].reason, "exact_same_run_duplicate")

        # 4. Same + uncertain across two dossiers fails closed to uncertain
        def mixed_comparator(curation_input, target, full_body):
            if target.dossier_id == "dos-kubectl-001":
                return PairComparisonResult(
                    target.dossier_id,
                    "dossier",
                    "same",
                    (curation_input.unit.passages[0].passage_id,),
                    absent_before_info="New detail",
                    practical_effect="New action",
                )
            return PairComparisonResult(target.dossier_id, "dossier", "uncertain", ())

        res_mixed = evaluate_novelty(inp, self.history, mixed_comparator)
        self.assertEqual(res_mixed.decision, "uncertain")
        self.assertEqual(res_mixed.reason, "uncertain_event_comparison")

        # 5. Invalid eligible_inputs container raises ValueError
        with self.assertRaises(ValueError):
            synth_assess_curation_candidates("not-a-list", self.history, ok_assessor, distinct_comparator)


if __name__ == "__main__":
    unittest.main()
