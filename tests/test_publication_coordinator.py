"""TP06 coordinated publication join and crash reconciliation (offline)."""

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for entry in (str(ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

_IMPORT_STORAGE = tempfile.TemporaryDirectory(prefix="techpulse-coordinator-import-")
os.environ["STORAGE_DIR"] = _IMPORT_STORAGE.name
os.environ["GEMINI_API_KEY"] = ""
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from src import run_coordinator as coordinator_module
from src.evidence_store import EvidenceStore
from src.operations import OperationEvent
from src.publication_pipeline import (
    AcquisitionResult, CurationResult, GenerationResult, PublicationStages, default_stages)
from src.run_coordinator import (
    RunBusy, acquire_run_lock, capture_zone_rules, execute_coordinated_run, frozen_window,
    reconcile_unfinished_runs)
from src.state_store import StateStore
import test_article_export as article_fixtures  # noqa: E402
import test_in_app_audio as audio_fixtures  # noqa: E402


def run_intent(run_id, trigger="manual"):
    return OperationEvent.build("run", run_id, "intent",
                                {"run_id": run_id, "trigger": trigger}, component="scheduler")


def claim_context(trigger="manual", slot=None):
    rules = capture_zone_rules("UTC")
    window = frozen_window(datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc), rules)
    return {"trigger": trigger, "settings_revision": 3, "settings": {}, "schedule_revision": 2,
            "timezone_id": rules.zone_id, "rule_sha256": rules.sha256,
            "rule_provider": rules.provider, "local_date": window.local_date.isoformat(),
            "lower_date": window.lower_date.isoformat(), "lower_utc": window.lower_utc.isoformat(),
            "started_utc": window.upper_utc.isoformat(), "slot": slot, "catch_up_slots": []}


class CoordinatorBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-coordinator-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "episodes").mkdir()
        self.state_root = self.root / "state"
        with StateStore.create(self.state_root):
            pass

    def claim(self, run_id="run-1", *, boot="boot-a", pid=4242, start="start-a", context=None,
              trigger="manual"):
        context = context or claim_context(trigger)
        slot = context.get("slot")
        intent = OperationEvent.build(
            "run", run_id, "intent", {"run_id": run_id, "trigger": trigger}, component="scheduler",
            context=coordinator_module.RunCoordinator._event_context(slot) if slot else None)
        with StateStore.open(self.state_root) as store:
            self.assertTrue(store.claim_run(
                run_id, "nonce-" + run_id, boot, pid, start, context, intent_event=intent))

    def save_units(self, count=2):
        versions = []
        with StateStore.open(self.state_root) as store:
            for index in range(count):
                unit, raw = article_fixtures.make_unit(
                    f"article-{index}", raw=f"publisher response {index}".encode())
                verdict = SimpleNamespace(admitted=True, version_id=unit.version_id, reason="")
                with patch("src.evidence_store.admit_source_unit", return_value=verdict):
                    EvidenceStore(store).save(unit, raw)
                versions.append(unit.version_id)
        return tuple(versions)

    def rows(self, sql):
        with StateStore.open(self.state_root) as store:
            return store._db.execute(sql).fetchall()

    def episodes(self):
        return [row[0] for row in self.rows("SELECT episode_id FROM episodes")]

    def coverage(self):
        return [row[0] for row in self.rows("SELECT coverage_key FROM coverage")]

    def arun(self, coro):
        return asyncio.run(coro)


def make_stages(versions, *, acquire=None, curate=None, generate=None, selected=None,
                with_audio=True, calls=None):
    calls = calls if calls is not None else []
    chosen = tuple(selected if selected is not None else versions)

    async def default_acquire(context, store, diagnostics):
        calls.append("acquire")
        return AcquisitionResult("admitted", tuple(versions))

    async def default_curate(context, store, ids):
        calls.append("curate")
        return CurationResult("selected", chosen, tuple(f"source-version:{v}" for v in chosen))

    async def default_generate(context, store, request):
        calls.append("generate")
        audio_id = None
        if with_audio:
            audio_id = (await audio_fixtures.render_main_audio(store, request.episode_id)).artifact_id
        return GenerationResult("ready", {"title": "Coordinated episode", "summary": "Fixture"},
                                audio_id)

    return PublicationStages(acquire or default_acquire, curate or default_curate,
                             generate or default_generate), calls


