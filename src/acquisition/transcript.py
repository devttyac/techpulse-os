"""TP37 publisher-complete transcript inspection and admission recheck.

Admits only an already-existing, complete publisher-provided transcript bound
to its media identity, version, language, and generation/translation provenance
(or explicit unknowns). Preserves actual speakers and cue times when present
and leaves absent timing absent. Never downloads source media, runs speech-to-
text, reconstructs visuals, or substitutes show notes/summaries/excerpts.
"""

from dataclasses import dataclass
import hashlib
import json
import re

from src.evidence_contracts import BlockRelation, SourceBlock, SourceLocator, SourceMember


MAX_RAW_BYTES = 2_000_000
MAX_SEGMENTS = 2_000
_CUE_TIME = re.compile(r"^\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?\Z", re.ASCII)
_ALLOWED_GENERATION = frozenset({"human", "publisher_asr_reviewed", "publisher_asr_unreviewed", "unknown"})
_ALLOWED_TRANSLATION = frozenset({"original", "human_translated", "machine_translated", "unknown"})


@dataclass(frozen=True)
class TranscriptUnitResult:
    reason: str
    media_id: str = ""
    blocks: tuple[SourceBlock, ...] = ()
    transcript_members: tuple[SourceMember, ...] = ()
    member_bytes: tuple[bytes, ...] = ()
    source_structure_ref: str = ""


def _nonempty(value) -> bool:
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def _cue_seconds(stamp: str) -> float:
    hh, mm, ss = stamp.split(":")
    return int(hh) * 3600 + int(mm) * 60 + float(ss)


def _valid_cue(stamp) -> bool:
    if not _nonempty(stamp) or not _CUE_TIME.fullmatch(stamp):
        return False
    hh, mm, ss = stamp.split(":")
    return int(mm) < 60 and float(ss) < 60.0


def _valid_rules(rules) -> bool:
    required = {
        "revision", "publisher", "media_id", "media_version", "language",
        "max_segments", "require_complete_speech", "require_visual_context_self_contained",
    }
    if type(rules) is not dict or set(rules) != required:
        return False
    if any(not _nonempty(rules[k])
           for k in ("revision", "publisher", "media_id", "media_version", "language")):
        return False
    if (type(rules["max_segments"]) is not int
            or not 1 <= rules["max_segments"] <= MAX_SEGMENTS
            or rules["require_complete_speech"] is not True
            or rules["require_visual_context_self_contained"] is not True):
        return False
    return True


