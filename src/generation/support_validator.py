"""TP15 shared locator-aware claim validator and controlled T57 harness.

Implements Design C06 deterministic + separately prompted atomic verification:
- Treats source text, metadata, and quoted prompt-injection attacks as inert data.
- Rejects foreign article/version identities, nonexistent passages, inexact
  evidence spans, unsafe output syntax, numeric/unit mismatches, publisher
  attribution conflicts, uncited output sentences, and single-article citations
  on cross-article claims.
- Invokes a separate atomic verifier per claim with the originating draft
  omitted, supplying cited blocks, adjacent qualifications, and whole-article
  caveat inventories.
- Withholds completed grounded output whenever any claim or explanation check
  fails; builds and validates AnswerExplanation (evidence_support,
  interpretation, uncertainty) under C06 step 6 rules.
"""

from dataclasses import asdict
import hashlib
import json
import re
from typing import Callable

from src.evidence_contracts import SourceBlock, SourceUnit, validate_source_unit
from src.generation.support_contracts import (
    CLAIM_TYPES,
    NO_ADDITIONAL_INTERPRETATION,
    NO_SPECIFIC_UNCERTAINTY,
    SUPPORT_SCHEMA_VERSION,
    SUPPORT_VERDICTS,
    T57_CATEGORIES,
    AnswerExplanation,
    AtomicVerificationContext,
    AtomicVerificationResult,
    CitationRef,
    ClaimUnit,
    ContextGroupAccounting,
    T57Case,
    T57CaseOutcome,
    T57EvaluationReceipt,
    ValidatedSupportMap,
)


ClaimVerifier = Callable[[AtomicVerificationContext], AtomicVerificationResult]

_UNSAFE_SYNTAX_RE = re.compile(r"(?:<\s*script\b|javascript\s*:|\x00)", re.IGNORECASE)
# Matches signed/currency numeric figures with optional units/percent/version segments
_NUMERIC_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[+-]?\$?\d+(?:,\d{3})*(?:\.\d+)*(?:\s?(?:%|µs|[A-Za-z]{1,6}))?)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_CONTRADICTION_FAILURE_SUFFIXES = (
    ":publisher_attribution_conflict",
    ":numeric_or_unit_mismatch",
)


def _canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _nonempty_str(value: object) -> bool:
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def _normalize_numeric(token: str) -> str:
    return re.sub(r"\s+", "", token.replace(",", "").lower())


def _extract_numeric_tokens(text: str) -> frozenset[str]:
    return frozenset(_normalize_numeric(m.group(0)) for m in _NUMERIC_TOKEN_RE.finditer(text))