class PublicationJoinTests(CoordinatorBase):
    def test_admitted_run_publishes_one_atomic_episode_with_frozen_context(self):
        versions = self.save_units(2)
        self.claim()
        stages, calls = make_stages(versions)
        cleanup = MagicMock()
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages,
                                                   diagnostics={"discovery": {}},
                                                   post_publication=cleanup))
        self.assertEqual((outcome.status, outcome.episode_id, outcome.audio_status),
                         ("completed", "ep-143", "available"))
        self.assertEqual(calls, ["acquire", "curate", "generate"])
        cleanup.assert_called_once_with()
        self.assertEqual(outcome.cleanup, "completed")
        with StateStore.open(self.state_root) as store:
            episode = store.episode("ep-143")
            meta = episode["metadata"]
            self.assertEqual(meta["run_id"], "run-1")
            self.assertEqual((meta["settings_revision"], meta["timezone_id"]), (3, "UTC"))
            self.assertEqual(meta["window"]["upper_utc"], "2026-12-08T09:00:00+00:00")
            self.assertEqual(meta["title"], "Coordinated episode")
            self.assertEqual(episode["artifacts"][:2], [f"source-unit:{v}" for v in versions])
            self.assertEqual(episode["artifacts"][2], "main-audio:ep-143:v1")
            self.assertEqual(meta["audio"]["status"], "available")
            self.assertEqual(store.coverage_owner(f"source-version:{versions[0]}"), "ep-143")
            events = store.operation_events("publication-run-1")
            self.assertEqual([(e["phase"], e["fields"]["outcome"]) for e in events],
                             [("result", "committed")])
            self.assertEqual(events[0]["fields"]["episode_id"], "ep-143")
            self.assertEqual(store.active_run()["run_id"], "run-1", "the worker closes the claim, not the join")

    def test_selection_subset_and_next_number_skip_legacy_files(self):
        versions = self.save_units(3)
        (self.root / "episodes" / "ep-150.json").write_text("{}")
        self.claim()
        stages, _ = make_stages(versions, selected=versions[1:], with_audio=False)
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual(outcome.episode_id, "ep-151")
        with StateStore.open(self.state_root) as store:
            self.assertEqual(store.episode("ep-151")["artifacts"], [f"source-unit:{v}" for v in versions[1:]])
        self.assertEqual(sorted(self.coverage()), sorted(f"source-version:{v}" for v in versions[1:]))

    def test_zero_qualified_all_failed_and_budget_limited_write_nothing(self):
        versions = self.save_units(2)
        self.claim()
        for label, curation, status, reason in (
                ("zero", CurationResult("no_content"), "no_content", None),
                ("failed", CurationResult("failed", reason="curation_failed"), "failed", "curation_failed"),
                ("budget", CurationResult("budget_limited", reason="budget_limited"), "failed", "budget_limited")):
            with self.subTest(label):
                calls = []

                async def curate(context, store, ids, value=curation):
                    return value
                stages, _ = make_stages(versions, curate=curate, calls=calls)
                outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
                self.assertEqual((outcome.status, outcome.reason), (status, reason))
                self.assertNotIn("generate", calls)
                self.assertEqual((self.episodes(), self.coverage()), ([], []))
                self.assertEqual(self.rows("SELECT COUNT(*) FROM operation_events WHERE kind='publication'"),
                                 [(0,)])

    def test_acquisition_outcomes_are_truthful_and_stop_before_curation(self):
        self.claim()
        for status, expected_status, reason in (
                ("source_not_ready", "failed", "source_not_ready"),
                ("failed", "failed", "source_discovery_failed"),
                ("not_admitted", "failed", "source_not_admitted"),
                ("no_content", "no_content", None)):
            with self.subTest(status):
                async def acquire(context, store, diagnostics, value=status):
                    return AcquisitionResult(value)
                stages, calls = make_stages((), acquire=acquire)
                outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
                self.assertEqual((outcome.status, outcome.reason), (expected_status, reason))
                self.assertEqual(calls, [])
        self.assertEqual((self.episodes(), self.coverage()), ([], []))

    def test_default_stages_fail_closed_with_no_admitted_source(self):
        self.claim()
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=default_stages()))
        self.assertEqual((outcome.status, outcome.reason), ("failed", "source_not_admitted"))
        outcome = self.arun(execute_coordinated_run(self.root, "run-1"))
        self.assertEqual((outcome.status, outcome.reason), ("failed", "source_not_admitted"))
        self.assertEqual((self.episodes(), self.coverage()), ([], []))

    def test_generation_failure_preserves_evidence_and_publishes_nothing(self):
        versions = self.save_units(2)
        self.claim()

        async def generate(context, store, request):
            return GenerationResult("failed", reason="generation_failed")
        stages, _ = make_stages(versions, generate=generate)
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual((outcome.status, outcome.reason), ("failed", "generation_failed"))
        self.assertEqual(outcome.stage_states["generation"], ("unavailable", "generation_failed"))
        self.assertEqual(outcome.stage_states["admission"], ("healthy", None),
                         "a generation failure never relabels source admission")
        self.assertEqual((self.episodes(), self.coverage()), ([], []))
        with StateStore.open(self.state_root) as store:
            for version in versions:
                EvidenceStore(store).read(version)

    def test_unavailable_or_invalid_audio_publishes_text_without_advertising_audio(self):
        versions = self.save_units(1)
        self.claim()
        stages, _ = make_stages(versions, with_audio=False)
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual((outcome.status, outcome.audio_status), ("completed", "unavailable"))
        with StateStore.open(self.state_root) as store:
            self.assertEqual(store.episode("ep-143")["artifacts"], [f"source-unit:{versions[0]}"])
            self.assertEqual(store.episode("ep-143")["metadata"]["audio"]["status"], "unavailable")


    def test_invalid_audio_artifact_is_not_joined(self):
        versions = self.save_units(1)
        self.claim()

        async def generate(context, store, request):
            return GenerationResult("ready", {"title": "T"}, f"main-audio:{request.episode_id}:v1")
        stages, _ = make_stages(versions, generate=generate)
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual((outcome.status, outcome.audio_status), ("completed", "unavailable"))
        self.assertEqual(outcome.audio_reason, "main_audio_artifact_missing")
        with StateStore.open(self.state_root) as store:
            self.assertEqual(store.episode("ep-143")["artifacts"], [f"source-unit:{versions[0]}"])

    def test_audit_result_failure_aborts_publication_cleanly(self):
        versions = self.save_units(2)
        self.claim()
        stages, _ = make_stages(versions)
        real = StateStore._insert_required_event

        def fail_publication(store, event):
            if event.kind == "publication":
                raise OSError("audit unavailable")
            return real(store, event)

        with patch.object(StateStore, "_insert_required_event", fail_publication):
            outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual((outcome.status, outcome.reason), ("failed", "publication_failed"))
        self.assertEqual((self.episodes(), self.coverage()), ([], []))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM episode_artifacts"), [(0,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM operation_events WHERE kind='publication'"), [(0,)])

    def test_cleanup_failure_cannot_undo_a_committed_publication(self):
        versions = self.save_units(1)
        self.claim()
        stages, _ = make_stages(versions, with_audio=False)
        outcome = self.arun(execute_coordinated_run(
            self.root, "run-1", stages=stages,
            post_publication=MagicMock(side_effect=OSError("cleanup unavailable"))))
        self.assertEqual((outcome.status, outcome.cleanup), ("completed", "failed"))
        self.assertEqual(self.episodes(), ["ep-143"])

    def test_already_covered_selection_is_rejected_without_second_episode(self):
        versions = self.save_units(1)
        self.claim()
        stages, _ = make_stages(versions, with_audio=False)
        self.assertEqual(self.arun(execute_coordinated_run(self.root, "run-1", stages=stages)).status,
                         "completed")
        stages, calls = make_stages(versions, with_audio=False)
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual((outcome.status, outcome.reason), ("failed", "already_covered"))
        self.assertNotIn("generate", calls)
        self.assertEqual(self.episodes(), ["ep-143"])

    def test_invalid_stage_results_are_rejected_before_any_write(self):
        versions = self.save_units(2)
        self.claim()
        bad = {
            "unknown_selection": CurationResult("selected", ("f" * 64,), ("k1",)),
            "no_keys": CurationResult("selected", versions[:1], ()),
            "duplicate_keys": CurationResult("selected", versions, ("k", "k")),
            "wrong_status": CurationResult("maybe", versions[:1], ("k1",)),
        }
        for label, value in bad.items():
            with self.subTest(label):
                async def curate(context, store, ids, result=value):
                    return result
                stages, calls = make_stages(versions, curate=curate)
                outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
                self.assertEqual((outcome.status, outcome.reason), ("failed", "invalid_curation_result"))
                self.assertNotIn("generate", calls)
        reserved = GenerationResult("ready", {"run_id": "forged"})

        async def generate(context, store, request):
            return reserved
        stages, _ = make_stages(versions, generate=generate)
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual(outcome.reason, "invalid_generation_result")
        self.assertEqual((self.episodes(), self.coverage()), ([], []))

    def test_unadmitted_or_missing_evidence_blocks_the_join(self):
        self.claim()
        stages, calls = make_stages(("a" * 64,))
        outcome = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual((outcome.status, outcome.reason), ("failed", "admitted_evidence_unavailable"))
        self.assertEqual(calls, ["acquire"])

    def test_cancellation_before_commit_writes_nothing(self):
        versions = self.save_units(1)
        self.claim()

        async def generate(context, store, request):
            raise asyncio.CancelledError()
        stages, _ = make_stages(versions, generate=generate)
        with self.assertRaises(asyncio.CancelledError):
            self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual((self.episodes(), self.coverage()), ([], []))

    def test_join_requires_the_durable_claim_and_complete_frozen_context(self):
        stages, calls = make_stages(())
        outcome = self.arun(execute_coordinated_run(self.root, "run-missing", stages=stages))
        self.assertEqual((outcome.status, outcome.reason), ("failed", "run_not_claimed"))
        self.claim("run-bad", context={"trigger": "manual"})
        outcome = self.arun(execute_coordinated_run(self.root, "run-bad", stages=stages))
        self.assertEqual((outcome.status, outcome.reason), ("failed", "retained_run_state_unavailable"))
        self.assertEqual(calls, [])


    def test_retired_top_episode_id_is_never_minted_again(self):
        versions = self.save_units(2)
        self.claim("run-1")
        stages, _ = make_stages(versions, selected=versions[:1])
        first = self.arun(execute_coordinated_run(self.root, "run-1", stages=stages))
        self.assertEqual((first.status, first.episode_id), ("completed", "ep-143"))
        with StateStore.open(self.state_root) as store:
            store.plan_lifecycle_retirement("ep-143")
            self.assertEqual(store.active_episode_ids(), [])
            self.assertTrue(store.finish_run("run-1", "nonce-run-1", "completed", result_event=OperationEvent.build(
                "run", "run-1", "result", {"run_id": "run-1", "trigger": "manual", "outcome": "completed"},
                component="pipeline")))
        self.claim("run-2")
        stages, _ = make_stages(versions, selected=versions[1:], with_audio=False)
        second = self.arun(execute_coordinated_run(self.root, "run-2", stages=stages))
        self.assertEqual((second.status, second.episode_id), ("completed", "ep-144"))
        self.assertEqual(sorted(self.episodes()), ["ep-143", "ep-144"])