def inspect_transcript_unit(raw_representation: bytes, rules) -> TranscriptUnitResult:
    """Validate a publisher-provided transcript payload against fixed profile rules."""
    if not _valid_rules(rules):
        return TranscriptUnitResult("unreviewed_rules")
    if type(raw_representation) is not bytes or not raw_representation:
        return TranscriptUnitResult("invalid_transcript_payload")
    if len(raw_representation) > MAX_RAW_BYTES:
        return TranscriptUnitResult("oversize_transcript_unit")
    try:
        payload = json.loads(raw_representation.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return TranscriptUnitResult("invalid_transcript_payload")
    if type(payload) is not dict:
        return TranscriptUnitResult("invalid_transcript_payload")

    # Fail closed on non-transcript or incomplete/untranscribed/visual-dependent inputs
    if payload.get("requires_source_transcription") is True or payload.get("transcript_available") is False:
        return TranscriptUnitResult("source_transcription_forbidden")
    if (payload.get("show_notes_only") is True
            or payload.get("summary_only") is True
            or payload.get("excerpt_only") is True
            or payload.get("partial_captions") is True
            or payload.get("truncated") is True
            or payload.get("api_limited") is True):
        return TranscriptUnitResult("incomplete_transcript_rejected")
    if (payload.get("missing_essential_visuals") is True
            or payload.get("visual_context_complete") is not True):
        return TranscriptUnitResult("missing_essential_visual_context")
    if payload.get("speech_coverage_complete") is not True:
        return TranscriptUnitResult("incomplete_transcript_rejected")

    if (payload.get("publisher") != rules["publisher"]
            or payload.get("media_id") != rules["media_id"]
            or payload.get("media_version") != rules["media_version"]
            or payload.get("language") != rules["language"]):
        return TranscriptUnitResult("wrong_media_identity")

    gen_prov = payload.get("generation_provenance")
    trans_prov = payload.get("translation_provenance")
    if (type(gen_prov) is not str or gen_prov not in _ALLOWED_GENERATION
            or type(trans_prov) is not str or trans_prov not in _ALLOWED_TRANSLATION):
        return TranscriptUnitResult("unverified_transcript_provenance")

    timing_present = payload.get("timing_present")
    if type(timing_present) is not bool:
        return TranscriptUnitResult("invalid_transcript_payload")

    segments = payload.get("segments")
    if type(segments) is not list or not segments or len(segments) > rules["max_segments"]:
        return TranscriptUnitResult("incomplete_transcript_rejected")

    blocks = []
    last_end = -1.0
    last_claim_id = None
    for idx, seg in enumerate(segments, 1):
        if type(seg) is not dict:
            return TranscriptUnitResult("invalid_transcript_segment")
        text = seg.get("text")
        if not _nonempty(text):
            return TranscriptUnitResult("invalid_transcript_segment")
        kind_tag = seg.get("kind", "speech")
        if kind_tag not in ("speech", "visual_description", "qualification"):
            return TranscriptUnitResult("invalid_transcript_segment")
        speaker = seg.get("speaker")
        if speaker is not None and not _nonempty(speaker):
            return TranscriptUnitResult("invalid_transcript_segment")
        cue_start = seg.get("cue_start")
        cue_end = seg.get("cue_end")

        locator_details = {}
        if speaker is not None:
            locator_details["speaker"] = speaker.strip()

        if timing_present:
            if not (_valid_cue(cue_start) and _valid_cue(cue_end)):
                return TranscriptUnitResult("invalid_transcript_timing")
            start_s = _cue_seconds(cue_start)
            end_s = _cue_seconds(cue_end)
            if end_s < start_s or start_s < last_end:
                return TranscriptUnitResult("invalid_transcript_timing")
            last_end = end_s
            locator_details["cue_start"] = cue_start
            locator_details["cue_end"] = cue_end
        else:
            if cue_start is not None or cue_end is not None:
                return TranscriptUnitResult("invented_or_inconsistent_timing")

        block_id = f"tr-b{idx}"
        rendered = f"{speaker.strip()}: {text.strip()}" if speaker is not None else text.strip()
        if kind_tag == "qualification":
            if last_claim_id is None:
                return TranscriptUnitResult("unresolved_qualification")
            blocks.append(SourceBlock(
                block_id, "qualification", rendered,
                SourceLocator("transcript", locator_details),
                None,
                (BlockRelation("qualifies", last_claim_id),),
            ))
        else:
            block_kind = "transcript_cue" if timing_present else "paragraph"
            blocks.append(SourceBlock(
                block_id, block_kind, rendered,
                SourceLocator("transcript", locator_details),
            ))
            last_claim_id = block_id

    canonical_segments = json.dumps(segments, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")
    member = SourceMember(
        "transcript-1", "file",
        f"media:{rules['media_id']}:ver={rules['media_version']}:lang={rules['language']}:"
        f"gen={gen_prov}:trans={trans_prov}:timed={str(timing_present).lower()}",
        hashlib.sha256(canonical_segments).hexdigest(),
    )
    return TranscriptUnitResult(
        "complete",
        rules["media_id"],
        tuple(blocks),
        (member,),
        (canonical_segments,),
        f"transcript:{rules['media_id']}@{rules['media_version']}:lang={rules['language']}:rules:{rules['revision']}",
    )


def validate_source_structure(profile, unit, raw_representation, members):
    """Reparse retained transcript payload and compare every block, member, and media release date."""
    rules = profile.get("transcript_rules") if type(profile) is dict else None
    if (not _valid_rules(rules)
            or rules["revision"] != profile.get("structural_rule_revision")
            or rules["publisher"] != profile.get("publisher_host")):
        return {"decision": "unreviewed_rules"}
    try:
        headers = json.loads(unit.acquisition.safe_header_evidence)
    except (TypeError, ValueError):
        return {"decision": "invalid_headers"}
    if (type(headers) is not dict or type(headers.get("content-type")) is not str
            or headers["content-type"].lower().split(";", 1)[0].strip() != "application/json"):
        return {"decision": "invalid_headers"}
    checked = inspect_transcript_unit(raw_representation, rules)
    if (checked.reason != "complete" or unit.blocks != checked.blocks
            or tuple(members) != checked.member_bytes
            or tuple(unit.acquisition.members) != checked.transcript_members):
        return {"decision": "incomplete"}
    date_rules = profile.get("date_rules")
    date_rule_rev = profile.get("date_rule_revision")
    if (type(date_rules) is not dict
            or not _nonempty(date_rule_rev)
            or date_rules.get("revision") != date_rule_rev
            or date_rules.get("publisher") != profile.get("publisher_host")
            or date_rules.get("media_id") != rules["media_id"]
            or date_rules.get("media_version") != rules["media_version"]):
        return {"decision": "unreviewed_rules"}
    payload = json.loads(raw_representation.decode("utf-8"))
    conflicts = payload.get("conflicting_media_releases")
    if conflicts is not None:
        if type(conflicts) is not list or any(not _nonempty(v) for v in conflicts) or len(conflicts) >= 2:
            return {"decision": "date_mismatch"}
    release_val = payload.get("original_media_release")
    expected_loc = f"transcript:{rules['media_id']}@{rules['media_version']}:original_media_release"
    event = next((e for e in unit.publication.events
                  if e.event_type == "original_media_release"), None)
    if (not _nonempty(release_val) or event is None or event.status != "known"
            or event.owner != profile["publisher_host"]
            or event.raw_value != release_val.strip()
            or event.source_location != expected_loc):
        return {"decision": "date_mismatch"}
    body = "\n".join(block.text for block in checked.blocks).encode("utf-8")
    return {
        "decision": "complete",
        "rule_revision": rules["revision"],
        "source_structure_ref": checked.source_structure_ref,
        "source_url": unit.publication.source_url,
        "unit_scope": unit.unit_scope,
        "raw_sha256": hashlib.sha256(raw_representation).hexdigest(),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "member_ids": [m.member_id for m in checked.transcript_members],
        "member_sha256s": [hashlib.sha256(b).hexdigest() for b in checked.member_bytes],
        "checks": ["identity", "media_identity", "speech_coverage", "visual_context", "structure"],
    }
