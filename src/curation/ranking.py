"""TP14 deterministic curation ranking, event deduplication, and selection cap.

Ranks qualified TP13 ArticleCurationAssessment candidates under Design C05:
1. Uncovered ("new") before qualifying ("meaningful_update").
2. Usefulness band ("substantive_actionable" before "substantive_explanatory").
3. Publication freshness with precision retained (never inventing midnight).
4. Stable article_id tie-breaker.

Enforces one selected representative per repeated event (attaching complementary
support references without consuming extra slots) and a configurable maximum of
up to two articles per primary domain (retiring legacy three-per-domain positive
selection). Cap-limited nonselection is recorded separately from abstention,
rejection, and error dispositions.
"""

from dataclasses import asdict, dataclass
from datetime import date, datetime
import hashlib
import json

from src.curation.assessment import ArticleCurationAssessment
from src.curation.candidate import LocalCandidateBinding, validate_candidate_binding
from src.curation.domains import domain_ids
from src.curation.eligibility import EligibleCurationInput, WindowEligibility
from src.curation.history import NoveltyDecision
from src.curation.semantic import WholeArticleJudgment


RANKING_SCHEMA_VERSION = 1
DEFAULT_MAX_PER_PRIMARY = 2
MAX_ALLOWED_PER_PRIMARY = 2
_VALID_DOMAINS = frozenset(domain_ids())
_NOVELTY_PRIORITY = {"new": 0, "meaningful_update": 1}
_USEFULNESS_PRIORITY = {
    "substantive_actionable": 0,
    "substantive_explanatory": 1,
}


@dataclass(frozen=True)
class SelectedArticle:
    article_id: str
    version_id: str
    primary_domain: str
    secondary_tags: tuple[str, ...]
    usefulness_band: str
    novelty_decision: str
    event_key: str
    complementary_article_ids: tuple[str, ...]
    published_local_date: date
    published_utc_instant: datetime | None
    published_precision: str
    rank_in_domain: int
    supporting_passage_ids: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class NonSelectedArticle:
    article_id: str
    version_id: str
    primary_domain: str | None
    disposition: str
    reason: str


@dataclass(frozen=True)
class SelectionReceipt:
    schema_version: int
    candidate_binding_digest: str
    max_per_primary: int
    max_total_selected: int
    selected: tuple[SelectedArticle, ...]
    cap_limited: tuple[NonSelectedArticle, ...]
    event_duplicates: tuple[NonSelectedArticle, ...]
    abstained: tuple[NonSelectedArticle, ...]
    repeated: tuple[NonSelectedArticle, ...]
    uncertain: tuple[NonSelectedArticle, ...]
    deferred: tuple[NonSelectedArticle, ...]
    invalid_candidates: tuple[NonSelectedArticle, ...]
    receipt_digest: str

    def selected_for_domain(self, domain_id: str) -> tuple[SelectedArticle, ...]:
        if type(domain_id) is not str or domain_id not in _VALID_DOMAINS:
            raise ValueError("unknown curation domain identifier")
        return tuple(item for item in self.selected if item.primary_domain == domain_id)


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


def _freshness_sort_key(
    local_date: date,
    utc_instant: datetime | None,
    precision: str,
) -> tuple[int, int, float]:
    """Order fresher dates first while preserving day-vs-instant precision."""
    day_key = -local_date.toordinal()
    if precision == "instant" and isinstance(utc_instant, datetime) and utc_instant.utcoffset() is not None:
        return (day_key, 0, -utc_instant.timestamp())
    # Day-only dates never invent a midnight or end-of-day timestamp.
    return (day_key, 1, 0.0)