class ReconciliationTests(CoordinatorBase):
    def patch_identity(self, boot="boot-now", start=None):
        patches = [patch.object(coordinator_module, "_boot_id", return_value=boot)]
        if start is not None:
            patches.append(patch.object(coordinator_module, "_process_start", return_value=start))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def status(self):
        with StateStore.open(self.state_root) as store:
            return store.active_run(), store.latest_run()

    def test_clean_when_no_run_is_unfinished(self):
        self.assertEqual(reconcile_unfinished_runs(self.root)["status"], "clean")

    def test_pre_commit_stop_after_reboot_is_interrupted_with_nothing_published(self):
        self.patch_identity("boot-now")
        self.claim(boot="boot-before-reboot")
        with StateStore.open(self.state_root) as store:
            store.begin_operation("publication-run-1", "publication", {"run_id": "run-1"})
            store.begin_operation("unrelated", "restoration", {"run_id": "other"})
        with patch.object(coordinator_module.RunCoordinator, "_start") as start:
            result = reconcile_unfinished_runs(self.root)
            start.assert_not_called()
        self.assertEqual((result["status"], result["outcome"], result["episode_id"]),
                         ("reconciled", "interrupted", None))
        active, latest = self.status()
        self.assertIsNone(active)
        self.assertEqual(latest["status"], "interrupted")
        self.assertEqual((self.episodes(), self.coverage()), ([], []))
        with StateStore.open(self.state_root) as store:
            self.assertEqual([item["id"] for item in store.pending_operations()], ["unrelated"])
            self.assertEqual([e["fields"]["outcome"] for e in store.operation_events("run-1")
                              if e["phase"] == "result"], ["interrupted"])

    def test_post_commit_stop_keeps_episode_and_coverage_and_completes_run(self):
        self.patch_identity("boot-now")
        versions = self.save_units(1)
        self.claim(boot="old-boot")
        stages, _ = make_stages(versions, with_audio=False)
        self.assertEqual(self.arun(execute_coordinated_run(self.root, "run-1", stages=stages)).status,
                         "completed")
        before = (self.episodes(), self.coverage())
        result = reconcile_unfinished_runs(self.root)
        self.assertEqual((result["outcome"], result["episode_id"]), ("completed", "ep-143"))
        self.assertEqual((self.episodes(), self.coverage()), before)
        self.assertEqual(self.status()[1]["status"], "completed")

    def test_dead_process_with_matching_boot_is_recoverable(self):
        self.patch_identity("boot-a", start="start-b")
        self.claim(boot="boot-a", pid=os.getpid(), start="start-a")  # reused pid: different start
        self.assertEqual(reconcile_unfinished_runs(self.root)["outcome"], "interrupted")
        with patch.object(os, "kill", side_effect=ProcessLookupError()):
            self.claim("run-2", boot="boot-a", pid=999999, start="start-a")
            self.assertEqual(reconcile_unfinished_runs(self.root)["outcome"], "interrupted")

    def test_live_worker_lock_blocks_without_touching_any_record(self):
        self.patch_identity("boot-now")
        self.claim(boot="old-boot")
        lease = acquire_run_lock(self.state_root)
        try:
            result = reconcile_unfinished_runs(self.root)
        finally:
            lease.close()
        self.assertEqual((result["status"], result["reason"]), ("blocked", "active_worker_lock"))
        self.assertEqual(self.status()[0]["run_id"], "run-1")

    def test_matching_live_process_or_unprovable_identity_is_uncertain(self):
        self.patch_identity("boot-a", start="start-a")
        self.claim(boot="boot-a", pid=os.getpid(), start="start-a")
        result = reconcile_unfinished_runs(self.root)
        self.assertEqual((result["status"], result["reason"]),
                         ("blocked", "uncertain_worker_or_publication"))
        self.assertEqual(self.status()[0]["run_id"], "run-1")
        with patch.object(coordinator_module, "_boot_id",
                          side_effect=coordinator_module.RunOwnershipUnknown("no boot id")):
            self.assertEqual(reconcile_unfinished_runs(self.root)["status"], "blocked")
        self.assertEqual(self.status()[0]["run_id"], "run-1")

    def test_missing_state_root_and_audit_failure_stay_blocked(self):
        self.assertEqual(reconcile_unfinished_runs(self.root / "absent")["status"], "blocked")
        self.patch_identity("boot-now")
        self.claim(boot="old-boot")
        with patch.object(StateStore, "_insert_required_event", side_effect=OSError("audit unavailable")):
            result = reconcile_unfinished_runs(self.root)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.status()[0]["run_id"], "run-1", "no result audit means the claim stays active")

    def test_scheduled_claim_reconciles_with_slot_window_context(self):
        self.patch_identity("boot-now")
        slot = {"schedule_revision": 2, "nominal_local": "2026-12-08T07:00:00",
                "resolved_utc": "2026-12-08T07:00:00+00:00", "disposition": "on_time",
                "timezone_id": "UTC", "rule_sha256": capture_zone_rules("UTC").sha256}
        self.claim(boot="old-boot", trigger="scheduled", context=claim_context("scheduled", slot))
        self.assertEqual(reconcile_unfinished_runs(self.root)["outcome"], "interrupted")


