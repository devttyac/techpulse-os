"""TP06 Phase 2-4 publication join under one frozen run context.

The join never fetches, calls a model, or repairs retained state itself. Each
phase is an injected stage so tests (and later approved acquisition, curation
and generation adapters) can supply real behaviour. A run publishes zero or one
episode: either every required reference is committed in one StateStore
transaction together with its required audit result, or nothing is written.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import hashlib
import json
import re
from typing import Any, Awaitable, Callable

from src.operations import OperationEvent, membership_digest
from src.run_coordinator import FrozenWindow, ZoneRules


_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_EPISODE = re.compile(r"ep-([0-9]+)\Z")
_RESERVED_METADATA = frozenset({
    "schema", "id", "episode_number", "run_id", "settings_revision", "timezone_id",
    "rule_sha256", "window", "article_version_ids", "coverage_keys", "audio"})
EPISODE_SCHEMA = "techpulse-managed-episode-v1"
FIRST_MANAGED_EPISODE = 143

ACQUISITION_STATUSES = frozenset({"admitted", "source_not_ready", "failed",
                                  "no_content", "not_admitted"})
CURATION_STATUSES = frozenset({"selected", "no_content", "failed", "budget_limited"})
GENERATION_STATUSES = frozenset({"ready", "failed"})


class PublicationBlocked(RuntimeError):
    """A required invariant failed before any durable publication write."""


@dataclass(frozen=True)
class RunContext:
    """Immutable view of the context frozen in the durable run claim."""

    run_id: str
    trigger: str
    settings_revision: int
    schedule_revision: int
    timezone_id: str
    rule_sha256: str
    rule_provider: str
    local_date: date
    lower_date: date
    lower_utc: datetime
    started_utc: datetime

    @classmethod
    def from_claim(cls, run_id, context):
        try:
            if type(run_id) is not str or not run_id or type(context) is not dict:
                raise ValueError("invalid run claim")
            result = cls(
                run_id=run_id, trigger=context["trigger"],
                settings_revision=context["settings_revision"],
                schedule_revision=context["schedule_revision"],
                timezone_id=context["timezone_id"], rule_sha256=context["rule_sha256"],
                rule_provider=context["rule_provider"],
                local_date=date.fromisoformat(context["local_date"]),
                lower_date=date.fromisoformat(context["lower_date"]),
                lower_utc=datetime.fromisoformat(context["lower_utc"]),
                started_utc=datetime.fromisoformat(context["started_utc"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise PublicationBlocked("frozen run context is incomplete") from exc
        if (result.trigger not in ("scheduled", "manual", "recovery")
                or type(result.settings_revision) is not int
                or type(result.schedule_revision) is not int
                or type(result.timezone_id) is not str
                or not _SHA256.fullmatch(str(result.rule_sha256))
                or result.lower_utc.tzinfo is None or result.started_utc.tzinfo is None):
            raise PublicationBlocked("frozen run context is invalid")
        return result

    def window(self):
        return FrozenWindow(self.local_date, self.lower_date, self.lower_utc,
                            self.started_utc, self.timezone_id, self.rule_sha256)

    def zone_rules(self, store):
        for item in store.schedule_revisions():
            if item["revision"] == self.schedule_revision:
                rules = ZoneRules(item["timezone_id"], item["rule_bytes"],
                                  item["rule_sha256"], item["rule_provider"])
                if rules.sha256 != self.rule_sha256 or rules.zone_id != self.timezone_id:
                    raise PublicationBlocked("frozen timezone rules changed")
                return rules
        raise PublicationBlocked("frozen schedule revision is unavailable")

    def public_window(self):
        return {"local_date": self.local_date.isoformat(),
                "lower_date": self.lower_date.isoformat(),
                "lower_utc": self.lower_utc.isoformat(),
                "upper_utc": self.started_utc.isoformat()}


@dataclass(frozen=True)
class AcquisitionResult:
    status: str
    version_ids: tuple = ()
    reason: str | None = None


@dataclass(frozen=True)
class CurationResult:
    status: str
    selected_version_ids: tuple = ()
    coverage_keys: tuple = ()
    reason: str | None = None


@dataclass(frozen=True)
class GenerationRequest:
    episode_id: str
    episode_number: int
    selected_version_ids: tuple
    coverage_keys: tuple


@dataclass(frozen=True)
class GenerationResult:
    status: str
    metadata: dict = field(default_factory=dict)
    main_audio_artifact_id: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class PublicationStages:
    """Async phase callables: acquire(ctx, store, diagnostics),
    curate(ctx, store, version_ids), generate(ctx, store, request)."""

    acquire: Callable[..., Awaitable[AcquisitionResult]]
    curate: Callable[..., Awaitable[CurationResult]]
    generate: Callable[..., Awaitable[GenerationResult]]


@dataclass(frozen=True)
class PublicationOutcome:
    status: str  # completed | no_content | failed
    reason: str | None = None
    episode_id: str | None = None
    audio_status: str | None = None
    audio_reason: str | None = None
    stage_states: dict = field(default_factory=dict)
    cleanup: str | None = None


async def _not_admitted(context, store, diagnostics):
    # Complete-body admission profiles are not approved yet (profiles.json is
    # empty), so nothing can be admitted: this is not an empty-source result.
    return AcquisitionResult("not_admitted", (), "source_not_admitted")


async def _curation_unconfigured(context, store, version_ids):
    return CurationResult("failed", reason="curation_not_configured")


async def _generation_unconfigured(context, store, request):
    return GenerationResult("failed", reason="generation_not_configured")


def default_stages():
    """Fail-closed stages used until approved adapters are supplied."""
    return PublicationStages(_not_admitted, _curation_unconfigured, _generation_unconfigured)


def _safe_reason(value, fallback):
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,64}", value) else fallback


def next_episode_number(store, episodes_dir=None):
    """Return the next number above every managed (including retired) and legacy episode.

    A retired episode keeps its row, so its id can never be minted again.
    """
    import os
    highest = FIRST_MANAGED_EPISODE - 1
    for (episode_id,) in store._db.execute("SELECT episode_id FROM episodes"):
        match = _EPISODE.fullmatch(episode_id)
        if match:
            highest = max(highest, int(match.group(1)))
    if episodes_dir is not None:
        try:
            names = os.listdir(episodes_dir)
        except OSError:
            names = []
        for name in names:
            match = re.fullmatch(r"ep-([0-9]+)\.json", name)
            if match:
                highest = max(highest, int(match.group(1)))
    return highest + 1


def _encode_metadata(metadata):
    return json.dumps(metadata, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _verify_main_audio(store, episode_id, artifact_id):
    """Return (True, '') only for a decodable committed main_audio artifact."""
    from src.audio_contracts import validate_main_audio_store_metadata
    from src.tts_engine import verify_decoded_audio_bytes
    try:
        stored = store.read_artifact(artifact_id)
        if stored is None:
            return False, "main_audio_artifact_missing"
        body, metadata = stored
        ok, reason, artifact = validate_main_audio_store_metadata(
            metadata, expected_episode_id=episode_id, expected_artifact_id=artifact_id,
            audio_bytes=body)
        if not ok or artifact is None:
            return False, _safe_reason(reason, "main_audio_metadata_invalid")
        decoded = verify_decoded_audio_bytes(
            body, expected_sha256=artifact.content_sha256,
            expected_byte_length=artifact.byte_length)
        if not decoded.valid:
            return False, _safe_reason(decoded.failure_reason, "main_audio_decode_failed")
        row = store._db.execute("SELECT kind FROM artifacts WHERE artifact_id = ?",
                                (artifact_id,)).fetchone()
        if row is None or row[0] != "main_audio":
            return False, "main_audio_kind_mismatch"
        return True, ""
    except Exception:
        return False, "main_audio_verification_failed"


async def run_publication(store, context, stages, *, diagnostics=None, episodes_dir=None,
                          post_publication=None):
    """Join acquisition, curation and generation into one atomic publication."""
    from src.evidence_store import EvidenceStore, EvidenceUnavailable
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    states = {}

    acquired = await stages.acquire(context, store, diagnostics)
    if (not isinstance(acquired, AcquisitionResult) or acquired.status not in ACQUISITION_STATUSES):
        states["discovery"] = ("unknown", None)
        return PublicationOutcome("failed", "invalid_acquisition_result", stage_states=states)
    reason = _safe_reason(acquired.reason, None)
    if acquired.status != "admitted":
        states["discovery"] = ({"source_not_ready": "unready", "failed": "unavailable",
                                "no_content": "valid_empty",
                                "not_admitted": "unready"}[acquired.status], reason)
        outcome = "no_content" if acquired.status == "no_content" else "failed"
        default = {"source_not_ready": "source_not_ready", "failed": "source_discovery_failed",
                   "no_content": None, "not_admitted": "source_not_admitted"}[acquired.status]
        return PublicationOutcome(outcome, reason or default, stage_states=states)
    versions = tuple(acquired.version_ids)
    if not versions or len(set(versions)) != len(versions):
        return PublicationOutcome("failed", "invalid_acquisition_result",
                                  stage_states={"admission": ("unknown", None)})
    evidence = EvidenceStore(store)
    try:
        for version in versions:
            evidence.read(version)
    except (EvidenceUnavailable, ValueError):
        return PublicationOutcome("failed", "admitted_evidence_unavailable",
                                  stage_states={"admission": ("unavailable", "integrity")})
    states["admission"] = ("healthy", None)

    curated = await stages.curate(context, store, versions)
    if not isinstance(curated, CurationResult) or curated.status not in CURATION_STATUSES:
        states["curation"] = ("unknown", None)
        return PublicationOutcome("failed", "invalid_curation_result", stage_states=states)
    if curated.status != "selected":
        states["curation"] = ({"no_content": "valid_empty", "failed": "unavailable",
                               "budget_limited": "partial"}[curated.status],
                              _safe_reason(curated.reason, curated.status))
        return PublicationOutcome(
            "no_content" if curated.status == "no_content" else "failed",
            _safe_reason(curated.reason, {"no_content": None, "failed": "curation_failed",
                                           "budget_limited": "budget_limited"}[curated.status]),
            stage_states=states)
    selected = tuple(curated.selected_version_ids)
    keys = tuple(curated.coverage_keys)
    if (not selected or not set(selected) <= set(versions) or len(set(selected)) != len(selected)
            or not keys or len(set(keys)) != len(keys)):
        states["curation"] = ("unknown", None)
        return PublicationOutcome("failed", "invalid_curation_result", stage_states=states)
    try:
        for key in keys:
            if store.coverage_owner(key) is not None:
                states["curation"] = ("unknown", "already_covered")
                return PublicationOutcome("failed", "already_covered", stage_states=states)
    except Exception:
        return PublicationOutcome("failed", "coverage_unavailable", stage_states=states)
    states["curation"] = ("healthy", None)

    number = next_episode_number(store, episodes_dir)
    episode_id = f"ep-{number}"
    generated = await stages.generate(context, store, GenerationRequest(
        episode_id, number, selected, keys))
    if (not isinstance(generated, GenerationResult) or generated.status not in GENERATION_STATUSES
            or type(generated.metadata) is not dict
            or _RESERVED_METADATA & set(generated.metadata)):
        states["generation"] = ("unknown", None)
        return PublicationOutcome("failed", "invalid_generation_result", stage_states=states)
    if generated.status != "ready":
        # A generation failure preserves admitted evidence and owns no source failure.
        states["generation"] = ("unavailable", _safe_reason(generated.reason, "generation_failed"))
        return PublicationOutcome("failed", _safe_reason(generated.reason, "generation_failed"),
                                  stage_states=states)
    states["generation"] = ("healthy", None)

    artifact_ids = [f"source-unit:{version}" for version in selected]
    audio = {"status": "unavailable", "artifact_id": None,
             "reason": _safe_reason(generated.reason, "audio_not_generated")}
    if generated.main_audio_artifact_id:
        valid, why = _verify_main_audio(store, episode_id, generated.main_audio_artifact_id)
        if valid:
            audio = {"status": "available", "artifact_id": generated.main_audio_artifact_id,
                     "reason": None}
            artifact_ids.append(generated.main_audio_artifact_id)
        else:
            audio["reason"] = why
    metadata = {
        "schema": EPISODE_SCHEMA, "id": episode_id, "episode_number": number,
        "run_id": context.run_id, "settings_revision": context.settings_revision,
        "timezone_id": context.timezone_id, "rule_sha256": context.rule_sha256,
        "window": context.public_window(), "article_version_ids": list(selected),
        "coverage_keys": list(keys), "audio": audio, **generated.metadata}
    try:
        encoded = _encode_metadata(metadata)
        event = OperationEvent.build(
            "publication", f"publication-{context.run_id}", "result",
            {"run_id": context.run_id, "episode_id": episode_id, "outcome": "committed",
             "evidence_digest": membership_digest(artifact_ids),
             "coverage_digest": membership_digest(keys),
             "episode_revision": hashlib.sha256(encoded.encode()).hexdigest(),
             "evidence_count": len(artifact_ids), "coverage_count": len(keys)},
            component="publisher")
        store.publish_episode_audited(episode_id, artifact_ids, keys, metadata, event)
    except Exception:
        # The transaction rolled back as one unit: no episode, joins, coverage or result.
        states["publication"] = ("unavailable", "publication_failed")
        return PublicationOutcome("failed", "publication_failed", stage_states=states)
    cleanup = None
    if post_publication is not None:
        try:
            post_publication()
            cleanup = "completed"
        except Exception:
            cleanup = "failed"
    return PublicationOutcome("completed", None, episode_id, audio["status"], audio["reason"],
                              states, cleanup)
