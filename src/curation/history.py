"""TP13 exhaustive event-history novelty/update comparison and exact-valid cache.

Enumerates every recorded event dossier in the frozen HistorySnapshot plus
prior same-run candidates. Lexical overlap only orders comparison work and
never excludes remaining dossiers. Missing history, missing required full
comparison bodies, unfinished comparisons, or uncertain verdicts fail closed
(uncertain/deferred), never returning new or meaningful_update.
"""

from dataclasses import asdict, dataclass
import hashlib
import json
import re
from typing import Callable

from src.curation.eligibility import EligibleCurationInput
from src.evidence_contracts import SourceUnit, validate_source_unit


HISTORY_SCHEMA_VERSION = 1
PAIR_VERDICTS = frozenset({"same", "distinct", "uncertain"})
NOVELTY_DECISIONS = frozenset({"new", "repeated", "meaningful_update", "uncertain", "deferred"})
_TARGET_KINDS = frozenset({"dossier", "same_run"})
_WORD_RE = re.compile(r"[a-z0-9]+")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class EventDossier:
    dossier_id: str
    event_id: str
    episode_id: str
    article_id: str
    version_id: str
    supported_facts: tuple[str, ...]
    qualifications: tuple[str, ...] = ()
    lexical_terms: tuple[str, ...] = ()
    full_body_available: bool = True

    def dossier_digest(self) -> str:
        payload = asdict(validate_event_dossier(self))
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class HistorySnapshot:
    history_revision: str
    history_complete: bool
    dossiers: tuple[EventDossier, ...]


@dataclass(frozen=True)
class PairComparisonResult:
    target_id: str
    target_kind: str  # "dossier" | "same_run"
    verdict: str  # "same" | "distinct" | "uncertain"
    supporting_passage_ids: tuple[str, ...]
    absent_before_info: str = ""
    practical_effect: str = ""
    superficial_change_only: bool = False
    needs_full_body: bool = False
    used_full_body: bool = False
    reason: str = ""


@dataclass(frozen=True)
class NoveltyDecision:
    schema_version: int
    article_id: str
    version_id: str
    history_revision: str
    decision: str  # "new" | "repeated" | "meaningful_update" | "uncertain" | "deferred"
    matched_event_id: str
    matched_target_id: str
    absent_before_info: str
    practical_effect: str
    supporting_passage_ids: tuple[str, ...]
    compared_target_ids: tuple[str, ...]
    total_required_comparisons: int
    completed_comparisons: int
    cache_hits: int
    reason: str


EventComparator = Callable[
    [EligibleCurationInput, EventDossier | SourceUnit, SourceUnit | None],
    PairComparisonResult,
]
FullBodyLookup = Callable[[str], SourceUnit | None]


def _nonempty(value: object, label: str) -> None:
    if type(value) is not str or not value.strip() or "\x00" in value:
        raise ValueError(f"missing or invalid {label}")