class MainWiringTests(CoordinatorBase):
    def setUp(self):
        super().setUp()
        with patch("dotenv.load_dotenv"):
            from src import main
        self.main = main
        patches = [patch.object(main, "STORAGE_DIR", str(self.root)),
                   patch.object(main, "EPISODES_DIR", str(self.root / "episodes")),
                   patch.object(main, "AUDIO_DIR", str(self.root / "audio"))]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_startup_reconciles_before_the_first_schedule_tick_and_seeds_nothing_else(self):
        main = self.main
        order = []
        fake = MagicMock()
        fake.reconcile_unfinished_runs.side_effect = lambda: order.append("reconcile") or {"status": "clean"}
        fake.tick.side_effect = lambda **kw: order.append("tick") or {"status": "ready"}
        fake_scheduler = MagicMock(running=False)

        async def go():
            # lifespan rebinds these module globals; patch.object restores them afterwards
            with patch.object(main, "RunCoordinator", return_value=fake), patch.object(
                    main, "run_coordinator", main.run_coordinator), patch.object(
                    main, "source_health", main.source_health), patch.object(
                    main, "scheduler", fake_scheduler), patch.object(
                    main, "init_seed_data") as seed:
                async with main.lifespan(main.app):
                    pass
                return seed

        seed = asyncio.run(go())
        self.assertEqual(order, ["reconcile", "tick"])
        self.assertEqual(seed.call_count, 1, "seed runs only as empty-install startup initialization")

    def test_blocked_or_failing_reconciliation_never_stops_startup(self):
        main = self.main
        fake = MagicMock()
        fake.reconcile_unfinished_runs.side_effect = RuntimeError("store unavailable")
        fake.tick.return_value = {"status": "blocked"}

        async def go():
            with patch.object(main, "RunCoordinator", return_value=fake), patch.object(
                    main, "run_coordinator", main.run_coordinator), patch.object(
                    main, "source_health", main.source_health), patch.object(
                    main, "scheduler", MagicMock(running=False)):
                async with main.lifespan(main.app):
                    pass

        asyncio.run(go())
        fake.tick.assert_called_once()

    def test_cancel_confirms_stop_then_reconciles_from_evidence(self):
        main = self.main
        fake = MagicMock()
        fake.cancel_owned.return_value = {"status": "stopped_pending_reconciliation", "run_id": "run-1"}
        fake.reconcile_unfinished_runs.return_value = {
            "status": "reconciled", "run_id": "run-1", "outcome": "interrupted", "episode_id": None}
        with patch.object(main, "run_coordinator", fake), patch.object(main, "_audit_action"):
            response = asyncio.run(main.cancel_refresh())
        self.assertEqual((response["status"], response["outcome"]), ("stopped_reconciled", "interrupted"))
        fake.reconcile_unfinished_runs.return_value = {"status": "blocked", "reason": "x"}
        with patch.object(main, "run_coordinator", fake), patch.object(main, "_audit_action"):
            response = asyncio.run(main.cancel_refresh())
        self.assertEqual(response["status"], "stopped_pending_reconciliation")

    def test_runs_and_reads_never_seed_or_rewrite_retained_episodes(self):
        main = self.main
        retained = self.root / "episodes" / "ep-142.json"
        retained.write_text('{"id": "ep-142", "title": "MAS FEAT Model Risk Compliance"}')
        before = retained.read_bytes()
        self.claim()
        record = SimpleNamespace(data={
            "run_id": "run-1", "trigger": "manual", "ingestion": {}, "stages": {}})
        self.assertFalse(hasattr(main, "sanitize_existing_episodes"))
        with patch.object(main, "init_seed_data", side_effect=AssertionError("seed during run")):
            from src.provenance import RunRecord
            run = RunRecord("manual")
            run.data["run_id"] = "run-1"
            run.data["frozen_run_context"] = claim_context()
            with patch.object(main, "ingest_all_domains", AsyncMock(return_value={})), patch.object(
                    main, "publication_stages", default_stages()):
                asyncio.run(main.run_daily_pipeline(run_record=run))
            asyncio.run(main.get_episodes())
        self.assertEqual(retained.read_bytes(), before)
        self.assertEqual(run.data["status"], "failed")
        self.assertEqual(run.data["error_category"], "source_not_admitted")
        self.assertEqual(sorted(p.name for p in (self.root / "episodes").iterdir()), ["ep-142.json"])


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        _IMPORT_STORAGE.cleanup()
