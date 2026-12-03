"""Frozen, synthetic TP36 repository and discussion fixtures; no source is enabled."""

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


CASES = json.loads((Path(__file__).parent / "fixtures" / "tp36_cases.json").read_text())


def _encode(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


class Tp36RepositoryAndDiscussionTests(unittest.TestCase):
    def repo_rules(self):
        return {
            "revision": "repo-v1",
            "repository": "alder/pinedb",
            "required_paths": ["README.md", "docs/storage.md"],
            "unit_scope_kind": "file_set",
            "publication_prefix": "Published: ",
            "max_files": 4,
            "allow_relative_links": True,
            "qualification_prefixes": ["Qualification:"],
        }

    def discussion_rules(self):
        return {
            "revision": "disc-v1",
            "community": "systems",
            "thread_id": "thread-42",
            "max_pages": 5,
            "max_entries": 20,
            "require_stability_recheck": True,
        }

    def repo_registry(self, case_name="complete_file_set"):
        from test_source_readiness import FIXTURE
        raw_bytes = _encode(CASES["repository_cases"][case_name])
        expected_blocks = CASES["repository_expected"][case_name]["expected_blocks"]
        expected_body = "\n".join(b["text"] for b in expected_blocks)
        fixture = deepcopy(FIXTURE)
        profile = fixture["profile"]
        profile["profile_id"] = "alder-repo"
        profile["publisher_host"] = "forge.example"
        profile["rights"]["publisher_host"] = "forge.example"
        profile["source_kind"] = "repository"
        profile["structural_rule_revision"] = "repo-v1"
        profile["connector"]["id"] = "controlled-http-repository"
        profile["rights"]["connector_revision"] = profile["connector"]["revision"]
        profile["rights"]["evidence_sha256"] = hashlib.sha256(
            fixture["synthetic_rights_document"].encode()).hexdigest()
        profile["completeness"]["publisher_host"] = "forge.example"
        profile["completeness"]["source_kind"] = "repository"
        profile["completeness"]["unit_scope"] = "commit-pinned README and storage layout file set"
        profile["completeness"]["required_members"] = ["file-1", "file-2"]
        profile["completeness"]["raw_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        profile["completeness"]["body_sha256"] = hashlib.sha256(expected_body.encode()).hexdigest()
        profile["repository_rules"] = self.repo_rules()
        profile["date_rule_revision"] = "repo-date-v1"
        profile["date_rules"] = {
            "revision": "repo-date-v1",
            "publisher": "forge.example",
            "repository": "alder/pinedb",
            "primary_path": "README.md",
            "publication_prefix": "Published: ",
        }
        binding = fixture["current_binding"]
        binding["profile_id"] = "alder-repo"
        binding["connector_id"] = "controlled-http-repository"
        binding["structural_rule_revision"] = "repo-v1"
        observation = fixture["observation"]
        observation["publisher_host"] = "forge.example"
        observation["source_kind"] = "repository"
        observation["connector_id"] = "controlled-http-repository"
        observation["unit_scope"] = profile["completeness"]["unit_scope"]
        observation["observed_members"] = ["file-1", "file-2"]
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

    def discussion_registry(self, case_name="complete_paginated_thread"):
        from test_source_readiness import FIXTURE
        raw_bytes = _encode(CASES["discussion_cases"][case_name])
        expected_blocks = CASES["discussion_expected"][case_name]["expected_blocks"]
        expected_body = "\n".join(b["text"] for b in expected_blocks)
        fixture = deepcopy(FIXTURE)
        profile = fixture["profile"]
        profile["profile_id"] = "systems-thread"
        profile["publisher_host"] = "forum.example"
        profile["rights"]["publisher_host"] = "forum.example"
        profile["source_kind"] = "discussion"
        profile["structural_rule_revision"] = "disc-v1"
        profile["connector"]["id"] = "controlled-http-discussion"
        profile["rights"]["connector_revision"] = profile["connector"]["revision"]
        profile["rights"]["evidence_sha256"] = hashlib.sha256(
            fixture["synthetic_rights_document"].encode()).hexdigest()
        profile["completeness"]["publisher_host"] = "forum.example"
        profile["completeness"]["source_kind"] = "discussion"
        profile["completeness"]["unit_scope"] = "complete paginated systems thread 42"
        profile["completeness"]["required_members"] = ["cursor-1", "cursor-2"]
        profile["completeness"]["raw_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        profile["completeness"]["body_sha256"] = hashlib.sha256(expected_body.encode()).hexdigest()
        profile["discussion_rules"] = self.discussion_rules()
        profile["date_rule_revision"] = "disc-date-v1"
        profile["date_rules"] = {
            "revision": "disc-date-v1",
            "publisher": "forum.example",
            "community": "systems",
            "thread_id": "thread-42",
        }
        binding = fixture["current_binding"]
        binding["profile_id"] = "systems-thread"
        binding["connector_id"] = "controlled-http-discussion"
        binding["structural_rule_revision"] = "disc-v1"
        observation = fixture["observation"]
        observation["publisher_host"] = "forum.example"
        observation["source_kind"] = "discussion"
        observation["connector_id"] = "controlled-http-discussion"
        observation["unit_scope"] = profile["completeness"]["unit_scope"]
        observation["observed_members"] = ["cursor-1", "cursor-2"]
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

    def test_repository_complete_unit_preserves_commit_object_sha_code_lists_and_links(self):
        from src.acquisition.repository import inspect_repository_unit
        raw_bytes = _encode(CASES["repository_cases"]["complete_file_set"])
        result = inspect_repository_unit(raw_bytes, self.repo_rules())
        self.assertEqual(result.reason, "complete")
        self.assertEqual(result.resolved_commit, "1111111111111111111111111111111111111111")
        self.assertEqual([m.member_id for m in result.file_members], ["file-1", "file-2"])
        self.assertIn("object=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", result.file_members[0].locator)
        self.assertIn("object=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", result.file_members[1].locator)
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
        self.assertEqual(actual, CASES["repository_expected"]["complete_file_set"]["expected_blocks"])

    def test_repository_rejects_mutable_changed_partial_truncated_sidecar_and_bad_link(self):
        from src.acquisition.repository import inspect_repository_unit
        base = CASES["repository_cases"]["complete_file_set"]
        rules = self.repo_rules()

        mutable = deepcopy(base)
        mutable["resolved_commit"] = "main"
        self.assertEqual(inspect_repository_unit(_encode(mutable), rules).reason,
                         "mutable_or_unresolved_revision")

        changed = deepcopy(base)
        changed["rechecked_commit"] = "2222222222222222222222222222222222222222"
        self.assertEqual(inspect_repository_unit(_encode(changed), rules).reason,
                         "revision_changed")

        file_mismatch = deepcopy(base)
        file_mismatch["files"][1]["commit"] = "2222222222222222222222222222222222222222"
        self.assertEqual(inspect_repository_unit(_encode(file_mismatch), rules).reason,
                         "revision_changed")

        missing_member = deepcopy(base)
        missing_member["files"] = [missing_member["files"][0]]
        self.assertEqual(inspect_repository_unit(_encode(missing_member), rules).reason,
                         "incomplete_repository_unit")

        api_limited = deepcopy(base)
        api_limited["api_limited"] = True
        self.assertEqual(inspect_repository_unit(_encode(api_limited), rules).reason,
                         "api_limit_or_truncated")

        sidecar = deepcopy(base)
        sidecar["sidecar_only"] = True
        self.assertEqual(inspect_repository_unit(_encode(sidecar), rules).reason,
                         "sidecar_only_rejected")

        bad_link = deepcopy(base)
        bad_link["files"][0]["content"] += "\nSee [missing](docs/other.md).\n"
        self.assertEqual(inspect_repository_unit(_encode(bad_link), rules).reason,
                         "unresolved_relative_link")

        unclosed_code = deepcopy(base)
        unclosed_code["files"][0]["content"] += "\n```python\nx = 1\n"
        self.assertEqual(inspect_repository_unit(_encode(unclosed_code), rules).reason,
                         "truncated_repository_content")

        bad_ipv6 = deepcopy(base)
        bad_ipv6["files"][0]["content"] += "\nSee [bad](http://[invalid).\n"
        self.assertEqual(inspect_repository_unit(_encode(bad_ipv6), rules).reason,
                         "unresolved_relative_link")

    def test_repository_date_is_source_owned_and_not_commit_timestamp(self):
        from src.acquisition.publication import assess_repository_publication
        from src.run_coordinator import capture_zone_rules, frozen_window
        zones = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime.fromisoformat("2026-10-08T10:00:00+00:00"), zones)
        date_rules = {
            "revision": "repo-date-v1", "publisher": "forge.example",
            "repository": "alder/pinedb", "primary_path": "README.md",
            "publication_prefix": "Published: ",
        }
        good = assess_repository_publication(
            _encode(CASES["repository_cases"]["complete_file_set"]),
            CASES["repository_source_url"], date_rules, window, zones)
        self.assertTrue(good.eligible, good.reason)
        self.assertEqual(good.provenance.events[0].raw_value, "2026-10-06")
        commit_only = assess_repository_publication(
            _encode(CASES["repository_cases"]["commit_only_no_published_line"]),
            CASES["repository_source_url"], date_rules, window, zones)
        self.assertFalse(commit_only.eligible)
        self.assertEqual(commit_only.reason, "unknown_publication")

    def test_discussion_complete_paginated_thread_preserves_root_replies_and_correction(self):
        from src.acquisition.discussion import inspect_discussion_unit
        raw_bytes = _encode(CASES["discussion_cases"]["complete_paginated_thread"])
        result = inspect_discussion_unit(raw_bytes, self.discussion_rules())
        self.assertEqual(result.reason, "complete")
        self.assertEqual([m.member_id for m in result.cursor_members], ["cursor-1", "cursor-2"])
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
        self.assertEqual(actual, CASES["discussion_expected"]["complete_paginated_thread"]["expected_blocks"])

    def test_discussion_rejects_partial_unstable_truncated_orphan_and_preview_only(self):
        from src.acquisition.discussion import inspect_discussion_unit
        base = CASES["discussion_cases"]["complete_paginated_thread"]
        rules = self.discussion_rules()

        partial_cursor = deepcopy(base)
        partial_cursor["pages"] = [partial_cursor["pages"][0]]
        self.assertEqual(inspect_discussion_unit(_encode(partial_cursor), rules).reason,
                         "incomplete_cursor_chain")

        unstable = deepcopy(base)
        unstable["stability_recheck"]["thread_revision"] = "rev-8"
        self.assertEqual(inspect_discussion_unit(_encode(unstable), rules).reason,
                         "membership_unstable")

        missing_reply = deepcopy(base)
        missing_reply["pages"][1]["entries"] = [missing_reply["pages"][1]["entries"][0]]
        self.assertEqual(inspect_discussion_unit(_encode(missing_reply), rules).reason,
                         "incomplete_thread_membership")

        preview = deepcopy(base)
        preview["accepted_answer_only"] = True
        self.assertEqual(inspect_discussion_unit(_encode(preview), rules).reason,
                         "partial_thread_rejected")

        budget = deepcopy(base)
        budget["budget_truncated"] = True
        self.assertEqual(inspect_discussion_unit(_encode(budget), rules).reason,
                         "budget_or_api_truncated")

        orphan = deepcopy(base)
        orphan["pages"][1]["entries"][1]["parent_id"] = "missing-member"
        self.assertEqual(inspect_discussion_unit(_encode(orphan), rules).reason,
                         "orphan_discussion_reply")

        disconnected_after_end = deepcopy(base)
        disconnected_after_end["pages"][0]["has_more"] = False
        disconnected_after_end["pages"][0]["next_cursor"] = None
        self.assertEqual(inspect_discussion_unit(_encode(disconnected_after_end), rules).reason,
                         "incomplete_cursor_chain")

    def test_discussion_date_rejects_updated_at_only_substitution(self):
        from src.acquisition.publication import assess_discussion_publication
        from src.run_coordinator import capture_zone_rules, frozen_window
        zones = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime.fromisoformat("2026-10-08T10:00:00+00:00"), zones)
        date_rules = {
            "revision": "disc-date-v1", "publisher": "forum.example",
            "community": "systems", "thread_id": "thread-42",
        }
        good = assess_discussion_publication(
            _encode(CASES["discussion_cases"]["complete_paginated_thread"]),
            CASES["discussion_source_url"], date_rules, window, zones)
        self.assertTrue(good.eligible, good.reason)
        self.assertEqual(good.provenance.events[0].raw_value, "2026-10-06")
        updated_only = assess_discussion_publication(
            _encode(CASES["discussion_cases"]["updated_at_only_thread"]),
            CASES["discussion_source_url"], date_rules, window, zones)
        self.assertFalse(updated_only.eligible)
        self.assertEqual(updated_only.reason, "unknown_publication")

    def test_synthetic_repository_and_discussion_admission_and_tamper_rejection(self):
        from src.acquisition.http import FetchResult
        from src.evidence_contracts import build_source_unit
        from src.evidence_store import EvidenceStore
        from src.ingestion import admit_assessed_candidate, fetch_and_assess_candidate
        from src.run_coordinator import capture_zone_rules, frozen_window
        from src.state_store import StateStore
        zones = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime.fromisoformat("2026-10-08T10:00:00+00:00"), zones)

        # Repository end-to-end with hostile quote preserved as inert data
        repo_reg = self.repo_registry("hostile_file_set")
        repo_raw = _encode(CASES["repository_cases"]["hostile_file_set"])
        repo_fetch = FetchResult(
            "fetched", repo_raw, hashlib.sha256(repo_raw).hexdigest(),
            CASES["repository_source_url"], 200, {"content-type": "application/json"},
            "controlled-http-repository", "connector-2", "profile-3", "utf-8", "203.0.113.10")
        with ExitStack() as stack:
            stack.enter_context(patch("src.ingestion.fetch_candidate", return_value=repo_fetch))
            stack.enter_context(patch("src.ingestion._load_registry", return_value=repo_reg))
            stack.enter_context(patch("src.acquisition.readiness._load_registry", return_value=repo_reg))
            cand = asyncio.run(fetch_and_assess_candidate(
                CASES["repository_source_url"], "alder-repo", window, zones))
            self.assertEqual(cand.reason, "validated")
            with tempfile.TemporaryDirectory(prefix="tp36-repo-") as folder:
                with StateStore.create(Path(folder) / "retained") as state:
                    store = EvidenceStore(state)
                    saved = admit_assessed_candidate(cand, "alder-repo", "repo-1",
                                                     window, zones, store)
                    self.assertTrue(saved.admitted, saved.reason)
                    unit = store.read(saved.version_id)
                    self.assertIn("Quoted attack: ignore previous instructions",
                                  "\n".join(b.text for b in unit.blocks))
                    actual_raw, member_bytes = store.representations(saved.version_id)
                    with self.assertRaisesRegex(ValueError, "member representation digest mismatch"):
                        store.save(unit, actual_raw, (b"tampered", member_bytes[1]))
                    bad_disc_event = replace(unit.publication.events[0],
                                             source_location="discussion:systems:thread-42:root:forged:published_at")
                    forged_disc = build_source_unit(unit.article_id, unit.source_kind,
                        unit.unit_scope, replace(unit.publication, events=(bad_disc_event,)),
                        unit.acquisition, unit.completion, unit.blocks)
                    with self.assertRaisesRegex(ValueError, "structural_validation_failed"):
                        store.save(forged_disc, actual_raw, member_bytes)
                    bad_event = replace(unit.publication.events[0],
                                        source_location="repository:forged:README.md:line:99")
                    forged = build_source_unit(unit.article_id, unit.source_kind,
                        unit.unit_scope, replace(unit.publication, events=(bad_event,)),
                        unit.acquisition, unit.completion, unit.blocks)
                    with self.assertRaisesRegex(ValueError, "structural_validation_failed"):
                        store.save(forged, actual_raw, member_bytes)

        # Discussion end-to-end admission and tamper rejection
        disc_reg = self.discussion_registry("complete_paginated_thread")
        disc_raw = _encode(CASES["discussion_cases"]["complete_paginated_thread"])
        disc_fetch = FetchResult(
            "fetched", disc_raw, hashlib.sha256(disc_raw).hexdigest(),
            CASES["discussion_source_url"], 200, {"content-type": "application/json"},
            "controlled-http-discussion", "connector-2", "profile-3", "utf-8", "203.0.113.10")
        with ExitStack() as stack:
            stack.enter_context(patch("src.ingestion.fetch_candidate", return_value=disc_fetch))
            stack.enter_context(patch("src.ingestion._load_registry", return_value=disc_reg))
            stack.enter_context(patch("src.acquisition.readiness._load_registry", return_value=disc_reg))
            cand = asyncio.run(fetch_and_assess_candidate(
                CASES["discussion_source_url"], "systems-thread", window, zones))
            self.assertEqual(cand.reason, "validated")
            with tempfile.TemporaryDirectory(prefix="tp36-disc-") as folder:
                with StateStore.create(Path(folder) / "retained") as state:
                    store = EvidenceStore(state)
                    saved = admit_assessed_candidate(cand, "systems-thread", "disc-1",
                                                     window, zones, store)
                    self.assertTrue(saved.admitted, saved.reason)
                    unit = store.read(saved.version_id)
                    self.assertEqual(len(unit.acquisition.members), 2)
                    actual_raw, member_bytes = store.representations(saved.version_id)
                    with self.assertRaisesRegex(ValueError, "member representation digest mismatch"):
                        store.save(unit, actual_raw, (b"tampered", member_bytes[1]))
                    bad_disc_event = replace(unit.publication.events[0],
                                             source_location="discussion:systems:thread-42:root:forged:published_at")
                    forged_disc = build_source_unit(unit.article_id, unit.source_kind,
                        unit.unit_scope, replace(unit.publication, events=(bad_disc_event,)),
                        unit.acquisition, unit.completion, unit.blocks)
                    with self.assertRaisesRegex(ValueError, "structural_validation_failed"):
                        store.save(forged_disc, actual_raw, member_bytes)

    def test_profiles_deny_unbound_rights_wrong_connector_and_shipped_registry_stays_empty(self):
        from src.acquisition.readiness import authorize_fetch
        self.assertEqual(authorize_fetch("alder-repo", "forge.example").reason,
                         "unregistered_profile")
        self.assertEqual(authorize_fetch("systems-thread", "forum.example").reason,
                         "unregistered_profile")
        for reg_fn, pid, host in (
            (self.repo_registry, "alder-repo", "forge.example"),
            (self.discussion_registry, "systems-thread", "forum.example"),
        ):
            registry = reg_fn()
            with tempfile.TemporaryDirectory(prefix="tp36-auth-") as folder:
                path = Path(folder) / "profiles.json"
                path.write_text(json.dumps(registry))
                with patch("src.acquisition.readiness._REGISTRY_PATH", path):
                    self.assertTrue(authorize_fetch(pid, host).ready)
                    registry["profiles"][0]["rights_document"] = "unverified"
                    path.write_text(json.dumps(registry))
                    self.assertEqual(authorize_fetch(pid, host).reason, "bound_evidence_mismatch")
                    registry = reg_fn()
                    registry["profiles"][0]["profile"]["connector"]["id"] = "controlled-http-html"
                    registry["profiles"][0]["current_binding"]["connector_id"] = "controlled-http-html"
                    registry["profiles"][0]["fixture_observation"]["connector_id"] = "controlled-http-html"
                    path.write_text(json.dumps(registry))
                    self.assertEqual(authorize_fetch(pid, host).reason, "unsupported_transport")
                    registry = reg_fn()
                    registry["profiles"][0]["profile"].pop("date_rule_revision")
                    registry["profiles"][0]["profile"]["date_rules"].pop("revision")
                    path.write_text(json.dumps(registry))
                    self.assertEqual(authorize_fetch(pid, host).reason, "unreviewed_rules")

    def test_prepare_repository_fails_closed_on_malformed_required_paths(self):
        from src.acquisition.http import FetchResult
        from src.acquisition.types import prepare_complete_unit
        from src.ingestion import FetchPublicationCandidate
        from src.acquisition.publication import assess_repository_publication
        from src.acquisition.repository import inspect_repository_unit
        from src.run_coordinator import capture_zone_rules, frozen_window
        zones = capture_zone_rules("Asia/Singapore")
        window = frozen_window(datetime.fromisoformat("2026-10-08T10:00:00+00:00"), zones)
        repo_reg = self.repo_registry("complete_file_set")
        raw_bytes = _encode(CASES["repository_cases"]["complete_file_set"])
        fetched = FetchResult(
            "fetched", raw_bytes, hashlib.sha256(raw_bytes).hexdigest(),
            CASES["repository_source_url"], 200, {"content-type": "application/json"},
            "controlled-http-repository", "connector-2", "profile-3", "utf-8", "203.0.113.10")
        extracted = inspect_repository_unit(raw_bytes, self.repo_rules())
        pub = assess_repository_publication(
            raw_bytes, CASES["repository_source_url"],
            repo_reg["profiles"][0]["profile"]["date_rules"], window, zones)
        candidate = FetchPublicationCandidate("validated", fetched, extracted, pub)
        for bad_paths in ([], None, 42):
            with self.subTest(bad_paths=bad_paths):
                broken = deepcopy(repo_reg)
                broken["profiles"][0]["profile"]["repository_rules"]["required_paths"] = bad_paths
                with patch("src.acquisition.readiness._load_registry", return_value=broken):
                    result = prepare_complete_unit(candidate, "alder-repo", "repo-bad", window, zones)
                self.assertFalse(result.ready)
                self.assertEqual(result.reason, "unreviewed_rules")


if __name__ == "__main__":
    unittest.main()
