"""Frozen, synthetic TP37 publisher-transcript fixtures; no source is enabled."""

import asyncio
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


CASES = json.loads((Path(__file__).parent / "fixtures" / "tp37_cases.json").read_text())


def _encode(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


class Tp37TranscriptAcquisitionTests(unittest.TestCase):
    def transcript_rules(self):
        return {
            "revision": "tr-v1",
            "publisher": "media.example",
            "media_id": "talk-2026-01",
            "media_version": "v1",
            "language": "en",
            "max_segments": 50,
            "require_complete_speech": True,
            "require_visual_context_self_contained": True,
        }

    def transcript_registry(self, case_name="complete_timed_transcript"):
        from test_source_readiness import FIXTURE
        raw_bytes = _encode(CASES["cases"][case_name])
        expected_blocks = CASES["expected"][case_name]["expected_blocks"]
        expected_body = "\n".join(b["text"] for b in expected_blocks)
        fixture = deepcopy(FIXTURE)
        profile = fixture["profile"]
        profile["profile_id"] = "media-talk-transcript"
        profile["publisher_host"] = "media.example"
        profile["rights"]["publisher_host"] = "media.example"
        profile["source_kind"] = "publisher_transcript"
        profile["structural_rule_revision"] = "tr-v1"
        profile["connector"]["id"] = "controlled-http-transcript"
        profile["rights"]["connector_revision"] = profile["connector"]["revision"]
        profile["rights"]["evidence_sha256"] = hashlib.sha256(
            fixture["synthetic_rights_document"].encode()).hexdigest()
        profile["completeness"]["publisher_host"] = "media.example"
        profile["completeness"]["source_kind"] = "publisher_transcript"
        profile["completeness"]["unit_scope"] = "complete publisher transcript for talk-2026-01 v1"
        profile["completeness"]["required_members"] = ["transcript-1"]
        profile["completeness"]["raw_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        profile["completeness"]["body_sha256"] = hashlib.sha256(expected_body.encode()).hexdigest()
        profile["transcript_rules"] = self.transcript_rules()
        profile["date_rule_revision"] = "tr-date-v1"
        profile["date_rules"] = {
            "revision": "tr-date-v1",
            "publisher": "media.example",
            "media_id": "talk-2026-01",
            "media_version": "v1",
        }
        binding = fixture["current_binding"]
        binding["profile_id"] = "media-talk-transcript"
        binding["connector_id"] = "controlled-http-transcript"
        binding["structural_rule_revision"] = "tr-v1"
        observation = fixture["observation"]
        observation["publisher_host"] = "media.example"
        observation["source_kind"] = "publisher_transcript"
        observation["connector_id"] = "controlled-http-transcript"
        observation["unit_scope"] = profile["completeness"]["unit_scope"]
        observation["observed_members"] = ["transcript-1"]
        observation["raw_sha256"] = profile["completeness"]["raw_sha256"]
        observation["body_sha256"] = profile["completeness"]["body_sha256"]
        return {"schema_version": 1, "synthetic_test_only": True, "profiles": [{
            "profile": profile,
            "current_binding": binding,
            "fixture_observation": observation,
            "rights_document": fixture["synthetic_rights_document"],
            "fixture_raw_text": raw_bytes.decode("utf-8"),
            "fixture_body_text": expected_body,
        }]}

    def test_complete_timed_and_untimed_transcripts_match_independent_gold(self):
        from src.acquisition.transcript import inspect_transcript_unit
        for case_name, expected_timed in (
            ("complete_timed_transcript", "timed=true"),
            ("complete_untimed_transcript", "timed=false"),
        ):
            with self.subTest(case_name=case_name):
                result = inspect_transcript_unit(
                    _encode(CASES["cases"][case_name]), self.transcript_rules())
                self.assertEqual(result.reason, "complete")
                self.assertEqual(len(result.transcript_members), 1)
                self.assertIn(expected_timed, result.transcript_members[0].locator)
                actual = [
                    {
                        "block_id": b.block_id,
                        "kind": b.kind,
                        "text": b.text,
                        "locator": b.source_locator.details,
                        "relations": [[r.relation, r.target_block_id] for r in b.relations],
                    }
                    for b in result.blocks
                ]
                self.assertEqual(actual, CASES["expected"][case_name]["expected_blocks"])

    def test_transcript_rejects_transcription_fallback_show_notes_visual_gap_and_bad_cues(self):
        from src.acquisition.transcript import inspect_transcript_unit
        base = CASES["cases"]["complete_timed_transcript"]
        rules = self.transcript_rules()

        for field, expected_reason in (
            ("requires_source_transcription", "source_transcription_forbidden"),
            ("show_notes_only", "incomplete_transcript_rejected"),
            ("summary_only", "incomplete_transcript_rejected"),
            ("excerpt_only", "incomplete_transcript_rejected"),
            ("partial_captions", "incomplete_transcript_rejected"),
            ("missing_essential_visuals", "missing_essential_visual_context"),
        ):
            with self.subTest(field=field):
                bad = deepcopy(base)
                bad[field] = True
                self.assertEqual(inspect_transcript_unit(_encode(bad), rules).reason,
                                 expected_reason)

        no_transcript = deepcopy(base)
        no_transcript["transcript_available"] = False
        self.assertEqual(inspect_transcript_unit(_encode(no_transcript), rules).reason,
                         "source_transcription_forbidden")

        unverified_visual = deepcopy(base)
        unverified_visual["visual_context_complete"] = False
        self.assertEqual(inspect_transcript_unit(_encode(unverified_visual), rules).reason,
                         "missing_essential_visual_context")

        bad_cue_order = deepcopy(base)
        bad_cue_order["segments"][1]["cue_start"] = "00:00:10.000"
        self.assertEqual(inspect_transcript_unit(_encode(bad_cue_order), rules).reason,
                         "invalid_transcript_timing")

        invented_cue = deepcopy(CASES["cases"]["complete_untimed_transcript"])
        invented_cue["segments"][0]["cue_start"] = "00:00:00.000"
        self.assertEqual(inspect_transcript_unit(_encode(invented_cue), rules).reason,
                         "invented_or_inconsistent_timing")

        bad_prov = deepcopy(base)
        bad_prov["generation_provenance"] = "guessed"
        self.assertEqual(inspect_transcript_unit(_encode(bad_prov), rules).reason,
                         "unverified_transcript_provenance")

        for field, bad_val in (("generation_provenance", ["human"]),
                               ("translation_provenance", {"a": 1})):
            with self.subTest(field=field, bad_val=bad_val):
                unhashable = deepcopy(base)
                unhashable[field] = bad_val
                self.assertEqual(inspect_transcript_unit(_encode(unhashable), rules).reason,
                                 "unverified_transcript_provenance")

    def test_transcript_date_uses_original_media_release_and_never_substitutes(self):
        from src.acquisition.publication import assess_transcript_publication
        from src.run_coordinator import capture_zone_rules, frozen_window
        zones = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime.fromisoformat("2026-10-08T10:00:00+00:00"), zones)
        date_rules = {
            "revision": "tr-date-v1", "publisher": "media.example",
            "media_id": "talk-2026-01", "media_version": "v1",
        }

        good = assess_transcript_publication(
            _encode(CASES["cases"]["complete_timed_transcript"]),
            CASES["transcript_source_url"], date_rules, window, zones)
        self.assertTrue(good.eligible, good.reason)
        event_types = [e.event_type for e in good.provenance.events]
        self.assertEqual(event_types, ["original_media_release", "transcript_publication", "revision"])
        self.assertEqual(good.provenance.events[0].raw_value, "2026-10-06")
        self.assertEqual(good.provenance.events[1].raw_value, "2026-10-07")

        old_media = assess_transcript_publication(
            _encode(CASES["cases"]["old_media_new_transcript"]),
            CASES["transcript_source_url"], date_rules, window, zones)
        self.assertFalse(old_media.eligible)
        self.assertEqual(old_media.reason, "outside_window")

        recording_only = assess_transcript_publication(
            _encode(CASES["cases"]["recording_date_only_no_release"]),
            CASES["transcript_source_url"], date_rules, window, zones)
        self.assertFalse(recording_only.eligible)
        self.assertEqual(recording_only.reason, "unknown_publication")

        conflicting = assess_transcript_publication(
            _encode(CASES["cases"]["conflicting_media_release"]),
            CASES["transcript_source_url"], date_rules, window, zones)
        self.assertFalse(conflicting.eligible)
        self.assertEqual(conflicting.reason, "conflicting_publication")

        wrong_pub_payload = deepcopy(CASES["cases"]["complete_timed_transcript"])
        wrong_pub_payload["publisher"] = "other.example"
        wrong_pub = assess_transcript_publication(
            _encode(wrong_pub_payload),
            CASES["transcript_source_url"], date_rules, window, zones)
        self.assertFalse(wrong_pub.eligible)
        self.assertEqual(wrong_pub.reason, "wrong_media_identity")

    def test_synthetic_transcript_admission_hostile_quote_and_tamper_rejection(self):
        from src.acquisition.http import FetchResult
        from src.evidence_contracts import build_source_unit
        from src.evidence_store import EvidenceStore
        from src.ingestion import admit_assessed_candidate, fetch_and_assess_candidate
        from src.run_coordinator import capture_zone_rules, frozen_window
        from src.state_store import StateStore
        zones = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime.fromisoformat("2026-10-08T10:00:00+00:00"), zones)

        for case_name, article_id in (
            ("complete_timed_transcript", "tr-timed-1"),
            ("complete_untimed_transcript", "tr-untimed-1"),
        ):
            with self.subTest(case_name=case_name):
                reg = self.transcript_registry(case_name)
                raw_bytes = _encode(CASES["cases"][case_name])
                fetched = FetchResult(
                    "fetched", raw_bytes, hashlib.sha256(raw_bytes).hexdigest(),
                    CASES["transcript_source_url"], 200, {"content-type": "application/json"},
                    "controlled-http-transcript", "connector-2", "profile-3", "utf-8", "203.0.113.10")
                with ExitStack() as stack:
                    stack.enter_context(patch("src.ingestion.fetch_candidate", return_value=fetched))
                    stack.enter_context(patch("src.ingestion._load_registry", return_value=reg))
                    stack.enter_context(patch("src.acquisition.readiness._load_registry", return_value=reg))
                    cand = asyncio.run(fetch_and_assess_candidate(
                        CASES["transcript_source_url"], "media-talk-transcript", window, zones))
                    self.assertEqual(cand.reason, "validated")
                    with tempfile.TemporaryDirectory(prefix="tp37-tr-") as folder:
                        with StateStore.create(Path(folder) / "retained") as state:
                            store = EvidenceStore(state)
                            saved = admit_assessed_candidate(
                                cand, "media-talk-transcript", article_id, window, zones, store)
                            self.assertTrue(saved.admitted, saved.reason)
                            unit = store.read(saved.version_id)
                            actual_raw, member_bytes = store.representations(saved.version_id)
                            with self.assertRaisesRegex(ValueError, "member representation digest mismatch"):
                                store.save(unit, actual_raw, (b"tampered",))
                            bad_event = replace(unit.publication.events[0],
                                                source_location="transcript:forged:original_media_release")
                            forged = build_source_unit(
                                unit.article_id, unit.source_kind, unit.unit_scope,
                                replace(unit.publication, events=(bad_event, *unit.publication.events[1:])),
                                unit.acquisition, unit.completion, unit.blocks)
                            with self.assertRaisesRegex(ValueError, "structural_validation_failed"):
                                store.save(forged, actual_raw, member_bytes)

    def test_transcript_profile_denies_unbound_rights_wrong_connector_and_missing_date_rev(self):
        from src.acquisition.readiness import authorize_fetch
        self.assertEqual(authorize_fetch("media-talk-transcript", "media.example").reason,
                         "unregistered_profile")
        registry = self.transcript_registry()
        with tempfile.TemporaryDirectory(prefix="tp37-auth-") as folder:
            path = Path(folder) / "profiles.json"
            path.write_text(json.dumps(registry))
            with patch("src.acquisition.readiness._REGISTRY_PATH", path):
                self.assertTrue(authorize_fetch("media-talk-transcript", "media.example").ready)
                registry["profiles"][0]["rights_document"] = "unverified"
                path.write_text(json.dumps(registry))
                self.assertEqual(authorize_fetch("media-talk-transcript", "media.example").reason,
                                 "bound_evidence_mismatch")
                registry = self.transcript_registry()
                registry["profiles"][0]["profile"]["connector"]["id"] = "controlled-http-html"
                registry["profiles"][0]["current_binding"]["connector_id"] = "controlled-http-html"
                registry["profiles"][0]["fixture_observation"]["connector_id"] = "controlled-http-html"
                path.write_text(json.dumps(registry))
                self.assertEqual(authorize_fetch("media-talk-transcript", "media.example").reason,
                                 "unsupported_transport")
                registry = self.transcript_registry()
                registry["profiles"][0]["profile"].pop("date_rule_revision")
                registry["profiles"][0]["profile"]["date_rules"].pop("revision")
                path.write_text(json.dumps(registry))
                self.assertEqual(authorize_fetch("media-talk-transcript", "media.example").reason,
                                 "unreviewed_rules")
                registry = self.transcript_registry()
                registry["profiles"][0]["profile"]["transcript_rules"]["publisher"] = "other.example"
                path.write_text(json.dumps(registry))
                self.assertEqual(authorize_fetch("media-talk-transcript", "media.example").reason,
                                 "unreviewed_rules")

    def test_admit_source_unit_rejects_bad_transport_and_conflicting_releases(self):
        from src.acquisition.http import FetchResult
        from src.acquisition.readiness import admit_source_unit
        from src.acquisition.transcript import validate_source_structure
        from src.evidence_contracts import build_source_unit
        from src.ingestion import fetch_and_assess_candidate
        from src.acquisition.types import prepare_complete_unit
        from src.run_coordinator import capture_zone_rules, frozen_window
        zones = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime.fromisoformat("2026-10-08T10:00:00+00:00"), zones)

        reg = self.transcript_registry("complete_timed_transcript")
        raw_bytes = _encode(CASES["cases"]["complete_timed_transcript"])
        fetched = FetchResult(
            "fetched", raw_bytes, hashlib.sha256(raw_bytes).hexdigest(),
            CASES["transcript_source_url"], 200, {"content-type": "application/json"},
            "controlled-http-transcript", "connector-2", "profile-3", "utf-8", "203.0.113.10")
        with ExitStack() as stack:
            stack.enter_context(patch("src.ingestion.fetch_candidate", return_value=fetched))
            stack.enter_context(patch("src.ingestion._load_registry", return_value=reg))
            stack.enter_context(patch("src.acquisition.readiness._load_registry", return_value=reg))
            cand = asyncio.run(fetch_and_assess_candidate(
                CASES["transcript_source_url"], "media-talk-transcript", window, zones))
            prepared = prepare_complete_unit(cand, "media-talk-transcript", "tr-check", window, zones)
            self.assertTrue(prepared.ready, prepared.reason)

        # Finding #1 / Item 06: admit_source_unit must reject wrong connector or non-controlled_http mode
        bad_reg = deepcopy(reg)
        bad_reg["profiles"][0]["profile"]["connector"]["id"] = "custom-stt-connector"
        bad_reg["profiles"][0]["current_binding"]["connector_id"] = "custom-stt-connector"
        bad_reg["profiles"][0]["fixture_observation"]["connector_id"] = "custom-stt-connector"
        bad_unit = build_source_unit(
            prepared.unit.article_id, prepared.unit.source_kind, prepared.unit.unit_scope,
            prepared.unit.publication,
            replace(prepared.unit.acquisition, mode="speech_to_text", client="custom-stt-connector"),
            prepared.unit.completion, prepared.unit.blocks)
        with patch("src.acquisition.readiness._load_registry", return_value=bad_reg):
            decision = admit_source_unit(bad_unit, prepared.raw_representation, prepared.members)
        self.assertFalse(decision.admitted)
        self.assertEqual(decision.reason, "unsupported_transport")

        # Finding #3 / Item 07: validate_source_structure must reject conflicting_media_releases
        conflict_payload = deepcopy(CASES["cases"]["complete_timed_transcript"])
        conflict_payload["conflicting_media_releases"] = ["2026-10-05", "2026-10-07"]
        conflict_raw = _encode(conflict_payload)
        res = validate_source_structure(
            reg["profiles"][0]["profile"], prepared.unit, conflict_raw, prepared.members)
        self.assertEqual(res["decision"], "date_mismatch")

        # Finding #4: validate_source_structure rejects mismatched rules["publisher"]
        mismatched_profile = deepcopy(reg["profiles"][0]["profile"])
        mismatched_profile["transcript_rules"]["publisher"] = "other.example"
        res2 = validate_source_structure(
            mismatched_profile, prepared.unit, prepared.raw_representation, prepared.members)
        self.assertEqual(res2["decision"], "unreviewed_rules")


if __name__ == "__main__":
    unittest.main()