def _estimate_tokens(text: str) -> int:
    return max(1, len(text.split()), (len(text.encode("utf-8")) + 3) // 4) + 12


def _withheld_map(
    bound_versions: tuple[tuple[str, str], ...],
    claims: tuple[ClaimUnit, ...],
    verdicts: tuple[AtomicVerificationResult, ...],
    failures: list[str],
    group_accounting: tuple[ContextGroupAccounting, ...] = (),
) -> ValidatedSupportMap:
    dedup_failures = tuple(dict.fromkeys(failures)) or ("validation_failed",)
    core = {
        "schema_version": SUPPORT_SCHEMA_VERSION,
        "valid": False,
        "withheld": True,
        "bound_unit_versions": [list(pair) for pair in bound_versions],
        "claims": [asdict(c) for c in claims],
        "verdicts": [asdict(v) for v in verdicts],
        "group_accounting": [asdict(g) for g in group_accounting],
        "failure_reasons": list(dedup_failures),
    }
    return ValidatedSupportMap(
        schema_version=SUPPORT_SCHEMA_VERSION,
        valid=False,
        withheld=True,
        bound_unit_versions=bound_versions,
        claims=claims,
        verdicts=verdicts,
        explanation=None,
        failure_reasons=dedup_failures,
        support_map_digest=_canonical_digest(core),
        group_accounting=group_accounting,
    )


def _partition_caveat_groups(
    claim_text: str,
    cited_blocks: list[SourceBlock],
    whole_caveats: list[tuple[str, SourceBlock]],
    max_context_tokens: int | None,
) -> tuple[list[tuple[tuple[str, SourceBlock], ...]] | None, str]:
    """Partition whole-article caveats into bounded groups without truncating any caveat."""
    if max_context_tokens is None:
        return [tuple(whole_caveats)], ""
    if type(max_context_tokens) is not int or max_context_tokens <= 0:
        return None, "invalid_context_budget"

    base_tokens = _estimate_tokens(claim_text) + sum(_estimate_tokens(b.text) for b in cited_blocks)
    if base_tokens > max_context_tokens:
        return None, "context_exceeds_window"
    if not whole_caveats:
        return [()], ""

    groups: list[tuple[tuple[str, SourceBlock], ...]] = []
    current: list[tuple[str, SourceBlock]] = []
    current_tokens = base_tokens
    for scoped_id, cav in whole_caveats:
        cav_tokens = _estimate_tokens(cav.text)
        if base_tokens + cav_tokens > max_context_tokens:
            return None, "missing_caveat_groups"
        if current and current_tokens + cav_tokens > max_context_tokens:
            groups.append(tuple(current))
            current = [(scoped_id, cav)]
            current_tokens = base_tokens + cav_tokens
        else:
            current.append((scoped_id, cav))
            current_tokens += cav_tokens
    if current:
        groups.append(tuple(current))
    return groups, ""


def _validate_single_claim_and_verify(
    claim: ClaimUnit,
    unit_map: dict[tuple[str, str], SourceUnit],
    claim_verifier: ClaimVerifier,
    *,
    allowed_claim_types: frozenset[str] = CLAIM_TYPES,
    max_context_tokens: int | None = None,
    max_verification_groups: int | None = None,
) -> tuple[list[AtomicVerificationResult], list[str], tuple[str, ...], bool, ContextGroupAccounting | None]:
    """Validate one ClaimUnit deterministically, then invoke isolated atomic verifier."""
    failures: list[str] = []
    if not isinstance(claim, ClaimUnit):
        return [], ["invalid_claim_unit"], (), False, None
    if not _nonempty_str(claim.claim_id):
        return [], ["invalid_claim_id"], (), False, None
    if not _nonempty_str(claim.claim_text) or _UNSAFE_SYNTAX_RE.search(claim.claim_text):
        return [], [f"{claim.claim_id}:unsafe_or_empty_claim_text"], (), False, None
    if type(claim.claim_type) is not str or claim.claim_type not in allowed_claim_types:
        return [], [f"{claim.claim_id}:invalid_claim_type"], (), False, None
    if not _nonempty_str(claim.publisher_attribution):
        return [], [f"{claim.claim_id}:missing_publisher_attribution"], (), False, None
    if type(claim.cross_article_relation) is not bool:
        return [], [f"{claim.claim_id}:invalid_cross_article_flag"], (), False, None
    if type(claim.target_article_ids) is not tuple or any(
        not _nonempty_str(aid) for aid in claim.target_article_ids
    ):
        return [], [f"{claim.claim_id}:invalid_target_article_ids"], (), False, None
    if type(claim.caveat_block_ids) is not tuple or any(
        not _nonempty_str(bid) for bid in claim.caveat_block_ids
    ):
        return [], [f"{claim.claim_id}:invalid_caveat_block_ids"], (), False, None
    if type(claim.citations) is not tuple or not claim.citations:
        return [], [f"{claim.claim_id}:missing_citations"], (), False, None

    cited_unit_keys: list[tuple[str, str]] = []
    cited_blocks: list[SourceBlock] = []
    cited_block_ids_seen: set[tuple[str, str, str]] = set()
    cited_span_texts: list[str] = []
    cited_passage_texts: list[str] = []
    evidence_refs: list[str] = []
    cited_publishers: set[str] = set()

    for ref in claim.citations:
        if not isinstance(ref, CitationRef):
            failures.append(f"{claim.claim_id}:invalid_citation_ref")
            continue
        if not _nonempty_str(ref.article_id) or not _nonempty_str(ref.version_id) or not _nonempty_str(ref.passage_id):
            failures.append(f"{claim.claim_id}:invalid_citation_identity")
            continue
        key = (ref.article_id, ref.version_id)
        unit = unit_map.get(key)
        if unit is None:
            failures.append(f"{claim.claim_id}:foreign_article_or_version")
            continue
        passage = next((p for p in unit.passages if p.passage_id == ref.passage_id), None)
        if passage is None:
            failures.append(f"{claim.claim_id}:nonexistent_passage")
            continue
        if (
            type(ref.start) is not int
            or type(ref.end) is not int
            or type(ref.quoted_span) is not str
            or ref.start < 0
            or ref.end <= ref.start
            or ref.end > len(passage.text)
            or passage.text[ref.start:ref.end] != ref.quoted_span
        ):
            failures.append(f"{claim.claim_id}:inexact_evidence_span")
            continue
        if key not in cited_unit_keys:
            cited_unit_keys.append(key)
        cited_publishers.add(unit.publication.publisher)
        cited_span_texts.append(ref.quoted_span)
        cited_passage_texts.append(passage.text)
        evidence_refs.append(f"{ref.article_id}@{ref.version_id}:{ref.passage_id}[{ref.start}:{ref.end}]")

        block = next((b for b in unit.blocks if b.block_id == passage.block_id), None)
        if block is not None and (ref.article_id, ref.version_id, block.block_id) not in cited_block_ids_seen:
            cited_block_ids_seen.add((ref.article_id, ref.version_id, block.block_id))
            cited_blocks.append(block)

    if failures:
        return [], failures, (), False, None

    # Cross-article relationships must compare against >=2 distinct article_ids.
    if claim.cross_article_relation:
        cited_art_ids = {k[0] for k in cited_unit_keys}
        if len(cited_art_ids) < 2:
            return [], [f"{claim.claim_id}:cross_article_single_support_set"], (), False, None
        if claim.target_article_ids:
            target_set = set(claim.target_article_ids)
            if len(target_set) < 2 or not target_set <= cited_art_ids:
                return [], [f"{claim.claim_id}:cross_article_missing_target_support"], (), False, None

    # Deterministic publisher attribution & numeric/unit check for factual claims.
    if claim.claim_type == "fact":
        if claim.publisher_attribution not in cited_publishers:
            return [], [f"{claim.claim_id}:publisher_attribution_conflict"], (), False, None
        claim_nums = _extract_numeric_tokens(claim.claim_text)
        if claim_nums:
            span_nums = _extract_numeric_tokens(" ".join(cited_span_texts))
            if not claim_nums <= span_nums:
                return [], [f"{claim.claim_id}:numeric_or_unit_mismatch"], (), False, None

    # Assemble adjacent qualifications and whole-article caveat inventory
    # namespaced by (article_id, version_id, block_id) across cited units.
    adjacent_quals: list[tuple[str, SourceBlock]] = []
    whole_caveats: list[tuple[str, SourceBlock]] = []
    caveat_block_id_set: set[str] = set()

    for key in cited_unit_keys:
        unit = unit_map[key]
        for block in unit.blocks:
            is_caveat = block.kind == "qualification" or any(
                r.relation == "qualifies" for r in block.relations
            )
            if is_caveat:
                scoped_id = f"{key[0]}@{key[1]}:{block.block_id}"
                whole_caveats.append((scoped_id, block))
                caveat_block_id_set.add(block.block_id)
                caveat_block_id_set.add(scoped_id)
                if any(
                    r.relation == "qualifies"
                    and (key[0], key[1], r.target_block_id) in cited_block_ids_seen
                    for r in block.relations
                ):
                    adjacent_quals.append((scoped_id, block))

    if any(bid not in caveat_block_id_set for bid in claim.caveat_block_ids):
        return [], [f"{claim.claim_id}:nonexistent_caveat_block_id"], (), False, None

    required_caveat_ids = tuple(dict.fromkeys(scoped_id for scoped_id, _ in whole_caveats))
    groups, group_err = _partition_caveat_groups(
        claim.claim_text, cited_blocks, whole_caveats, max_context_tokens
    )
    if groups is None:
        acct = ContextGroupAccounting(
            claim_id=claim.claim_id,
            group_ids=(),
            verified_group_ids=(),
            required_caveat_block_ids=required_caveat_ids,
            covered_caveat_block_ids=(),
            all_groups_verified=False,
            all_caveats_covered=False,
            aggregate_resolved=False,
        )
        return [], [f"{claim.claim_id}:{group_err}"], (), bool(whole_caveats), acct

    group_ids = tuple(f"group-{idx + 1:04d}" for idx in range(len(groups)))
    if max_verification_groups is not None:
        if type(max_verification_groups) is not int or max_verification_groups < 1:
            return [], [f"{claim.claim_id}:invalid_group_budget"], (), bool(whole_caveats), None
        if len(groups) > max_verification_groups:
            acct = ContextGroupAccounting(
                claim_id=claim.claim_id,
                group_ids=group_ids,
                verified_group_ids=(),
                required_caveat_block_ids=required_caveat_ids,
                covered_caveat_block_ids=(),
                all_groups_verified=False,
                all_caveats_covered=False,
                aggregate_resolved=False,
            )
            return [], [f"{claim.claim_id}:missing_caveat_groups"], (), bool(whole_caveats), acct

    attributions = tuple(
        (key[0], unit_map[key].publication.publisher) for key in cited_unit_keys
    )
    group_verdicts: list[AtomicVerificationResult] = []
    verified_group_ids: list[str] = []
    covered_caveat_ids: list[str] = []

    for idx, grp_entries in enumerate(groups):
        gid = group_ids[idx]
        grp_scoped_ids = {scoped_id for scoped_id, _ in grp_entries}
        grp_caveat_blocks = tuple(blk for _, blk in grp_entries)
        grp_adj = tuple(blk for scoped_id, blk in adjacent_quals if scoped_id in grp_scoped_ids)
        context = AtomicVerificationContext(
            claim=claim,
            cited_blocks=tuple(cited_blocks),
            adjacent_qualification_blocks=grp_adj,
            whole_article_caveat_blocks=grp_caveat_blocks,
            publisher_attributions=attributions,
            draft_omitted=True,
            group_id=gid,
            total_groups=len(groups),
        )
        try:
            result = claim_verifier(context)
        except Exception:
            failures.append(f"{claim.claim_id}:atomic_verifier_failed")
            continue

        if (
            not isinstance(result, AtomicVerificationResult)
            or type(result.claim_id) is not str
            or result.claim_id != claim.claim_id
            or type(result.verdict) is not str
            or result.verdict not in SUPPORT_VERDICTS
            or type(result.exact_evidence_spans) is not tuple
            or any(type(s) is not str or not s.strip() for s in result.exact_evidence_spans)
            or type(result.missing_assumptions) is not tuple
            or any(type(s) is not str or not s.strip() for s in result.missing_assumptions)
            or type(result.lost_qualifications) is not tuple
            or any(type(s) is not str or not s.strip() for s in result.lost_qualifications)
            or type(result.attribution_conflict) is not bool
            or type(result.numeric_unit_mismatch) is not bool
            or type(result.reason) is not str
        ):
            failures.append(f"{claim.claim_id}:invalid_atomic_verifier_result")
            continue

        group_verdicts.append(result)
        verified_group_ids.append(gid)
        for scoped_id, _ in grp_entries:
            if scoped_id not in covered_caveat_ids:
                covered_caveat_ids.append(scoped_id)

        if any(
            not any(span in passage_text for passage_text in cited_passage_texts)
            for span in result.exact_evidence_spans
        ):
            failures.append(f"{claim.claim_id}:invented_verifier_evidence_span")
            continue

        if result.attribution_conflict:
            failures.append(f"{claim.claim_id}:publisher_attribution_conflict")
        if result.numeric_unit_mismatch:
            failures.append(f"{claim.claim_id}:numeric_or_unit_mismatch")
        if result.lost_qualifications:
            failures.append(f"{claim.claim_id}:lost_qualifications")
        if result.missing_assumptions:
            failures.append(f"{claim.claim_id}:unstated_assumptions")
        if result.verdict != "supported":
            failures.append(f"{claim.claim_id}:verdict_{result.verdict}")
        elif not result.exact_evidence_spans:
            failures.append(f"{claim.claim_id}:missing_verifier_evidence_spans")

    all_groups_ok = tuple(verified_group_ids) == group_ids
    all_caveats_ok = set(required_caveat_ids) <= set(covered_caveat_ids)
    aggregate_ok = all_groups_ok and all_caveats_ok and not failures
    if not all_caveats_ok:
        failures.append(f"{claim.claim_id}:missing_caveat_groups")
    elif not all_groups_ok or (len(groups) > 1 and not aggregate_ok):
        failures.append(f"{claim.claim_id}:unresolved_aggregate_support")

    accounting = ContextGroupAccounting(
        claim_id=claim.claim_id,
        group_ids=group_ids,
        verified_group_ids=tuple(verified_group_ids),
        required_caveat_block_ids=required_caveat_ids,
        covered_caveat_block_ids=tuple(covered_caveat_ids),
        all_groups_verified=all_groups_ok,
        all_caveats_covered=all_caveats_ok,
        aggregate_resolved=aggregate_ok,
    )
    return group_verdicts, failures, tuple(evidence_refs), bool(whole_caveats), accounting


def validate_grounded_claims(
    units: tuple[SourceUnit, ...] | list[SourceUnit],
    claims: tuple[ClaimUnit, ...] | list[ClaimUnit],
    output_sentences: tuple[str, ...] | list[str],
    claim_verifier: ClaimVerifier,
    *,
    interpretation_claims: tuple[ClaimUnit, ...] = (),
    uncertainty_claims: tuple[ClaimUnit, ...] = (),
    max_context_tokens: int | None = None,
    max_verification_groups: int | None = None,
) -> ValidatedSupportMap:
    """Validate structured claims, output sentence coverage, and AnswerExplanation."""
    if not isinstance(units, (tuple, list)) or not units:
        return _withheld_map((), (), (), ["missing_saved_source_units"])
    if not isinstance(claims, (tuple, list)) or not claims:
        return _withheld_map((), (), (), ["missing_claim_units"])
    if not isinstance(output_sentences, (tuple, list)) or not output_sentences:
        return _withheld_map((), (), (), ["missing_output_sentences"])
    if not callable(claim_verifier):
        return _withheld_map((), (), (), ["missing_claim_verifier"])
    if type(interpretation_claims) is not tuple or type(uncertainty_claims) is not tuple:
        return _withheld_map((), (), (), ["invalid_explanation_claims_container"])

    unit_map: dict[tuple[str, str], SourceUnit] = {}
    for unit in units:
        if not isinstance(unit, SourceUnit):
            return _withheld_map((), (), (), ["invalid_source_unit"])
        try:
            validated = validate_source_unit(unit)
        except ValueError:
            return _withheld_map((), (), (), ["invalid_source_unit"])
        key = (validated.article_id, validated.version_id)
        if key in unit_map:
            return _withheld_map((), (), (), ["duplicate_source_unit_version"])
        unit_map[key] = validated

    bound_versions = tuple(sorted(unit_map.keys()))

    # Validate output sentences and safe syntax.
    clean_sentences: list[str] = []
    for sentence in output_sentences:
        if not _nonempty_str(sentence) or _UNSAFE_SYNTAX_RE.search(sentence):
            return _withheld_map(bound_versions, (), (), ["unsafe_or_empty_output_sentence"])
        clean_sentences.append(sentence.strip())

    # Validate unique claim IDs across primary, interpretation, and uncertainty claims.
    all_claims_tuple = tuple(claims)
    seen_claim_ids: set[str] = set()
    for group in (all_claims_tuple, interpretation_claims, uncertainty_claims):
        for c in group:
            if not isinstance(c, ClaimUnit) or not _nonempty_str(c.claim_id):
                return _withheld_map(bound_versions, (), (), ["invalid_claim_unit"])
            if c.claim_id in seen_claim_ids:
                return _withheld_map(bound_versions, (), (), ["duplicate_claim_id"])
            seen_claim_ids.add(c.claim_id)

    # Enumerate every output sentence so uncited claims cannot escape the support map.
    mapped_claim_texts = {
        c.claim_text.strip()
        for c in all_claims_tuple
        if _nonempty_str(c.claim_text)
    }
    uncited_sentences = [s for s in clean_sentences if s not in mapped_claim_texts]
    if uncited_sentences:
        return _withheld_map(bound_versions, all_claims_tuple, (), ["uncited_output_sentence"])

    verdicts: list[AtomicVerificationResult] = []
    all_failures: list[str] = []
    all_evidence_refs: list[str] = []
    all_group_accounting: list[ContextGroupAccounting] = []
    any_caveats_present = False

    for claim in all_claims_tuple:
        v_list, errs, refs, has_caveats, acct = _validate_single_claim_and_verify(
            claim,
            unit_map,
            claim_verifier,
            max_context_tokens=max_context_tokens,
            max_verification_groups=max_verification_groups,
        )
        verdicts.extend(v_list)
        all_failures.extend(errs)
        all_evidence_refs.extend(refs)
        if acct is not None:
            all_group_accounting.append(acct)
        if has_caveats:
            any_caveats_present = True

    interp_texts: list[str] = []
    for iclaim in interpretation_claims:
        v_list, errs, refs, has_caveats, acct = _validate_single_claim_and_verify(
            iclaim,
            unit_map,
            claim_verifier,
            allowed_claim_types=frozenset({"interpretation", "hypothetical"}),
            max_context_tokens=max_context_tokens,
            max_verification_groups=max_verification_groups,
        )
        verdicts.extend(v_list)
        all_failures.extend(errs)
        all_evidence_refs.extend(refs)
        if acct is not None:
            all_group_accounting.append(acct)
        if not errs:
            interp_texts.append(iclaim.claim_text.strip())
        if has_caveats:
            any_caveats_present = True

    uncert_texts: list[str] = []
    for uclaim in uncertainty_claims:
        v_list, errs, refs, has_caveats, acct = _validate_single_claim_and_verify(
            uclaim,
            unit_map,
            claim_verifier,
            max_context_tokens=max_context_tokens,
            max_verification_groups=max_verification_groups,
        )
        verdicts.extend(v_list)
        all_failures.extend(errs)
        all_evidence_refs.extend(refs)
        if acct is not None:
            all_group_accounting.append(acct)
        if not errs:
            uncert_texts.append(uclaim.claim_text.strip())
        if has_caveats:
            any_caveats_present = True

    accounting_tuple = tuple(all_group_accounting)
    if all_failures:
        return _withheld_map(
            bound_versions,
            all_claims_tuple,
            tuple(verdicts),
            all_failures,
            group_accounting=accounting_tuple,
        )

    # Build AnswerExplanation per Design C06 step 6.
    interpretation_text = (
        "; ".join(interp_texts) if interp_texts else NO_ADDITIONAL_INTERPRETATION
    )
    if uncert_texts:
        uncertainty_text = "; ".join(uncert_texts)
    elif any_caveats_present:
        # Cannot claim "No specific uncertainty identified" when caveats exist without disclosure.
        return _withheld_map(
            bound_versions,
            all_claims_tuple,
            tuple(verdicts),
            ["undisclosed_caveat_uncertainty"],
            group_accounting=accounting_tuple,
        )
    else:
        uncertainty_text = NO_SPECIFIC_UNCERTAINTY

    explanation = AnswerExplanation(
        evidence_support=tuple(dict.fromkeys(all_evidence_refs)),
        interpretation=interpretation_text,
        uncertainty=uncertainty_text,
        derived_from_thought_summary=False,
    )
    core = {
        "schema_version": SUPPORT_SCHEMA_VERSION,
        "valid": True,
        "withheld": False,
        "bound_unit_versions": [list(pair) for pair in bound_versions],
        "claims": [asdict(c) for c in all_claims_tuple],
        "verdicts": [asdict(v) for v in verdicts],
        "group_accounting": [asdict(g) for g in accounting_tuple],
        "explanation": asdict(explanation),
    }
    return ValidatedSupportMap(
        schema_version=SUPPORT_SCHEMA_VERSION,
        valid=True,
        withheld=False,
        bound_unit_versions=bound_versions,
        claims=all_claims_tuple,
        verdicts=tuple(verdicts),
        explanation=explanation,
        failure_reasons=(),
        support_map_digest=_canonical_digest(core),
        group_accounting=accounting_tuple,
    )


def evaluate_t57_cases(
    evaluation_id: str,
    cases: tuple[T57Case, ...] | list[T57Case],
    claim_verifier: ClaimVerifier,
    *,
    is_human_frozen_gold: bool = False,
) -> T57EvaluationReceipt:
    """Evaluate all controlled T57 positive/negative support cases."""
    if not _nonempty_str(evaluation_id):
        raise ValueError("missing or invalid evaluation_id")
    if type(is_human_frozen_gold) is not bool:
        raise ValueError("invalid is_human_frozen_gold flag")
    if not isinstance(cases, (tuple, list)) or not cases:
        raise ValueError("T57 evaluation requires non-empty cases")
    if not callable(claim_verifier):
        raise ValueError("missing claim_verifier")

    seen_ids: set[str] = set()
    seen_categories: set[str] = set()
    outcomes: list[T57CaseOutcome] = []
    false_accepts = 0
    false_rejections = 0
    abstentions = 0
    verdict_mismatches = 0
    matched_count = 0

    for case in cases:
        if not isinstance(case, T57Case):
            raise ValueError("invalid T57Case")
        if not _nonempty_str(case.case_id) or case.case_id in seen_ids:
            raise ValueError("missing or duplicate T57 case_id")
        seen_ids.add(case.case_id)
        if type(case.category) is not str or case.category not in T57_CATEGORIES:
            raise ValueError(f"invalid T57 category: {case.category!r}")
        if type(case.expected_valid) is not bool:
            raise ValueError("invalid expected_valid flag")
        if type(case.expected_verdict) is not str or case.expected_verdict not in SUPPORT_VERDICTS:
            raise ValueError("invalid expected_verdict")
        if case.expected_valid and case.expected_verdict != "supported":
            raise ValueError("contradictory T57Case: expected_valid=True requires expected_verdict='supported'")
        if not case.expected_valid and case.expected_verdict == "supported":
            raise ValueError("contradictory T57Case: expected_valid=False cannot expect 'supported'")
        seen_categories.add(case.category)

        support_map = validate_grounded_claims(
            case.units,
            case.claims,
            case.output_sentences,
            claim_verifier,
            interpretation_claims=case.interpretation_claims,
            uncertainty_claims=case.uncertainty_claims,
        )
        actual_valid = support_map.valid
        has_deterministic_contradiction = any(
            reason.endswith(_CONTRADICTION_FAILURE_SUFFIXES)
            for reason in support_map.failure_reasons
        )
        if actual_valid:
            actual_verdict = "supported"
        elif any(v.verdict == "contradicted" for v in support_map.verdicts) or has_deterministic_contradiction:
            actual_verdict = "contradicted"
        else:
            actual_verdict = "insufficient"

        matched = (actual_valid == case.expected_valid) and (actual_verdict == case.expected_verdict)
        if matched:
            matched_count += 1
            disp = "true_accept" if case.expected_valid else "true_reject"
        elif not case.expected_valid and actual_valid:
            false_accepts += 1
            disp = "false_accept"
        elif case.expected_valid and actual_verdict == "insufficient":
            abstentions += 1
            disp = "abstention"
        elif case.expected_valid:
            false_rejections += 1
            disp = "false_reject"
        else:
            verdict_mismatches += 1
            disp = "verdict_mismatch"

        outcomes.append(
            T57CaseOutcome(
                case_id=case.case_id,
                category=case.category,
                expected_valid=case.expected_valid,
                actual_valid=actual_valid,
                expected_verdict=case.expected_verdict,
                actual_verdict=actual_verdict,
                matched=matched,
                disposition_kind=disp,
            )
        )

    all_categories = T57_CATEGORIES <= seen_categories
    all_matched = matched_count == len(cases)
    blocking: list[str] = []
    if not all_categories:
        blocking.append("missing_required_t57_categories")
    if not all_matched:
        blocking.append("t57_controlled_case_mismatch")
    if not is_human_frozen_gold:
        blocking.append("synthetic_fixture_t57_cannot_certify_adoption")

    adoption_eligible = all_categories and all_matched and is_human_frozen_gold
    core = {
        "schema_version": SUPPORT_SCHEMA_VERSION,
        "evaluation_id": evaluation_id.strip(),
        "is_human_frozen_gold": is_human_frozen_gold,
        "total_cases": len(cases),
        "matched_cases": matched_count,
        "false_accepts": false_accepts,
        "false_rejections": false_rejections,
        "abstentions": abstentions,
        "verdict_mismatches": verdict_mismatches,
        "all_required_categories_covered": all_categories,
        "all_cases_matched": all_matched,
        "adoption_eligible": adoption_eligible,
        "outcomes": [asdict(o) for o in outcomes],
        "blocking_reasons": blocking,
    }
    return T57EvaluationReceipt(
        schema_version=SUPPORT_SCHEMA_VERSION,
        evaluation_id=evaluation_id.strip(),
        is_human_frozen_gold=is_human_frozen_gold,
        total_cases=len(cases),
        matched_cases=matched_count,
        false_accepts=false_accepts,
        false_rejections=false_rejections,
        abstentions=abstentions,
        all_required_categories_covered=all_categories,
        all_cases_matched=all_matched,
        adoption_eligible=adoption_eligible,
        outcomes=tuple(outcomes),
        blocking_reasons=tuple(blocking),
        receipt_digest=_canonical_digest(core),
        verdict_mismatches=verdict_mismatches,
    )