def select_ranked_candidates(
    assessments: tuple[ArticleCurationAssessment, ...] | list[ArticleCurationAssessment],
    eligible_inputs: tuple[EligibleCurationInput, ...] | list[EligibleCurationInput],
    candidate: LocalCandidateBinding,
    *,
    max_per_primary: int = DEFAULT_MAX_PER_PRIMARY,
    complementary_event_groups: dict[str, str] | None = None,
) -> SelectionReceipt:
    """Rank qualified candidates and apply event-deduplication and domain caps."""
    validated_candidate = validate_candidate_binding(candidate)
    candidate_digest = validated_candidate.binding_digest()

    if (
        type(max_per_primary) is not int
        or max_per_primary < 1
        or max_per_primary > MAX_ALLOWED_PER_PRIMARY
    ):
        raise ValueError("max_per_primary must be an integer between 1 and 2")

    if not isinstance(assessments, (tuple, list)):
        raise ValueError("assessments must be a tuple or list")
    if not isinstance(eligible_inputs, (tuple, list)):
        raise ValueError("eligible_inputs must be a tuple or list")

    groups: dict[str, str] = {}
    if complementary_event_groups is not None:
        if type(complementary_event_groups) is not dict:
            raise ValueError("complementary_event_groups must be a dict or None")
        for key, value in complementary_event_groups.items():
            if type(key) is not str or not key.strip() or type(value) is not str or not value.strip():
                raise ValueError("invalid complementary_event_groups entry")
            groups[key] = value.strip()

    input_by_key: dict[tuple[str, str], EligibleCurationInput] = {}
    for inp in eligible_inputs:
        if not isinstance(inp, EligibleCurationInput):
            raise ValueError("eligible_inputs must contain EligibleCurationInput instances")
        if (
            type(inp.article_id) is not str
            or not inp.article_id.strip()
            or type(inp.version_id) is not str
            or not inp.version_id.strip()
        ):
            raise ValueError("eligible_inputs contains invalid article_id or version_id")
        key = (inp.article_id, inp.version_id)
        if key in input_by_key:
            raise ValueError("duplicate (article_id, version_id) in eligible_inputs")
        if inp.candidate_binding_digest == candidate_digest and inp.no_feed_category_shortcut is True:
            input_by_key[key] = inp

    qualified_records: list[tuple[ArticleCurationAssessment, EligibleCurationInput]] = []
    abstained: list[NonSelectedArticle] = []
    repeated: list[NonSelectedArticle] = []
    uncertain: list[NonSelectedArticle] = []
    deferred: list[NonSelectedArticle] = []
    invalid_candidates: list[NonSelectedArticle] = []

    seen_assessment_keys: set[tuple[str, str]] = set()
    for item in assessments:
        if not isinstance(item, ArticleCurationAssessment):
            invalid_candidates.append(
                NonSelectedArticle("", "", None, "invalid_candidate", "invalid assessment object")
            )
            continue
        art_id = item.article_id if type(item.article_id) is str else ""
        ver_id = item.version_id if type(item.version_id) is str else ""
        sem = item.semantic if isinstance(item.semantic, WholeArticleJudgment) else None
        primary = sem.primary_domain if sem is not None and type(sem.primary_domain) is str else None
        reason = item.reason if type(item.reason) is str else ""

        if not art_id.strip() or not ver_id.strip():
            invalid_candidates.append(
                NonSelectedArticle(art_id, ver_id, primary, "invalid_candidate", "missing_article_or_version_id")
            )
            continue

        if (art_id, ver_id) in seen_assessment_keys:
            invalid_candidates.append(
                NonSelectedArticle(art_id, ver_id, primary, "invalid_candidate", "duplicate_assessment_entry")
            )
            continue
        seen_assessment_keys.add((art_id, ver_id))

        if type(item.eligible_for_ranking) is not bool:
            invalid_candidates.append(
                NonSelectedArticle(art_id, ver_id, primary, "invalid_candidate", "invalid_eligible_for_ranking_flag")
            )
            continue

        if item.eligible_for_ranking is False:
            if sem is None:
                invalid_candidates.append(
                    NonSelectedArticle(art_id, ver_id, None, "invalid_candidate", "invalid_semantic_judgment")
                )
                continue
            disp = item.disposition if type(item.disposition) is str else "invalid_candidate"
            non_sel = NonSelectedArticle(art_id, ver_id, primary, disp, reason)
            if disp == "abstained":
                abstained.append(non_sel)
            elif disp == "repeated":
                repeated.append(non_sel)
            elif disp == "uncertain":
                uncertain.append(non_sel)
            elif disp == "deferred":
                deferred.append(non_sel)
            else:
                invalid_candidates.append(
                    NonSelectedArticle(art_id, ver_id, primary, "invalid_candidate", reason or "invalid_disposition")
                )
            continue

        matched_input = input_by_key.get((art_id, ver_id))
        win = (
            matched_input.window_eligibility
            if matched_input is not None and isinstance(matched_input.window_eligibility, WindowEligibility)
            else None
        )
        nov = item.novelty if isinstance(item.novelty, NoveltyDecision) else None
        precision_ok = (
            win is not None
            and type(win.resolved_local_date) is date
            and (
                (win.precision == "day" and win.resolved_utc_instant is None)
                or (
                    win.precision == "instant"
                    and isinstance(win.resolved_utc_instant, datetime)
                    and win.resolved_utc_instant.utcoffset() is not None
                )
            )
        )
        update_event_ok = (
            nov is not None
            and (
                nov.decision == "new"
                or (
                    nov.decision == "meaningful_update"
                    and type(nov.matched_event_id) is str
                    and bool(nov.matched_event_id.strip())
                )
            )
        )
        if (
            matched_input is None
            or win is None
            or win.eligible is not True
            or not precision_ok
            or item.disposition != "qualified"
            or sem is None
            or sem.status != "assessed"
            or sem.article_id != art_id
            or sem.version_id != ver_id
            or sem.semantic_cache_key != matched_input.semantic_cache_key
            or type(sem.primary_domain) is not str
            or sem.primary_domain not in _VALID_DOMAINS
            or type(sem.usefulness_band) is not str
            or sem.usefulness_band not in _USEFULNESS_PRIORITY
            or type(sem.secondary_tags) is not tuple
            or any(type(tag) is not str or tag not in _VALID_DOMAINS for tag in sem.secondary_tags)
            or type(sem.supporting_passage_ids) is not tuple
            or any(type(pid) is not str or not pid.strip() for pid in sem.supporting_passage_ids)
            or nov is None
            or nov.article_id != art_id
            or nov.version_id != ver_id
            or type(nov.decision) is not str
            or nov.decision not in _NOVELTY_PRIORITY
            or not update_event_ok
        ):
            invalid_candidates.append(
                NonSelectedArticle(
                    art_id,
                    ver_id,
                    primary,
                    "invalid_candidate",
                    "missing_or_mismatched_eligible_input_or_assessment",
                )
            )
            continue

        qualified_records.append((item, matched_input))

    def _sort_key(pair: tuple[ArticleCurationAssessment, EligibleCurationInput]):
        assmt, inp = pair
        win = inp.window_eligibility
        return (
            _NOVELTY_PRIORITY[assmt.novelty.decision],
            _USEFULNESS_PRIORITY[assmt.semantic.usefulness_band],
            _freshness_sort_key(win.resolved_local_date, win.resolved_utc_instant, win.precision),
            assmt.article_id,
            assmt.version_id,
        )

    qualified_records.sort(key=_sort_key)

    selected_list: list[SelectedArticle] = []
    complementary_map: dict[int, list[str]] = {}
    event_to_selected_idx: dict[str, int] = {}
    domain_counts: dict[str, int] = {dom: 0 for dom in domain_ids()}
    cap_limited: list[NonSelectedArticle] = []
    event_duplicates: list[NonSelectedArticle] = []

    for assmt, inp in qualified_records:
        primary = assmt.semantic.primary_domain
        assert primary is not None
        if assmt.article_id in groups:
            event_key = f"group:{groups[assmt.article_id]}"
        elif assmt.novelty.decision == "meaningful_update" and assmt.novelty.matched_event_id:
            event_key = f"event:{assmt.novelty.matched_event_id}"
        else:
            event_key = f"article:{assmt.article_id}"

        if event_key in event_to_selected_idx:
            rep_idx = event_to_selected_idx[event_key]
            if (
                assmt.article_id != selected_list[rep_idx].article_id
                and assmt.article_id not in complementary_map[rep_idx]
            ):
                complementary_map[rep_idx].append(assmt.article_id)
            event_duplicates.append(
                NonSelectedArticle(
                    article_id=assmt.article_id,
                    version_id=assmt.version_id,
                    primary_domain=primary,
                    disposition="event_duplicate_nonselection",
                    reason=f"complementary_or_duplicate_of_{selected_list[rep_idx].article_id}",
                )
            )
            continue

        if domain_counts[primary] >= max_per_primary:
            cap_limited.append(
                NonSelectedArticle(
                    article_id=assmt.article_id,
                    version_id=assmt.version_id,
                    primary_domain=primary,
                    disposition="cap_limited_nonselection",
                    reason=f"primary_domain_cap_{max_per_primary}_reached",
                )
            )
            continue

        domain_counts[primary] += 1
        win = inp.window_eligibility
        idx = len(selected_list)
        complementary_map[idx] = []
        event_to_selected_idx[event_key] = idx
        selected_list.append(
            SelectedArticle(
                article_id=assmt.article_id,
                version_id=assmt.version_id,
                primary_domain=primary,
                secondary_tags=assmt.semantic.secondary_tags,
                usefulness_band=assmt.semantic.usefulness_band,
                novelty_decision=assmt.novelty.decision,
                event_key=event_key,
                complementary_article_ids=(),
                published_local_date=win.resolved_local_date,
                published_utc_instant=win.resolved_utc_instant,
                published_precision=win.precision,
                rank_in_domain=domain_counts[primary],
                supporting_passage_ids=assmt.semantic.supporting_passage_ids,
                reason=assmt.reason,
            )
        )

    final_selected = tuple(
        SelectedArticle(
            article_id=item.article_id,
            version_id=item.version_id,
            primary_domain=item.primary_domain,
            secondary_tags=item.secondary_tags,
            usefulness_band=item.usefulness_band,
            novelty_decision=item.novelty_decision,
            event_key=item.event_key,
            complementary_article_ids=tuple(complementary_map[idx]),
            published_local_date=item.published_local_date,
            published_utc_instant=item.published_utc_instant,
            published_precision=item.published_precision,
            rank_in_domain=item.rank_in_domain,
            supporting_passage_ids=item.supporting_passage_ids,
            reason=item.reason,
        )
        for idx, item in enumerate(selected_list)
    )

    def _non_sel_key(item: NonSelectedArticle) -> tuple[str, str, str, str]:
        return (item.article_id, item.version_id, item.disposition, item.reason)

    abstained_sorted = tuple(sorted(abstained, key=_non_sel_key))
    repeated_sorted = tuple(sorted(repeated, key=_non_sel_key))
    uncertain_sorted = tuple(sorted(uncertain, key=_non_sel_key))
    deferred_sorted = tuple(sorted(deferred, key=_non_sel_key))
    invalid_sorted = tuple(sorted(invalid_candidates, key=_non_sel_key))

    max_total = max_per_primary * len(domain_ids())
    receipt_core = {
        "schema_version": RANKING_SCHEMA_VERSION,
        "candidate_binding_digest": candidate_digest,
        "max_per_primary": max_per_primary,
        "max_total_selected": max_total,
        "selected": [asdict(s) for s in final_selected],
        "cap_limited": [asdict(x) for x in cap_limited],
        "event_duplicates": [asdict(x) for x in event_duplicates],
        "abstained": [asdict(x) for x in abstained_sorted],
        "repeated": [asdict(x) for x in repeated_sorted],
        "uncertain": [asdict(x) for x in uncertain_sorted],
        "deferred": [asdict(x) for x in deferred_sorted],
        "invalid_candidates": [asdict(x) for x in invalid_sorted],
    }
    return SelectionReceipt(
        schema_version=RANKING_SCHEMA_VERSION,
        candidate_binding_digest=candidate_digest,
        max_per_primary=max_per_primary,
        max_total_selected=max_total,
        selected=final_selected,
        cap_limited=tuple(cap_limited),
        event_duplicates=tuple(event_duplicates),
        abstained=abstained_sorted,
        repeated=repeated_sorted,
        uncertain=uncertain_sorted,
        deferred=deferred_sorted,
        invalid_candidates=invalid_sorted,
        receipt_digest=_canonical_digest(receipt_core),
    )
