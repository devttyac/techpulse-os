"""TP14 80/40 frozen-gold pilot evaluator and F03/F04 adoption gate.

Evaluates the exact Requirements Contract T53 (80 articles: 64 qualifying
[8 per domain] + 16 rejection controls) and T54 (40 event/history comparisons:
four independently <=10% error categories) targets under an exact validated
F03 LocalCandidateBinding and F04 local-stage timing/resource measurements.

Owner may tighten thresholds, never weaken Contract targets. A missing/failed
pilot, invalid F03 license/pin/runtime/resources, or synthetic-only fixture
run (is_human_frozen_gold=False) blocks production adoption fail-closed.
"""

from dataclasses import asdict, dataclass
import hashlib
import json
import math

from src.curation.candidate import LocalCandidateBinding, validate_candidate_binding
from src.curation.domains import domain_ids


PILOT_SCHEMA_VERSION = 1

# Fixed Contract T53 composition and targets (never weakened).
T53_REQUIRED_QUALIFYING = 64
T53_QUALIFYING_PER_DOMAIN = 8
T53_REQUIRED_REJECTIONS = 16
T53_REQUIRED_TOTAL = 80
T53_MIN_ASSIGNED_ACCURACY = 0.90
T53_MIN_SELECTED_USEFULNESS = 0.90
T53_MAX_ERRONEOUS_EXCLUSION_RATE = 0.20

# Fixed Contract T54 composition and independent category denominators.
T54_REQUIRED_COMPARISONS = 40
T54_REQUIRED_ORDINARY_REPEATS = 10
T54_REQUIRED_SUPERFICIAL_REPEATS = 10
T54_DENOM_MISSED_REPEATS = 20
T54_DENOM_INCORRECT_MERGES = 10
T54_DENOM_FALSE_UPDATES = 30
T54_DENOM_MISSED_UPDATES = 10
T54_MAX_CATEGORY_ERROR_RATE = 0.10

_VALID_DOMAINS = frozenset(domain_ids())
_ARTICLE_DISPOSITIONS = frozenset({
    "selected",
    "cap_limited_nonselection",
    "legitimate_missing_history_uncertainty",
    "abstained",
    "rejected",
    "pre_admission_loss",
    "assessment_error",
})
_T54_GOLD_CATEGORIES = frozenset({
    "ordinary_repeat",
    "superficial_repeat",
    "distinct_event",
    "genuine_update",
})
_T54_PREDICTED_DECISIONS = frozenset({
    "new",
    "repeated",
    "meaningful_update",
    "uncertain",
    "deferred",
})


@dataclass(frozen=True)
class PilotThresholds:
    min_assigned_accuracy: float = T53_MIN_ASSIGNED_ACCURACY
    min_selected_usefulness: float = T53_MIN_SELECTED_USEFULNESS
    max_erroneous_exclusion_rate: float = T53_MAX_ERRONEOUS_EXCLUSION_RATE
    max_t54_error_rate: float = T54_MAX_CATEGORY_ERROR_RATE


@dataclass(frozen=True)
class MetricRatio:
    numerator: int
    denominator: int
    rate: float
    threshold: float
    passed: bool
    detail: str


@dataclass(frozen=True)
class DomainMetricBreakdown:
    domain_id: str
    qualifying_total: int
    assigned_total: int
    assigned_correct: int
    abstained_count: int
    wrong_assignment_count: int


@dataclass(frozen=True)
class PilotArticleCase:
    case_id: str
    is_qualifying: bool
    gold_primary_domain: str | None
    acceptable_primary_domains: tuple[str, ...]
    predicted_primary_domain: str | None
    selected: bool
    predicted_useful: bool
    disposition: str


@dataclass(frozen=True)
class PilotComparisonCase:
    case_id: str
    gold_category: str
    predicted_decision: str


@dataclass(frozen=True)
class PilotResourceMeasurement:
    measured_host_profile: str
    total_elapsed_seconds: float
    peak_ram_mb: int
    cpu_threads_used: int
    total_paid_usd: int = 0