def _canonical_digest(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_event_dossier(dossier: EventDossier) -> EventDossier:
    if not isinstance(dossier, EventDossier):
        raise ValueError("invalid event dossier")
    for field_name in ("dossier_id", "event_id", "episode_id", "article_id", "version_id"):
        _nonempty(getattr(dossier, field_name), field_name)
    if type(dossier.supported_facts) is not tuple or not dossier.supported_facts:
        raise ValueError("event dossier requires supported_facts")
    if any(type(item) is not str or not item.strip() for item in dossier.supported_facts):
        raise ValueError("invalid supported_facts in event dossier")
    if type(dossier.qualifications) is not tuple or any(
        type(item) is not str or not item.strip() for item in dossier.qualifications
    ):
        raise ValueError("invalid qualifications in event dossier")
    if type(dossier.lexical_terms) is not tuple or any(
        type(item) is not str or not item.strip() for item in dossier.lexical_terms
    ):
        raise ValueError("invalid lexical_terms in event dossier")
    if type(dossier.full_body_available) is not bool:
        raise ValueError("invalid full_body_available flag")
    return dossier


def validate_history_snapshot(snapshot: HistorySnapshot) -> HistorySnapshot:
    if not isinstance(snapshot, HistorySnapshot):
        raise ValueError("invalid history snapshot")
    _nonempty(snapshot.history_revision, "history_revision")
    if type(snapshot.history_complete) is not bool:
        raise ValueError("invalid history_complete flag")
    if type(snapshot.dossiers) is not tuple:
        raise ValueError("invalid dossiers collection")
    seen_ids: set[str] = set()
    for dossier in snapshot.dossiers:
        validated = validate_event_dossier(dossier)
        if validated.dossier_id in seen_ids:
            raise ValueError("duplicate dossier_id in history snapshot")
        seen_ids.add(validated.dossier_id)
    return snapshot


def _lexical_tokens(text: str) -> frozenset[str]:
    return frozenset(_WORD_RE.findall(text.lower()))


def _target_overlap_score(candidate_tokens: frozenset[str], target: EventDossier | SourceUnit) -> int:
    """Shortlist helper: orders comparisons only, never excludes any target."""
    if isinstance(target, EventDossier):
        parts = list(target.supported_facts) + list(target.lexical_terms)
        target_tokens = _lexical_tokens(" ".join(parts))
    else:
        target_tokens = _lexical_tokens(" ".join(b.text for b in target.blocks))
    return len(candidate_tokens & target_tokens)


def _validate_pair_result(
    result: PairComparisonResult,
    expected_target_id: str,
    expected_kind: str,
    valid_passage_ids: frozenset[str],
    *,
    require_full_body: bool = False,
    allow_needs_full_body: bool = True,
) -> str | None:
    if not isinstance(result, PairComparisonResult):
        return "invalid_comparison_result"
    if type(result.target_id) is not str or result.target_id != expected_target_id:
        return "comparison_target_mismatch"
    if type(result.target_kind) is not str or result.target_kind != expected_kind:
        return "comparison_target_kind_mismatch"
    if type(result.verdict) is not str or result.verdict not in PAIR_VERDICTS:
        return "invalid_comparison_verdict"
    if type(result.supporting_passage_ids) is not tuple or any(
        type(pid) is not str or pid not in valid_passage_ids
        for pid in result.supporting_passage_ids
    ):
        return "invalid_comparison_passage_citation"
    if (
        type(result.absent_before_info) is not str
        or type(result.practical_effect) is not str
        or type(result.superficial_change_only) is not bool
        or type(result.needs_full_body) is not bool
        or type(result.used_full_body) is not bool
        or type(result.reason) is not str
    ):
        return "invalid_comparison_fields"
    if require_full_body and result.used_full_body is not True:
        return "full_body_comparison_not_used"
    if not allow_needs_full_body and result.needs_full_body and not result.used_full_body:
        return "full_body_comparison_not_used"
    return None


class ComparisonCache:
    """Exact-valid pair comparison cache bound to candidate, target, and history."""

    def __init__(self) -> None:
        self._entries: dict[str, PairComparisonResult] = {}

    @staticmethod
    def make_key(
        candidate_version_id: str,
        target_kind: str,
        target_digest: str,
        candidate_binding_digest: str,
        history_revision: str,
    ) -> str:
        for label, val in (
            ("candidate_version_id", candidate_version_id),
            ("target_kind", target_kind),
            ("target_digest", target_digest),
            ("candidate_binding_digest", candidate_binding_digest),
            ("history_revision", history_revision),
        ):
            if type(val) is not str or not val:
                raise ValueError(f"invalid cache key field: {label}")
        return _canonical_digest({
            "schema_version": HISTORY_SCHEMA_VERSION,
            "candidate_version_id": candidate_version_id,
            "target_kind": target_kind,
            "target_digest": target_digest,
            "candidate_binding_digest": candidate_binding_digest,
            "history_revision": history_revision,
        })

    def get(self, key: str) -> PairComparisonResult | None:
        if type(key) is not str:
            return None
        return self._entries.get(key)

    def put(self, key: str, result: PairComparisonResult) -> None:
        if type(key) is not str or not isinstance(result, PairComparisonResult):
            return
        if result.needs_full_body and not result.used_full_body:
            return
        if result.verdict in ("same", "distinct"):
            self._entries[key] = result

    def __len__(self) -> int:
        return len(self._entries)


def evaluate_novelty(
    curation_input: EligibleCurationInput,
    history: HistorySnapshot,
    comparator: EventComparator,
    *,
    same_run_units: tuple[SourceUnit, ...] = (),
    full_body_lookup: FullBodyLookup | None = None,
    cache: ComparisonCache | None = None,
    max_comparisons_budget: int | None = None,
) -> NoveltyDecision:
    """Exhaustively compare candidate against all dossiers and prior same-run units."""
    art_id = (
        curation_input.article_id
        if isinstance(curation_input, EligibleCurationInput)
        and type(curation_input.article_id) is str
        else ""
    )
    ver_id = (
        curation_input.version_id
        if isinstance(curation_input, EligibleCurationInput)
        and type(curation_input.version_id) is str
        else ""
    )
    hist_rev = (
        history.history_revision
        if isinstance(history, HistorySnapshot) and type(history.history_revision) is str
        else ""
    )

    def _fail(decision: str, reason: str, *, compared=(), total=0, completed=0, hits=0) -> NoveltyDecision:
        return NoveltyDecision(
            schema_version=HISTORY_SCHEMA_VERSION,
            article_id=art_id,
            version_id=ver_id,
            history_revision=hist_rev,
            decision=decision,
            matched_event_id="",
            matched_target_id="",
            absent_before_info="",
            practical_effect="",
            supporting_passage_ids=(),
            compared_target_ids=tuple(compared),
            total_required_comparisons=total,
            completed_comparisons=completed,
            cache_hits=hits,
            reason=reason,
        )

    if not isinstance(curation_input, EligibleCurationInput):
        return _fail("uncertain", "invalid_curation_input")
    try:
        validated_unit = validate_source_unit(curation_input.unit)
    except ValueError:
        return _fail("uncertain", "invalid_curation_input")
    if (
        type(curation_input.article_id) is not str
        or curation_input.article_id != validated_unit.article_id
        or type(curation_input.version_id) is not str
        or curation_input.version_id != validated_unit.version_id
        or type(curation_input.normalized_sha256) is not str
        or curation_input.normalized_sha256 != validated_unit.normalized_sha256
        or type(curation_input.candidate_binding_digest) is not str
        or not _SHA256.fullmatch(curation_input.candidate_binding_digest)
    ):
        return _fail("uncertain", "invalid_curation_input")

    try:
        validated_history = validate_history_snapshot(history)
    except ValueError:
        return _fail("uncertain", "invalid_history_snapshot")
    hist_rev = validated_history.history_revision

    if validated_history.history_complete is not True:
        return _fail("uncertain", "missing_required_event_history")

    if not callable(comparator):
        return _fail("deferred", "missing_event_comparator")

    if cache is not None and not isinstance(cache, ComparisonCache):
        return _fail("deferred", "invalid_comparison_cache")

    if type(same_run_units) is not tuple:
        return _fail("uncertain", "invalid_same_run_units")
    validated_same_run: list[SourceUnit] = []
    for peer in same_run_units:
        if not isinstance(peer, SourceUnit):
            return _fail("uncertain", "invalid_same_run_units")
        try:
            validate_source_unit(peer)
        except ValueError:
            return _fail("uncertain", "invalid_same_run_units")
        if (
            peer.version_id == validated_unit.version_id
            or peer.normalized_sha256 == validated_unit.normalized_sha256
        ):
            return NoveltyDecision(
                schema_version=HISTORY_SCHEMA_VERSION,
                article_id=art_id,
                version_id=ver_id,
                history_revision=hist_rev,
                decision="repeated",
                matched_event_id=peer.article_id,
                matched_target_id=peer.article_id,
                absent_before_info="",
                practical_effect="",
                supporting_passage_ids=(),
                compared_target_ids=(peer.article_id,),
                total_required_comparisons=len(validated_history.dossiers) + len(same_run_units),
                completed_comparisons=1,
                cache_hits=0,
                reason="exact_same_run_duplicate",
            )
        validated_same_run.append(peer)

    if max_comparisons_budget is not None:
        if type(max_comparisons_budget) is not int or max_comparisons_budget < 0:
            return _fail("deferred", "invalid_comparison_budget")

    # Enumerate ALL recorded dossiers + prior same-run units.
    # Lexical overlap only orders comparisons; no dossier is ever excluded.
    candidate_tokens = _lexical_tokens(" ".join(b.text for b in curation_input.unit.blocks))
    targets: list[tuple[int, int, str, str, str, EventDossier | SourceUnit]] = []
    for idx, dossier in enumerate(validated_history.dossiers):
        score = _target_overlap_score(candidate_tokens, dossier)
        targets.append((score, idx, "dossier", dossier.dossier_id, dossier.dossier_digest(), dossier))
    offset = len(validated_history.dossiers)
    for idx, peer in enumerate(validated_same_run):
        score = _target_overlap_score(candidate_tokens, peer)
        targets.append((score, offset + idx, "same_run", peer.article_id, peer.version_id, peer))

    # Deterministic descending overlap order with stable tie-break.
    targets.sort(key=lambda item: (-item[0], item[1]))
    total_required = len(targets)
    valid_passages = frozenset(p.passage_id for p in curation_input.unit.passages)

    compared_ids: list[str] = []
    results: list[tuple[str, EventDossier | SourceUnit, PairComparisonResult]] = []
    uncached_calls = 0
    cache_hits = 0

    for _, _, kind, target_id, target_digest, target_obj in targets:
        cache_key = ComparisonCache.make_key(
            curation_input.version_id,
            kind,
            target_digest,
            curation_input.candidate_binding_digest,
            hist_rev,
        )
        cached_result = cache.get(cache_key) if cache is not None else None
        if cached_result is not None:
            err = _validate_pair_result(
                cached_result,
                target_id,
                kind,
                valid_passages,
                allow_needs_full_body=False,
            )
            if err is None:
                cache_hits += 1
                compared_ids.append(target_id)
                results.append((kind, target_obj, cached_result))
                continue

        if max_comparisons_budget is not None and uncached_calls >= max_comparisons_budget:
            return _fail(
                "deferred",
                "unfinished_history_comparison_budget",
                compared=compared_ids,
                total=total_required,
                completed=len(compared_ids),
                hits=cache_hits,
            )

        uncached_calls += 1
        try:
            pair_result = comparator(curation_input, target_obj, None)
        except Exception:
            return _fail(
                "uncertain",
                "event_comparison_failed",
                compared=compared_ids,
                total=total_required,
                completed=len(compared_ids),
                hits=cache_hits,
            )

        err = _validate_pair_result(pair_result, target_id, kind, valid_passages)
        if err is not None:
            return _fail(
                "uncertain",
                err,
                compared=compared_ids,
                total=total_required,
                completed=len(compared_ids),
                hits=cache_hits,
            )

        # If dossier alone cannot establish before-knowledge, retrieve saved full body.
        if pair_result.needs_full_body and not pair_result.used_full_body:
            if kind == "same_run":
                full_body = target_obj
            else:
                assert isinstance(target_obj, EventDossier)
                if not target_obj.full_body_available or not callable(full_body_lookup):
                    return _fail(
                        "uncertain",
                        "missing_required_comparison_body",
                        compared=compared_ids,
                        total=total_required,
                        completed=len(compared_ids),
                        hits=cache_hits,
                    )
                try:
                    full_body = full_body_lookup(target_obj.version_id)
                except Exception:
                    full_body = None
                if not isinstance(full_body, SourceUnit):
                    return _fail(
                        "uncertain",
                        "missing_required_comparison_body",
                        compared=compared_ids,
                        total=total_required,
                        completed=len(compared_ids),
                        hits=cache_hits,
                    )
                try:
                    validate_source_unit(full_body)
                except ValueError:
                    return _fail(
                        "uncertain",
                        "missing_required_comparison_body",
                        compared=compared_ids,
                        total=total_required,
                        completed=len(compared_ids),
                        hits=cache_hits,
                    )
                if (
                    full_body.version_id != target_obj.version_id
                    or full_body.article_id != target_obj.article_id
                ):
                    return _fail(
                        "uncertain",
                        "comparison_body_version_mismatch",
                        compared=compared_ids,
                        total=total_required,
                        completed=len(compared_ids),
                        hits=cache_hits,
                    )
            if max_comparisons_budget is not None and uncached_calls >= max_comparisons_budget:
                return _fail(
                    "deferred",
                    "unfinished_history_comparison_budget",
                    compared=compared_ids,
                    total=total_required,
                    completed=len(compared_ids),
                    hits=cache_hits,
                )
            uncached_calls += 1
            try:
                pair_result = comparator(curation_input, target_obj, full_body)
            except Exception:
                return _fail(
                    "uncertain",
                    "event_comparison_failed",
                    compared=compared_ids,
                    total=total_required,
                    completed=len(compared_ids),
                    hits=cache_hits,
                )
            err = _validate_pair_result(
                pair_result,
                target_id,
                kind,
                valid_passages,
                require_full_body=True,
                allow_needs_full_body=False,
            )
            if err is not None:
                return _fail(
                    "uncertain",
                    err,
                    compared=compared_ids,
                    total=total_required,
                    completed=len(compared_ids),
                    hits=cache_hits,
                )

        if cache is not None:
            cache.put(cache_key, pair_result)
        compared_ids.append(target_id)
        results.append((kind, target_obj, pair_result))

    # Every required target is now accounted for.
    same_matches = [(k, obj, res) for k, obj, res in results if res.verdict == "same"]
    uncertain_matches = [(k, obj, res) for k, obj, res in results if res.verdict == "uncertain"]

    if same_matches:
        # Check whether any match is a pure repeat / superficial change or same-run duplicate.
        for kind, obj, res in same_matches:
            event_id = obj.event_id if isinstance(obj, EventDossier) else obj.article_id
            if kind == "same_run":
                return NoveltyDecision(
                    schema_version=HISTORY_SCHEMA_VERSION,
                    article_id=art_id,
                    version_id=ver_id,
                    history_revision=hist_rev,
                    decision="repeated",
                    matched_event_id=event_id,
                    matched_target_id=res.target_id,
                    absent_before_info="",
                    practical_effect="",
                    supporting_passage_ids=res.supporting_passage_ids,
                    compared_target_ids=tuple(compared_ids),
                    total_required_comparisons=total_required,
                    completed_comparisons=len(compared_ids),
                    cache_hits=cache_hits,
                    reason=res.reason or "same_run_repeated_event",
                )
            if res.superficial_change_only:
                return NoveltyDecision(
                    schema_version=HISTORY_SCHEMA_VERSION,
                    article_id=art_id,
                    version_id=ver_id,
                    history_revision=hist_rev,
                    decision="repeated",
                    matched_event_id=event_id,
                    matched_target_id=res.target_id,
                    absent_before_info="",
                    practical_effect="",
                    supporting_passage_ids=res.supporting_passage_ids,
                    compared_target_ids=tuple(compared_ids),
                    total_required_comparisons=total_required,
                    completed_comparisons=len(compared_ids),
                    cache_hits=cache_hits,
                    reason=res.reason or "superficial_change_not_update",
                )

        # If any other comparison was uncertain, cannot claim a clean update.
        if uncertain_matches:
            return _fail(
                "uncertain",
                "uncertain_event_comparison",
                compared=compared_ids,
                total=total_required,
                completed=len(compared_ids),
                hits=cache_hits,
            )

        # Evaluate dossier matches for qualifying meaningful_update.
        qualifying_updates = [
            (obj, res)
            for kind, obj, res in same_matches
            if kind == "dossier"
            and isinstance(obj, EventDossier)
            and res.absent_before_info.strip()
            and res.practical_effect.strip()
            and res.supporting_passage_ids
        ]
        if len(qualifying_updates) == 1 and len(same_matches) == 1:
            dossier_obj, upd_res = qualifying_updates[0]
            return NoveltyDecision(
                schema_version=HISTORY_SCHEMA_VERSION,
                article_id=art_id,
                version_id=ver_id,
                history_revision=hist_rev,
                decision="meaningful_update",
                matched_event_id=dossier_obj.event_id,
                matched_target_id=upd_res.target_id,
                absent_before_info=upd_res.absent_before_info.strip(),
                practical_effect=upd_res.practical_effect.strip(),
                supporting_passage_ids=upd_res.supporting_passage_ids,
                compared_target_ids=tuple(compared_ids),
                total_required_comparisons=total_required,
                completed_comparisons=len(compared_ids),
                cache_hits=cache_hits,
                reason=upd_res.reason or "meaningful_update_with_practical_effect",
            )

        first_obj, first_res = same_matches[0][1], same_matches[0][2]
        event_id = first_obj.event_id if isinstance(first_obj, EventDossier) else first_obj.article_id
        return NoveltyDecision(
            schema_version=HISTORY_SCHEMA_VERSION,
            article_id=art_id,
            version_id=ver_id,
            history_revision=hist_rev,
            decision="repeated",
            matched_event_id=event_id,
            matched_target_id=first_res.target_id,
            absent_before_info="",
            practical_effect="",
            supporting_passage_ids=first_res.supporting_passage_ids,
            compared_target_ids=tuple(compared_ids),
            total_required_comparisons=total_required,
            completed_comparisons=len(compared_ids),
            cache_hits=cache_hits,
            reason=first_res.reason or "already_covered_event",
        )

    if uncertain_matches:
        return _fail(
            "uncertain",
            "uncertain_event_comparison",
            compared=compared_ids,
            total=total_required,
            completed=len(compared_ids),
            hits=cache_hits,
        )

    return NoveltyDecision(
        schema_version=HISTORY_SCHEMA_VERSION,
        article_id=art_id,
        version_id=ver_id,
        history_revision=hist_rev,
        decision="new",
        matched_event_id="",
        matched_target_id="",
        absent_before_info="",
        practical_effect="",
        supporting_passage_ids=(),
        compared_target_ids=tuple(compared_ids),
        total_required_comparisons=total_required,
        completed_comparisons=len(compared_ids),
        cache_hits=cache_hits,
        reason="distinct_from_all_recorded_events",
    )