@dataclass(frozen=True)
class PilotEvaluationReceipt:
    schema_version: int
    pilot_id: str
    is_human_frozen_gold: bool
    candidate_binding_digest: str
    candidate_model_id: str
    candidate_pinned_revision: str
    candidate_license_spdx: str
    resource_measurement: PilotResourceMeasurement
    resources_within_envelope: bool
    t53_assigned_accuracy: MetricRatio
    t53_selected_usefulness: MetricRatio
    t53_erroneous_exclusions: MetricRatio
    t53_qualifying_pre_admission_losses: int
    t53_per_domain: tuple[DomainMetricBreakdown, ...]
    t53_disposition_counts: tuple[tuple[str, int], ...]
    t54_missed_repeats: MetricRatio
    t54_incorrect_merges: MetricRatio
    t54_false_updates: MetricRatio
    t54_missed_updates: MetricRatio
    t53_passed: bool
    t54_passed: bool
    all_metrics_passed: bool
    adoption_eligible: bool
    blocking_reasons: tuple[str, ...]
    receipt_digest: str


def _canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _valid_float(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def validate_pilot_thresholds(thresholds: PilotThresholds) -> PilotThresholds:
    """Owner may select stricter limits, never weaker than Contract targets."""
    if not isinstance(thresholds, PilotThresholds):
        raise ValueError("invalid PilotThresholds")
    for name in (
        "min_assigned_accuracy",
        "min_selected_usefulness",
        "max_erroneous_exclusion_rate",
        "max_t54_error_rate",
    ):
        val = getattr(thresholds, name)
        if not _valid_float(val) or not (0.0 <= float(val) <= 1.0):
            raise ValueError(f"invalid pilot threshold: {name}")
    if thresholds.min_assigned_accuracy < T53_MIN_ASSIGNED_ACCURACY:
        raise ValueError("cannot weaken T53 min_assigned_accuracy below 0.90")
    if thresholds.min_selected_usefulness < T53_MIN_SELECTED_USEFULNESS:
        raise ValueError("cannot weaken T53 min_selected_usefulness below 0.90")
    if thresholds.max_erroneous_exclusion_rate > T53_MAX_ERRONEOUS_EXCLUSION_RATE:
        raise ValueError("cannot weaken T53 max_erroneous_exclusion_rate above 0.20")
    if thresholds.max_t54_error_rate > T54_MAX_CATEGORY_ERROR_RATE:
        raise ValueError("cannot weaken T54 max_t54_error_rate above 0.10")
    return thresholds


def validate_resource_measurement(
    measurement: PilotResourceMeasurement,
    candidate: LocalCandidateBinding,
    total_units: int,
) -> tuple[bool, tuple[str, ...]]:
    validated_candidate = validate_candidate_binding(candidate)
    if type(total_units) is not int or total_units <= 0:
        raise ValueError("total_units must be a positive integer")
    if not isinstance(measurement, PilotResourceMeasurement):
        raise ValueError("missing F04 PilotResourceMeasurement")
    if type(measurement.measured_host_profile) is not str or not measurement.measured_host_profile.strip():
        raise ValueError("missing measured_host_profile")
    if not _valid_float(measurement.total_elapsed_seconds) or measurement.total_elapsed_seconds <= 0:
        raise ValueError("invalid total_elapsed_seconds")
    if type(measurement.peak_ram_mb) is not int or measurement.peak_ram_mb <= 0:
        raise ValueError("invalid peak_ram_mb")
    if type(measurement.cpu_threads_used) is not int or measurement.cpu_threads_used <= 0:
        raise ValueError("invalid cpu_threads_used")
    if type(measurement.total_paid_usd) is not int or measurement.total_paid_usd < 0:
        raise ValueError("invalid total_paid_usd")

    reasons: list[str] = []
    if measurement.total_paid_usd != 0:
        reasons.append("non_zero_paid_curation_cost")
    if measurement.peak_ram_mb > validated_candidate.resources.max_ram_mb:
        reasons.append("peak_ram_exceeds_candidate_envelope")
    if measurement.cpu_threads_used > validated_candidate.resources.max_cpu_threads:
        reasons.append("cpu_threads_exceed_candidate_envelope")
    avg_seconds = measurement.total_elapsed_seconds / total_units
    if avg_seconds > validated_candidate.resources.max_seconds_per_unit:
        reasons.append("per_unit_elapsed_exceeds_candidate_envelope")
    return (len(reasons) == 0), tuple(reasons)


def evaluate_pilot_80_40(
    pilot_id: str,
    candidate: LocalCandidateBinding,
    article_cases: tuple[PilotArticleCase, ...] | list[PilotArticleCase],
    comparison_cases: tuple[PilotComparisonCase, ...] | list[PilotComparisonCase],
    resource_measurement: PilotResourceMeasurement,
    *,
    is_human_frozen_gold: bool = False,
    thresholds: PilotThresholds | None = None,
) -> PilotEvaluationReceipt:
    """Evaluate T53 (80-article) and T54 (40-comparison) frozen-gold pilot."""
    if type(pilot_id) is not str or not pilot_id.strip():
        raise ValueError("missing or invalid pilot_id")
    if type(is_human_frozen_gold) is not bool:
        raise ValueError("invalid is_human_frozen_gold flag")

    validated_candidate = validate_candidate_binding(candidate)
    candidate_digest = validated_candidate.binding_digest()
    active_thresholds = validate_pilot_thresholds(
        PilotThresholds() if thresholds is None else thresholds
    )

    if not isinstance(article_cases, (tuple, list)):
        raise ValueError("article_cases must be a tuple or list")
    if not isinstance(comparison_cases, (tuple, list)):
        raise ValueError("comparison_cases must be a tuple or list")

    # Validate T53 composition: exactly 80 articles (64 qualifying = 8/domain + 16 rejection controls).
    if len(article_cases) != T53_REQUIRED_TOTAL:
        raise ValueError(f"T53 requires exactly {T53_REQUIRED_TOTAL} article cases")

    seen_article_ids: set[str] = set()
    qualifying_by_domain: dict[str, int] = {dom: 0 for dom in domain_ids()}
    rejection_controls = 0
    for case in article_cases:
        if not isinstance(case, PilotArticleCase):
            raise ValueError("invalid PilotArticleCase")
        if type(case.case_id) is not str or not case.case_id.strip() or case.case_id in seen_article_ids:
            raise ValueError("missing or duplicate T53 case_id")
        seen_article_ids.add(case.case_id)
        if type(case.is_qualifying) is not bool or type(case.selected) is not bool or type(case.predicted_useful) is not bool:
            raise ValueError("invalid boolean field in PilotArticleCase")
        if type(case.disposition) is not str or case.disposition not in _ARTICLE_DISPOSITIONS:
            raise ValueError("invalid disposition in PilotArticleCase")
        if case.predicted_primary_domain is not None and (
            type(case.predicted_primary_domain) is not str
            or case.predicted_primary_domain not in _VALID_DOMAINS
        ):
            raise ValueError("invalid predicted_primary_domain")
        if type(case.acceptable_primary_domains) is not tuple or any(
            type(dom) is not str or dom not in _VALID_DOMAINS
            for dom in case.acceptable_primary_domains
        ):
            raise ValueError("invalid acceptable_primary_domains")
        if case.is_qualifying:
            if type(case.gold_primary_domain) is not str or case.gold_primary_domain not in _VALID_DOMAINS:
                raise ValueError("qualifying case requires valid gold_primary_domain")
            if case.gold_primary_domain not in case.acceptable_primary_domains:
                raise ValueError("gold_primary_domain must appear in acceptable_primary_domains")
            qualifying_by_domain[case.gold_primary_domain] += 1
        else:
            if case.gold_primary_domain is not None:
                raise ValueError("rejection control must have gold_primary_domain=None")
            if case.acceptable_primary_domains:
                raise ValueError("rejection control must have empty acceptable_primary_domains")
            rejection_controls += 1

        # Cross-field consistency prevents gaming T53 with contradictory case states.
        if case.selected != (case.disposition == "selected"):
            raise ValueError("case.selected must match disposition == 'selected'")
        if case.selected and case.predicted_primary_domain is None:
            raise ValueError("selected case requires a predicted_primary_domain")
        if case.disposition == "cap_limited_nonselection" and case.predicted_primary_domain is None:
            raise ValueError("cap_limited_nonselection requires a predicted_primary_domain")
        if (
            case.disposition in ("abstained", "pre_admission_loss", "assessment_error")
            and case.predicted_primary_domain is not None
        ):
            raise ValueError(f"{case.disposition} case cannot carry a predicted_primary_domain")

    if sum(qualifying_by_domain.values()) != T53_REQUIRED_QUALIFYING or rejection_controls != T53_REQUIRED_REJECTIONS:
        raise ValueError("T53 requires 64 qualifying articles and 16 rejection controls")
    if any(count != T53_QUALIFYING_PER_DOMAIN for count in qualifying_by_domain.values()):
        raise ValueError("T53 requires exactly 8 qualifying articles per domain")

    # Validate T54 composition: exactly 40 comparisons (20 repeats, 10 distinct, 10 genuine updates).
    if len(comparison_cases) != T54_REQUIRED_COMPARISONS:
        raise ValueError(f"T54 requires exactly {T54_REQUIRED_COMPARISONS} comparison cases")

    seen_comp_ids: set[str] = set()
    ordinary_repeat_cases: list[PilotComparisonCase] = []
    superficial_repeat_cases: list[PilotComparisonCase] = []
    distinct_cases: list[PilotComparisonCase] = []
    update_cases: list[PilotComparisonCase] = []
    for comp in comparison_cases:
        if not isinstance(comp, PilotComparisonCase):
            raise ValueError("invalid PilotComparisonCase")
        if type(comp.case_id) is not str or not comp.case_id.strip() or comp.case_id in seen_comp_ids:
            raise ValueError("missing or duplicate T54 case_id")
        seen_comp_ids.add(comp.case_id)
        if type(comp.gold_category) is not str or comp.gold_category not in _T54_GOLD_CATEGORIES:
            raise ValueError("invalid T54 gold_category")
        if type(comp.predicted_decision) is not str or comp.predicted_decision not in _T54_PREDICTED_DECISIONS:
            raise ValueError("invalid T54 predicted_decision")
        if comp.gold_category == "ordinary_repeat":
            ordinary_repeat_cases.append(comp)
        elif comp.gold_category == "superficial_repeat":
            superficial_repeat_cases.append(comp)
        elif comp.gold_category == "distinct_event":
            distinct_cases.append(comp)
        else:
            update_cases.append(comp)

    if (
        len(ordinary_repeat_cases) != T54_REQUIRED_ORDINARY_REPEATS
        or len(superficial_repeat_cases) != T54_REQUIRED_SUPERFICIAL_REPEATS
        or len(distinct_cases) != T54_DENOM_INCORRECT_MERGES
        or len(update_cases) != T54_DENOM_MISSED_UPDATES
    ):
        raise ValueError(
            "T54 requires 10 ordinary_repeat, 10 superficial_repeat, 10 distinct_event, and 10 genuine_update cases"
        )
    repeat_cases = ordinary_repeat_cases + superficial_repeat_cases

    resources_ok, resource_reasons = validate_resource_measurement(
        resource_measurement,
        validated_candidate,
        T53_REQUIRED_TOTAL + T54_REQUIRED_COMPARISONS,
    )

    # Compute T53 metrics with exact fixed denominators and separate dispositions.
    assigned_total = 0
    assigned_correct = 0
    selected_total = 0
    selected_useful = 0
    erroneous_exclusions = 0
    qualifying_pre_admission_losses = 0
    wrong_assignments = 0

    disposition_counts: dict[str, int] = {disp: 0 for disp in sorted(_ARTICLE_DISPOSITIONS)}
    per_domain_assigned: dict[str, int] = {dom: 0 for dom in domain_ids()}
    per_domain_correct: dict[str, int] = {dom: 0 for dom in domain_ids()}
    per_domain_abstained: dict[str, int] = {dom: 0 for dom in domain_ids()}
    per_domain_wrong: dict[str, int] = {dom: 0 for dom in domain_ids()}

    for case in article_cases:
        disposition_counts[case.disposition] += 1

        if case.predicted_primary_domain is not None:
            assigned_total += 1
            is_correct = (
                case.is_qualifying
                and case.predicted_primary_domain in case.acceptable_primary_domains
            )
            if is_correct:
                assigned_correct += 1
            else:
                wrong_assignments += 1
            if case.is_qualifying and case.gold_primary_domain is not None:
                per_domain_assigned[case.gold_primary_domain] += 1
                if is_correct:
                    per_domain_correct[case.gold_primary_domain] += 1
                else:
                    per_domain_wrong[case.gold_primary_domain] += 1
        elif case.is_qualifying and case.gold_primary_domain is not None and case.disposition == "abstained":
            per_domain_abstained[case.gold_primary_domain] += 1

        if case.selected:
            selected_total += 1
            if case.is_qualifying and case.predicted_useful:
                selected_useful += 1

        # Erroneous semantic assessment exclusions of fixed 64 qualifying articles:
        # cap_limited_nonselection, legitimate_missing_history_uncertainty, and
        # pre_admission_loss stay separate (Design T53 / 002.14 / Plan TP14).
        if case.is_qualifying and case.disposition in (
            "abstained",
            "rejected",
            "assessment_error",
        ):
            erroneous_exclusions += 1
        elif case.is_qualifying and case.disposition == "pre_admission_loss":
            qualifying_pre_admission_losses += 1

    disposition_counts["wrong_assignment"] = wrong_assignments

    assigned_rate = (assigned_correct / assigned_total) if assigned_total > 0 else 0.0
    t53_assigned = MetricRatio(
        numerator=assigned_correct,
        denominator=assigned_total,
        rate=round(assigned_rate, 6),
        threshold=active_thresholds.min_assigned_accuracy,
        passed=(assigned_total > 0 and assigned_rate >= active_thresholds.min_assigned_accuracy),
        detail="assigned primary labels matching acceptable labels (empty pass forbidden)",
    )

    usefulness_rate = (selected_useful / selected_total) if selected_total > 0 else 0.0
    t53_useful = MetricRatio(
        numerator=selected_useful,
        denominator=selected_total,
        rate=round(usefulness_rate, 6),
        threshold=active_thresholds.min_selected_usefulness,
        passed=(selected_total > 0 and usefulness_rate >= active_thresholds.min_selected_usefulness),
        detail="selected articles meeting usefulness criteria (empty pass forbidden)",
    )

    exclusion_rate = erroneous_exclusions / T53_REQUIRED_QUALIFYING
    t53_exclusions = MetricRatio(
        numerator=erroneous_exclusions,
        denominator=T53_REQUIRED_QUALIFYING,
        rate=round(exclusion_rate, 6),
        threshold=active_thresholds.max_erroneous_exclusion_rate,
        passed=(exclusion_rate <= active_thresholds.max_erroneous_exclusion_rate),
        detail="erroneous exclusions of fixed 64 qualifying articles",
    )

    per_domain_breakdown = tuple(
        DomainMetricBreakdown(
            domain_id=dom,
            qualifying_total=qualifying_by_domain[dom],
            assigned_total=per_domain_assigned[dom],
            assigned_correct=per_domain_correct[dom],
            abstained_count=per_domain_abstained[dom],
            wrong_assignment_count=per_domain_wrong[dom],
        )
        for dom in domain_ids()
    )

    # Compute T54 four independent error categories (no cross-category compensation).
    missed_repeats = sum(1 for c in repeat_cases if c.predicted_decision != "repeated")
    incorrect_merges = sum(
        1 for c in distinct_cases if c.predicted_decision in ("repeated", "meaningful_update")
    )
    non_update_cases = repeat_cases + distinct_cases  # exact fixed denominator = 30
    false_updates = sum(1 for c in non_update_cases if c.predicted_decision == "meaningful_update")
    missed_updates = sum(1 for c in update_cases if c.predicted_decision != "meaningful_update")

    def _err_ratio(num: int, denom: int, detail: str) -> MetricRatio:
        rate = num / denom
        return MetricRatio(
            numerator=num,
            denominator=denom,
            rate=round(rate, 6),
            threshold=active_thresholds.max_t54_error_rate,
            passed=(rate <= active_thresholds.max_t54_error_rate),
            detail=detail,
        )

    t54_missed_repeats = _err_ratio(
        missed_repeats, T54_DENOM_MISSED_REPEATS, "missed ordinary+superficial repeats (denom 20)"
    )
    t54_incorrect_merges = _err_ratio(
        incorrect_merges, T54_DENOM_INCORRECT_MERGES, "distinct events incorrectly merged (denom 10)"
    )
    t54_false_updates = _err_ratio(
        false_updates, T54_DENOM_FALSE_UPDATES, "non-update cases labeled meaningful_update (denom 30)"
    )
    t54_missed_updates = _err_ratio(
        missed_updates, T54_DENOM_MISSED_UPDATES, "genuine updates missed (denom 10)"
    )

    t53_passed = t53_assigned.passed and t53_useful.passed and t53_exclusions.passed
    t54_passed = (
        t54_missed_repeats.passed
        and t54_incorrect_merges.passed
        and t54_false_updates.passed
        and t54_missed_updates.passed
    )
    all_metrics_passed = t53_passed and t54_passed

    blocking: list[str] = list(resource_reasons)
    if not t53_assigned.passed:
        blocking.append("t53_assigned_accuracy_failed")
    if not t53_useful.passed:
        blocking.append("t53_selected_usefulness_failed")
    if not t53_exclusions.passed:
        blocking.append("t53_erroneous_exclusions_failed")
    if not t54_missed_repeats.passed:
        blocking.append("t54_missed_repeats_failed")
    if not t54_incorrect_merges.passed:
        blocking.append("t54_incorrect_merges_failed")
    if not t54_false_updates.passed:
        blocking.append("t54_false_updates_failed")
    if not t54_missed_updates.passed:
        blocking.append("t54_missed_updates_failed")
    if not is_human_frozen_gold:
        blocking.append("synthetic_fixture_pilot_cannot_certify_production_adoption")

    adoption_eligible = all_metrics_passed and resources_ok and is_human_frozen_gold
    disp_tuple = tuple(sorted(disposition_counts.items()))

    receipt_core = {
        "schema_version": PILOT_SCHEMA_VERSION,
        "pilot_id": pilot_id.strip(),
        "is_human_frozen_gold": is_human_frozen_gold,
        "candidate_binding_digest": candidate_digest,
        "resource_measurement": asdict(resource_measurement),
        "t53_assigned_accuracy": asdict(t53_assigned),
        "t53_selected_usefulness": asdict(t53_useful),
        "t53_erroneous_exclusions": asdict(t53_exclusions),
        "t53_qualifying_pre_admission_losses": qualifying_pre_admission_losses,
        "t53_per_domain": [asdict(item) for item in per_domain_breakdown],
        "t53_disposition_counts": list(disp_tuple),
        "t54_missed_repeats": asdict(t54_missed_repeats),
        "t54_incorrect_merges": asdict(t54_incorrect_merges),
        "t54_false_updates": asdict(t54_false_updates),
        "t54_missed_updates": asdict(t54_missed_updates),
        "adoption_eligible": adoption_eligible,
        "blocking_reasons": blocking,
    }
    return PilotEvaluationReceipt(
        schema_version=PILOT_SCHEMA_VERSION,
        pilot_id=pilot_id.strip(),
        is_human_frozen_gold=is_human_frozen_gold,
        candidate_binding_digest=candidate_digest,
        candidate_model_id=validated_candidate.model_id,
        candidate_pinned_revision=validated_candidate.pinned_revision,
        candidate_license_spdx=validated_candidate.license_spdx,
        resource_measurement=resource_measurement,
        resources_within_envelope=resources_ok,
        t53_assigned_accuracy=t53_assigned,
        t53_selected_usefulness=t53_useful,
        t53_erroneous_exclusions=t53_exclusions,
        t53_qualifying_pre_admission_losses=qualifying_pre_admission_losses,
        t53_per_domain=per_domain_breakdown,
        t53_disposition_counts=disp_tuple,
        t54_missed_repeats=t54_missed_repeats,
        t54_incorrect_merges=t54_incorrect_merges,
        t54_false_updates=t54_false_updates,
        t54_missed_updates=t54_missed_updates,
        t53_passed=t53_passed,
        t54_passed=t54_passed,
        all_metrics_passed=all_metrics_passed,
        adoption_eligible=adoption_eligible,
        blocking_reasons=tuple(blocking),
        receipt_digest=_canonical_digest(receipt_core),
    )
