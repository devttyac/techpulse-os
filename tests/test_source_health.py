"""Source checks persist independently of episodes and stay behind API authentication."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import httpx
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_IMPORT_STORAGE = tempfile.TemporaryDirectory(prefix="techpulse-health-import-")
os.environ["STORAGE_DIR"] = _IMPORT_STORAGE.name
os.environ["GEMINI_API_KEY"] = ""
with patch("dotenv.load_dotenv"):
    from src import main
from src import content_availability as availability
from src.ingestion import DOMAIN_FEEDS
from src.acquisition.tldr import discover_from_fixtures


def diagnostics(outcome="success", accepted=0):
    return {"feeds":[{"feed_id":f"{domain}:{i}", "domain":domain, "name":feed["name"], "outcome":outcome, "accepted":accepted, "parse_warning":False} for domain, feeds in DOMAIN_FEEDS.items() for i,feed in enumerate(feeds)]}


class SourceHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-health-")
        self.root = Path(self.tmp.name)
        (self.root/"episodes").mkdir(); (self.root/"audio").mkdir()
        self.patches = [patch.object(main,k,v) for k,v in {"STORAGE_DIR":str(self.root),"EPISODES_DIR":str(self.root/"episodes"),"AUDIO_DIR":str(self.root/"audio"),"CONFIG_FILE":str(self.root/"config.json"),"pipeline_state":{"running":False,"stage":"idle"},"current_pipeline_task":None}.items()]
        self.patches += [patch.dict(os.environ,{"GEMINI_API_KEY":"","API_SECRET_KEY":""}),patch.object(main,"generate_episode_podcast_audio",AsyncMock(return_value=(None,[],"00:00",0))),patch.object(main,"generate_all_domain_audios",AsyncMock(return_value={}))]
        for p in self.patches: p.start()
        # Other modules' lifespan tests rebind main.run_coordinator; isolate from that.
        self.patches.append(patch.object(main, "run_coordinator", main.RunCoordinator(str(self.root)))); self.patches[-1].start()
        if hasattr(main,"source_health"): self.patches.append(patch.object(main,"source_health",availability.empty_source_health())); self.patches[-1].start()
    def tearDown(self):
        for p in reversed(self.patches): p.stop()
        self.tmp.cleanup()
    async def run_empty(self, outcome="success"):
        async def ingest(*, diagnostics):
            diagnostics.update(globals()["diagnostics"](outcome))
            return {d:[] for d in DOMAIN_FEEDS}
        with patch.object(main,"ingest_all_domains",ingest): await main.run_daily_pipeline()
        return (await main.get_refresh_status())["source_health"]
    async def test_retained_v1_quiet_check_survives_recovery_without_live_rss_check(self):
        # Retained v1 feed checks remain readable; TP07 does not perform one.
        legacy = availability.build_source_health(globals()["diagnostics"]("success"),
                                                  "legacy-run", "2026-10-28T00:00:00+00:00")
        self.assertEqual(legacy["status"], "healthy")
        self.assertTrue(all(row["outcome"] == "quiet" for row in legacy["sources"]))
        availability.save_source_health(str(self.root), legacy)
        self.assertEqual(availability.load_source_health(str(self.root)), legacy)
        self.assertEqual((self.root / "latest_source_health.json").stat().st_mode & 0o777, 0o600)
        current = await self.run_empty()
        self.assertEqual(current["status"], "not_checked")
        self.assertIsNone(current["checked_at"])

    async def test_polling_is_cached_and_public_health_excludes_sources(self):
        first = await self.run_empty()
        with patch.object(main,"ingest_all_domains",AsyncMock(side_effect=AssertionError("poll must not ingest"))):
            for _ in range(3): self.assertEqual((await main.get_refresh_status())["source_health"],first)
            self.assertNotIn("source_health",json.dumps(await main.health_check()))
    async def test_retained_v1_feed_failure_is_not_quiet_or_a_live_check(self):
        legacy = availability.build_source_health(globals()["diagnostics"]("http_error"),
                                                  "legacy-run", "2026-10-28T00:00:00+00:00")
        self.assertEqual(legacy["status"], "unavailable")
        self.assertTrue(all(row["outcome"] == "unavailable" for row in legacy["sources"]))
        current = await self.run_empty("http_error")
        self.assertEqual(current["status"], "not_checked")
        self.assertEqual(current["latest_run"]["status"], "failed")

    async def test_legacy_feed_cancellation_does_not_relabel_feeds_as_tldr(self):
        first=await self.run_empty()
        async def cancelled(*,diagnostics):
            diagnostics.update(globals()["diagnostics"]("running"))
            diagnostics["feeds"][0].update(outcome="success",accepted=1)
            raise asyncio.CancelledError()
        with patch.object(main,"ingest_all_domains",cancelled):
            with self.assertRaises(asyncio.CancelledError): await main.run_daily_pipeline()
        current=(await main.get_refresh_status())["source_health"]
        self.assertEqual(current["status"],"cancelled")
        self.assertEqual(current["checked_at"],first["checked_at"])
        self.assertEqual(current["sources"],first["sources"])
        self.assertEqual(current["last_attempt"]["available_sources"], 0)
        self.assertIsNone(current["last_attempt"]["checked_at"])
        self.assertEqual(len(current["last_attempt"]["sources"]), 6)
        self.assertEqual(current["latest_run"]["status"],"cancelled")
        self.assertEqual(availability.load_source_health(str(self.root)),current)

    async def test_partial_tldr_attempt_survives_cancellation_and_recovery(self):
        from src import ingestion
        from src.provenance import discovery_record
        with patch.dict(os.environ, {"TECHPULSE_TLDR_DISCOVERY": "disabled"}), patch.object(
            main, "ingest_all_domains", ingestion.ingest_all_domains
        ):
            await main.run_daily_pipeline()
        prior = (await main.get_refresh_status())["source_health"]
        self.assertEqual(prior["status"], "disabled")

        candidate = {"edition_id": "ai", "issue_id": "2026-10-28",
                     "issue_url": "https://tldr.tech/ai/issues/2026-10-28",
                     "links": [{"url": "https://publisher.example/story", "title": "Story",
                                "placement": "editorial"}]}
        malformed = {"edition_id": "data", "issue_id": "2026-10-28",
                     "issue_url": "https://tldr.tech/data/issues/2026-10-28",
                     "links": "invalid"}
        partial = discovery_record(discover_from_fixtures({"ai": candidate, "data": malformed}))

        async def cancelled(*, diagnostics):
            diagnostics["discovery"] = partial
            raise asyncio.CancelledError()

        with patch.object(main, "ingest_all_domains", cancelled):
            with self.assertRaises(asyncio.CancelledError):
                await main.run_daily_pipeline()
        current = (await main.get_refresh_status())["source_health"]
        self.assertEqual(current["status"], "cancelled")
        self.assertEqual(current["checked_at"], prior["checked_at"])
        self.assertEqual(current["sources"], prior["sources"])
        self.assertEqual(current["latest_run"]["status"], "cancelled")
        attempt = current["last_attempt"]
        self.assertEqual(attempt["status"], "cancelled")
        self.assertEqual(attempt["available_sources"], 1)
        self.assertEqual([(row["edition_id"], row["outcome"], row["accepted"])
                          for row in attempt["sources"][:3]],
                         [("ai", "candidate", 1), ("infosec", "not_checked", 0),
                          ("data", "parse_error", 0)])
        self.assertEqual(availability.load_source_health(str(self.root)), current)

    async def test_recovered_v2_contradictory_empty_counts_fail_closed(self):
        snapshot = availability.empty_source_health()
        snapshot["status"] = "healthy"
        snapshot["checked_at"] = "2026-10-28T10:00:00+00:00"
        for row in snapshot["sources"]:
            row["outcome"] = "valid_empty"
        snapshot["sources"][0]["placement_unresolved"] = 1
        (self.root / "latest_source_health.json").write_text(json.dumps(snapshot))
        restored = availability.load_source_health(str(self.root))
        self.assertEqual(restored["status"], "unknown")
        self.assertEqual(restored["reason"], "inconsistent_outcome_counts")

    async def test_recovered_v2_false_disabled_claim_fails_closed(self):
        snapshot = availability.empty_source_health()
        snapshot["status"] = "disabled"
        snapshot["sources"][0]["outcome"] = "disabled"
        (self.root / "latest_source_health.json").write_text(json.dumps(snapshot))
        restored = availability.load_source_health(str(self.root))
        self.assertEqual(restored["status"], "unknown")
        self.assertEqual(restored["reason"], "invalid_disabled_diagnostic")
    async def test_unadmitted_source_cannot_reach_downstream_synthesis(self):
        async def ingest(*, diagnostics):
            diagnostics.update(globals()["diagnostics"]("success", 1))
            return {"ai": [{"title": "Fixture", "url": "https://example.test/one",
                            "summary": "Text", "source_name": "Fixture"}]}
        with patch.object(main, "ingest_all_domains", ingest), patch.object(
                main, "synthesize_briefing", AsyncMock(side_effect=AssertionError("No admitted body"))) as synthesis:
            await main.run_daily_pipeline()
        self.assertEqual(synthesis.await_count, 0)
        health = (await main.get_refresh_status())["source_health"]
        self.assertEqual(health["status"], "not_checked")
        self.assertEqual(health["latest_run"]["status"], "failed")
        # TP06 later tests downstream failure after a real admitted source check.

    async def test_write_failure_keeps_in_memory_result_and_read_failure_is_unknown(self):
        (self.root / "latest_source_health.json").mkdir()
        snapshot = availability.empty_source_health()
        with patch.object(main, "source_health", availability.empty_source_health()):
            main._cache_source_health(snapshot)
            self.assertEqual(main.source_health["status"], "not_checked")
        self.assertEqual(availability.load_source_health(str(self.root))["status"], "unknown")

    async def test_retained_v1_recovery_sanitizes_payload_and_oversized_snapshots(self):
        # Preserve v1 retained snapshot sanitization without treating RSS as active.
        health = availability.build_source_health(globals()["diagnostics"]("success"),
                                                  "legacy-run", "2026-10-28T00:00:00+00:00")
        health["secret"] = "SECRET_SENTINEL"
        health["sources"][0]["name"] = "https://secret.test/?key=SECRET_SENTINEL"
        health["sources"][0]["accepted"] = 999999
        path = self.root / "latest_source_health.json"
        path.write_text(json.dumps(health))
        restored = availability.load_source_health(str(self.root))
        self.assertNotIn("SECRET_SENTINEL", json.dumps(restored))
        self.assertLessEqual(restored["sources"][0]["accepted"], 5)
        path.write_text(" " * 100000)
        self.assertEqual(availability.load_source_health(str(self.root))["status"], "unknown")

    async def test_malformed_issue_is_not_valid_empty_discovery(self):
        valid = {"edition_id":"ai", "issue_id":"2026-10-28",
                 "issue_url":"https://tldr.tech/ai/issues/2026-10-28", "links":[]}
        invalid = {**valid, "links":"not-a-link-list"}
        self.assertEqual(discover_from_fixtures({"ai":valid})["editions"][0]["outcome"],"valid_empty")
        self.assertEqual(discover_from_fixtures({"ai":invalid})["editions"][0]["outcome"],"parse_error")
    async def test_schema_boolean_is_rejected_on_recovery(self):
        health=await self.run_empty()
        health["schema_version"]=True
        (self.root/"latest_source_health.json").write_text(json.dumps(health))
        self.assertEqual(availability.load_source_health(str(self.root))["status"],"unknown")
    async def test_recovered_identifiers_cannot_echo_configured_secrets(self):
        health=await self.run_empty()
        health["check_id"]=health["run_id"]="recovery-secret-sentinel"
        health["latest_run"]["episode_id"]="recovery-secret-sentinel"
        (self.root/"latest_source_health.json").write_text(json.dumps(health))
        with patch.dict(os.environ,{"API_SECRET_KEY":"recovery-secret-sentinel"}):
            restored=availability.load_source_health(str(self.root))
        self.assertNotIn("recovery-secret-sentinel",json.dumps(restored))

    async def test_retained_v1_mixed_check_keeps_quiet_failure_and_parse_caution(self):
        old = globals()["diagnostics"]("http_error")
        for feed in old["feeds"][:3]:
            feed.update(outcome="success", parse_warning=True)
        health = availability.build_source_health(old, "legacy-run", "2026-10-28T00:00:00+00:00")
        self.assertEqual(health["status"], "partial")
        self.assertEqual(health["available_sources"], 3)
        self.assertEqual(health["sources"][0]["outcome"], "quiet")
        self.assertTrue(health["sources"][0]["parse_warning"])
        self.assertEqual((await self.run_empty("http_error"))["status"], "not_checked")

    async def test_timeout_preserves_previous_check_and_atomic_replace_failure_preserves_disk(self):
        first=await self.run_empty()
        path=self.root/"latest_source_health.json"
        before=path.read_bytes()
        with patch.object(availability.os,"replace",side_effect=PermissionError("secret")),patch.object(main,"ingest_all_domains",AsyncMock(side_effect=asyncio.TimeoutError)):
            await main.run_daily_pipeline()
        health=(await main.get_refresh_status())["source_health"]
        self.assertEqual(health["status"],"unknown")
        self.assertEqual(health["checked_at"],first["checked_at"])
        self.assertEqual(health["sources"],first["sources"])
        self.assertEqual(health["latest_run"]["status"],"failed")
        self.assertEqual(path.read_bytes(),before)
        self.assertFalse(list(self.root.glob(".source-health-*")))
    async def test_custom_incomplete_diagnostics_do_not_claim_all_sources_failed(self):
        async def ingest(*, diagnostics):
            diagnostics["feeds"] = [globals()["diagnostics"]("failed")["feeds"][0]]
            return {d: [] for d in DOMAIN_FEEDS}
        with patch.object(main, "ingest_all_domains", ingest):
            await main.run_daily_pipeline()
        health = (await main.get_refresh_status())["source_health"]
        self.assertEqual(health["status"], "not_checked")
        self.assertIsNone(health["checked_at"])
        self.assertEqual(health["latest_run"]["status"], "failed")

    async def test_coordinated_admission_and_stop_preserve_prior_source_check(self):
        first=await self.run_empty()
        with patch.object(main.run_coordinator,"start_manual",return_value={
                "status":"started","run_id":"run-pending-fixture"}),patch.object(
                main.run_coordinator,"cancel_owned",return_value={
                    "status":"stopped_pending_reconciliation","run_id":"run-pending-fixture"}):
            admitted=await main.manual_refresh()
            self.assertEqual(admitted["state"]["provenance_status"],"pending")
            self.assertIsNone(main.current_pipeline_task)
            stopped=await main.cancel_refresh()
            self.assertEqual(stopped["status"],"stopped_pending_reconciliation")
        health=(await main.get_refresh_status())["source_health"]
        self.assertEqual(health["status"],first["status"])
        self.assertEqual(health["checked_at"],first["checked_at"])
        self.assertEqual(health["latest_run"],first["latest_run"])
        self.assertEqual(availability.load_source_health(str(self.root)),first)

    async def test_missing_source_details_cannot_recover_as_healthy(self):
        health=await self.run_empty()
        health["sources"]=[]
        (self.root/"latest_source_health.json").write_text(json.dumps(health))
        self.assertEqual(availability.load_source_health(str(self.root))["status"],"unknown")

    def seed_completed_check(self):
        snap = availability.empty_source_health()
        for stage in ("discovery", "transport", "admission", "curation"):
            snap = availability.record_stage_outcome(snap, "run-prior", T0, stage, "healthy", None, completed=True)
        snap = availability.finish_stage_attempt(snap, "run-prior", T0, "completed")
        availability.save_source_health(str(self.root), snap)
        main.source_health = snap
        return snap

    async def get(self, path, key=None):
        headers = {"X-API-Key": key} if key else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            return await client.get(path, headers=headers)

    async def test_source_health_route_requires_auth_and_returns_only_recorded_snapshot(self):
        seeded = self.seed_completed_check()
        with patch.dict(os.environ, {"API_SECRET_KEY": "route-test-key"}):
            self.assertEqual((await self.get("/api/source-health")).status_code, 401)
            self.assertEqual((await self.get("/api/source-health", "wrong-key")).status_code, 401)
            response = await self.get("/api/source-health", "route-test-key")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"source_health": availability.load_source_health(str(self.root))})
            self.assertEqual(response.json()["source_health"], seeded)
            self.assertEqual(response.json()["source_health"]["historical"]["stages"]["discovery"], "healthy")
            public = await self.get("/healthz")
            self.assertNotIn("source_health", json.dumps(public.json()))
            self.assertNotIn("stages", json.dumps(public.json()))
            self.assertNotIn("source_health", json.dumps(await main.health_check()))

    async def test_source_health_polling_does_no_work_and_does_not_repair_the_file(self):
        import socket
        path = self.root / "latest_source_health.json"
        path.write_text("{corrupt")
        before = (path.read_bytes(), sorted(p.name for p in self.root.iterdir()))
        with patch.dict(os.environ, {"API_SECRET_KEY": ""}), \
                patch.object(socket, "socket", side_effect=AssertionError("poll opened a socket")), \
                patch.object(socket, "create_connection", side_effect=AssertionError("poll used the network")), \
                patch.object(main, "ingest_all_domains", AsyncMock(side_effect=AssertionError("poll must not ingest"))), \
                patch.object(main, "synthesize_briefing", AsyncMock(side_effect=AssertionError("poll must not call a model"))):
            for _ in range(3):
                response = await self.get("/api/source-health")
                self.assertEqual(response.status_code, 200)
                health = response.json()["source_health"]
                self.assertEqual(health["status"], "unknown")
                self.assertEqual({e["state"] for e in health["stages"].values()}, {"unknown"})
        self.assertEqual((path.read_bytes(), sorted(p.name for p in self.root.iterdir())), before)

    async def test_disabled_discovery_run_is_unready_not_healthy_and_keeps_historical(self):
        from src import ingestion
        prior = self.seed_completed_check()
        with patch.dict(os.environ, {"TECHPULSE_TLDR_DISCOVERY": "disabled"}), patch.object(
            main, "ingest_all_domains", ingestion.ingest_all_domains
        ):
            await main.run_daily_pipeline()
        health = (await main.get_refresh_status())["source_health"]
        discovery = health["stages"]["discovery"]
        self.assertEqual((discovery["state"], discovery["reason"]), ("unready", "source_not_ready"))
        self.assertEqual(health["latest"]["status"], "failed")
        self.assertEqual(health["latest"]["stages"]["discovery"], "unready")
        self.assertEqual(health["latest"]["stages"]["transport"], "never_checked")
        self.assertEqual(health["historical"], prior["historical"])
        self.assertNotIn(health["status"], ("healthy",))
        self.assertEqual(availability.load_source_health(str(self.root)), health)

    async def test_unclaimed_direct_run_records_admission_unready_profile(self):
        prior = self.seed_completed_check()
        health = await self.run_empty()
        admission = health["stages"]["admission"]
        self.assertEqual((admission["state"], admission["reason"]), ("unready", "unready_profile"))
        self.assertEqual(health["latest"]["status"], "failed")
        self.assertEqual(health["historical"], prior["historical"])

    async def test_cancelled_run_marks_discovery_cancelled_and_keeps_historical(self):
        prior = self.seed_completed_check()
        async def cancelled(*, diagnostics):
            raise asyncio.CancelledError()
        with patch.object(main, "ingest_all_domains", cancelled):
            with self.assertRaises(asyncio.CancelledError):
                await main.run_daily_pipeline()
        health = (await main.get_refresh_status())["source_health"]
        self.assertEqual(health["latest"]["status"], "cancelled")
        self.assertEqual(health["latest"]["stages"]["discovery"], "cancelled")
        self.assertEqual(health["stages"]["discovery"]["state"], "cancelled")
        self.assertNotEqual(health["latest"]["run_id"], "run-prior")
        self.assertEqual(health["historical"], prior["historical"])
        self.assertEqual(availability.load_source_health(str(self.root)), health)

    async def test_authorization_and_public_isolation(self):
        await self.run_empty()
        with patch.dict(os.environ,{"API_SECRET_KEY":"health-test-key"}):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),base_url="http://test") as client:
                self.assertEqual((await client.get("/api/refresh/status")).status_code,401)
                response=await client.get("/api/refresh/status",headers={"X-API-Key":"health-test-key"})
                self.assertIn("source_health",response.json())
                public=(await client.get("/healthz")).json()
                self.assertNotIn("source_health",public)
                self.assertNotIn("source_health",public["pipeline_status"])

T0, T1, T2, T3 = ("2026-12-08T01:00:00+00:00", "2026-12-08T02:00:00+00:00",
                  "2026-12-08T03:00:00+00:00", "2026-12-08T04:00:00+00:00")
STAGES = ("discovery", "transport", "admission", "curation", "generation")


class StageHealthTests(unittest.TestCase):
    """TP29: recorded, sanitized stage health. Reads never fetch or call a model."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-stage-health-")
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def states(self, snapshot):
        return {k: v["state"] for k, v in snapshot["stages"].items()}

    def test_vocabulary_is_closed_and_exact(self):
        self.assertEqual(availability.STAGE_NAMES, STAGES)
        self.assertEqual(availability.STAGE_STATES, {
            "never_checked", "unfinished", "unready", "valid_empty", "partial",
            "unavailable", "healthy", "cancelled", "unknown"})
        for snap in (availability.empty_source_health(), availability._empty_legacy_source_health()):
            self.assertEqual(tuple(snap["stages"]), STAGES)
            for entry in snap["stages"].values():
                self.assertEqual(entry, {"state": "never_checked", "reason": None,
                                         "checked_at": None, "run_id": None})

    def test_unknown_state_reason_stage_and_extra_fields_fail_closed(self):
        base = availability.empty_source_health()
        for state, reason in (("great", None), ("healthy", "https://x.test/?k=v"), (["healthy"], None),
                              ("healthy", "budget_limited"), ("valid_empty", "unready_profile"),
                              ("healthy", ["none"]), (None, None)):
            snap = availability.record_stage_outcome(base, "run-1", T0, "transport", state, reason, completed=True)
            entry = snap["stages"]["transport"]
            self.assertEqual((entry["state"], entry["reason"]), ("unknown", None), (state, reason))
            self.assertEqual(snap["historical"]["stages"]["transport"], "never_checked")
        # Unknown stage names and bad run ids leave the snapshot unchanged.
        self.assertEqual(availability.record_stage_outcome(base, "run-1", T0, "bogus", "healthy", None, completed=True), base)
        self.assertEqual(availability.record_stage_outcome(base, "bad id!", T0, "transport", "healthy", None, completed=True), base)
        # 'none' is the safe empty reason and is stored as None.
        ok = availability.record_stage_outcome(base, "run-1", T0, "transport", "healthy", "none", completed=True)
        self.assertEqual(ok["stages"]["transport"]["reason"], None)
        self.assertEqual(ok["stages"]["transport"]["state"], "healthy")

    def test_unready_profile_and_permission_never_become_valid_empty_or_healthy(self):
        base = availability.empty_source_health()
        for reason in ("unready_profile", "missing_permission", "source_not_ready", "interrupted", "timeout", "cancelled"):
            for state in ("valid_empty", "healthy"):
                snap = availability.record_stage_outcome(base, "run-1", T0, "discovery", state, reason, completed=True)
                self.assertEqual(snap["stages"]["discovery"]["state"], "unknown", (state, reason))
                self.assertNotIn(snap["historical"]["stages"]["discovery"], ("valid_empty", "healthy"))
        snap = availability.record_stage_outcome(base, "run-1", T0, "discovery", "unready", "unready_profile", completed=True)
        self.assertEqual(snap["stages"]["discovery"]["state"], "unready")
        self.assertEqual(snap["stages"]["discovery"]["reason"], "unready_profile")
        self.assertEqual(snap["historical"]["stages"]["discovery"], "never_checked")  # unready checked nothing
        prior = availability.record_stage_outcome(base, "run-0", T0, "discovery", "healthy", None, completed=True)
        later = availability.record_stage_outcome(prior, "run-1", T1, "discovery", "unready", "missing_permission", completed=True)
        self.assertEqual(later["historical"], prior["historical"])
        self.assertEqual(later["stages"]["discovery"]["state"], "unready")
        self.assertEqual(later["latest"]["stages"]["discovery"], "unready")
        # Hand-edited stored files are re-validated, not trusted.
        stored = dict(snap)
        stored["stages"] = {**snap["stages"], "discovery": {
            "state": "valid_empty", "reason": "missing_permission", "checked_at": T0, "run_id": "run-1"}}
        self.assertEqual(availability.sanitize_source_health(stored)["stages"]["discovery"]["state"], "unknown")

    def test_never_checked_unfinished_and_cancelled_are_distinct(self):
        base = availability.empty_source_health()
        started = availability.record_stage_outcome(base, "run-1", T0, "discovery", "unfinished", None, completed=False)
        self.assertEqual(self.states(started), {**dict.fromkeys(STAGES, "never_checked"), "discovery": "unfinished"})
        cancelled = availability.finish_stage_attempt(started, "run-1", T1, "cancelled")
        self.assertEqual(cancelled["stages"]["discovery"]["state"], "cancelled")
        self.assertEqual(cancelled["stages"]["discovery"]["reason"], "cancelled")
        self.assertEqual(cancelled["stages"]["transport"]["state"], "never_checked")
        self.assertEqual(cancelled["latest"]["status"], "cancelled")
        self.assertEqual(cancelled["latest"]["finished_at"], T1)
        interrupted = availability.finish_stage_attempt(started, "run-1", T1, "interrupted")
        self.assertEqual((interrupted["stages"]["discovery"]["state"], interrupted["stages"]["discovery"]["reason"]),
                         ("unfinished", "interrupted"))
        timeout = availability.finish_stage_attempt(started, "run-1", T1, "timeout")
        self.assertEqual(timeout["stages"]["discovery"]["reason"], "timeout")
        self.assertEqual(len({cancelled["stages"]["discovery"]["state"], interrupted["stages"]["transport"]["state"]}), 2)
        # A completed attempt cannot hide a stage that never finished.
        self.assertEqual(availability.finish_stage_attempt(started, "run-1", T1, "completed")["stages"]["discovery"]["state"], "unknown")
        # Nothing unfinished/cancelled is ever a completed check.
        self.assertEqual(started["historical"]["stages"]["discovery"], "never_checked")
        self.assertEqual(cancelled["historical"]["stages"]["discovery"], "never_checked")

    def test_historical_is_not_overwritten_by_newer_cancelled_or_failed_attempt(self):
        snap = availability.empty_source_health()
        for stage in STAGES[:4]:
            snap = availability.record_stage_outcome(snap, "run-1", T0, stage, "healthy", None, completed=True)
        snap = availability.record_stage_outcome(snap, "run-1", T0, "generation", "healthy", None, completed=True)
        snap = availability.finish_stage_attempt(snap, "run-1", T0, "completed")
        before = snap["historical"]
        self.assertEqual(before["checked_at"], T0)
        self.assertEqual(before["run_id"], "run-1")
        self.assertEqual(set(before["stages"].values()), {"healthy"})
        self.assertEqual(snap["latest"]["status"], "completed")
        # Newer attempt starts discovery then is cancelled.
        newer = availability.record_stage_outcome(snap, "run-2", T2, "discovery", "unfinished", None, completed=False)
        newer = availability.finish_stage_attempt(newer, "run-2", T3, "cancelled")
        self.assertEqual(newer["historical"], before)
        self.assertEqual(newer["latest"]["run_id"], "run-2")
        self.assertEqual(newer["latest"]["status"], "cancelled")
        self.assertEqual(newer["latest"]["stages"]["discovery"], "cancelled")
        self.assertEqual(newer["latest"]["stages"]["transport"], "never_checked")
        self.assertEqual(newer["stages"]["discovery"]["run_id"], "run-2")
        # A newer failed attempt likewise leaves the last completed check alone.
        failed = availability.record_stage_outcome(snap, "run-3", T2, "transport", "unfinished", None, completed=False)
        failed = availability.finish_stage_attempt(failed, "run-3", T3, "failed")
        self.assertEqual(failed["historical"], before)
        self.assertEqual(failed["latest"]["status"], "failed")
        self.assertEqual(failed["stages"]["transport"]["state"], "unfinished")
        # A late finish for a superseded run is ignored.
        self.assertEqual(availability.finish_stage_attempt(failed, "run-2", T3, "cancelled"), failed)
        # Corrupted history cannot claim an unfinished/cancelled completed check.
        tampered = json.loads(json.dumps(failed))
        tampered["historical"]["stages"]["discovery"] = "cancelled"
        tampered["historical"]["stages"]["transport"] = "unfinished"
        restored = availability.sanitize_source_health(tampered)["historical"]["stages"]
        self.assertEqual((restored["discovery"], restored["transport"]), ("unknown", "unknown"))

    def test_generation_failure_keeps_source_stage_states_intact(self):
        snap = availability.empty_source_health()
        for stage in STAGES[:4]:
            snap = availability.record_stage_outcome(snap, "run-1", T0, stage, "healthy", None, completed=True)
        before = json.loads(json.dumps(snap))
        failed = availability.record_stage_outcome(snap, "run-1", T1, "generation", "unavailable", "generation_failed", completed=True)
        audio = availability.record_stage_outcome(failed, "run-1", T1, "generation", "partial", "audio_unavailable", completed=True)
        self.assertEqual(snap, before)  # never mutates its input
        for stage in STAGES[:4]:
            self.assertEqual(failed["stages"][stage], before["stages"][stage])
        self.assertEqual((failed["stages"]["generation"]["state"], failed["stages"]["generation"]["reason"]),
                         ("unavailable", "generation_failed"))
        self.assertEqual(audio["stages"]["generation"]["reason"], "audio_unavailable")
        # Generation-owned reasons cannot be attached to a source stage.
        for reason in ("generation_failed", "audio_unavailable", "publication_failed"):
            bad = availability.record_stage_outcome(snap, "run-1", T1, "transport", "unavailable", reason, completed=True)
            self.assertEqual(bad["stages"]["transport"]["state"], "unknown")
        self.assertEqual(availability.sanitize_source_health(failed), failed)  # idempotent

    def test_sanitization_of_secrets_urls_and_bodies(self):
        base = availability.empty_source_health()
        stored = json.loads(json.dumps(base))
        stored["stages"]["transport"] = {
            "state": "unavailable", "reason": "https://user:pw@feed.test/a?token=SECRET_SENTINEL#frag",
            "checked_at": T0, "run_id": "run-1", "body": "<html>SECRET_SENTINEL</html>"}
        stored["stages"]["admission"] = {"state": "healthy", "reason": None, "checked_at": "https://x.test/?k=SECRET_SENTINEL",
                                         "run_id": "https://x.test/?k=SECRET_SENTINEL"}
        stored["stages"]["curation"] = "SECRET_SENTINEL"
        stored["stages"]["bogus_stage"] = {"state": "healthy"}
        stored["latest"] = {"run_id": "SECRET_SENTINEL/../x", "status": "https://x.test/?k=SECRET_SENTINEL",
                            "finished_at": "SECRET_SENTINEL", "stages": {"discovery": "SECRET_SENTINEL", "extra": "healthy"}}
        stored["historical"] = {"run_id": "run-1", "checked_at": "SECRET_SENTINEL",
                                "stages": {"discovery": "healthy", "transport": ["x"]},
                                "stage_checked_at": {"discovery": "not a time"}, "body": "SECRET_SENTINEL"}
        restored = availability.sanitize_source_health(stored)
        self.assertNotIn("SECRET_SENTINEL", json.dumps(restored))
        self.assertNotIn("bogus_stage", restored["stages"])
        self.assertEqual(restored["stages"]["transport"], {"state": "unknown", "reason": None, "checked_at": T0, "run_id": "run-1"})
        self.assertEqual(restored["stages"]["admission"]["checked_at"], None)
        self.assertEqual(restored["stages"]["admission"]["run_id"], None)
        self.assertEqual(restored["stages"]["curation"]["state"], "unknown")
        self.assertEqual(restored["latest"]["status"], "unknown")
        self.assertEqual(restored["latest"]["stages"]["discovery"], "unknown")
        self.assertEqual(restored["historical"]["stages"]["transport"], "unknown")
        self.assertIsNone(restored["historical"]["stage_checked_at"]["discovery"])
        with patch.dict(os.environ, {"API_SECRET_KEY": "stage-secret-sentinel"}):
            snap = availability.record_stage_outcome(base, "stage-secret-sentinel", T0, "discovery", "healthy", None, completed=True)
            self.assertEqual(snap, availability.sanitize_source_health(base))
            stored["stages"]["discovery"] = {"state": "healthy", "reason": None, "checked_at": T0, "run_id": "stage-secret-sentinel"}
            self.assertNotIn("stage-secret-sentinel", json.dumps(availability.sanitize_source_health(stored)))

    def test_old_snapshots_without_stages_load_with_never_checked_stages(self):
        legacy = availability.build_source_health(diagnostics(), "legacy-run", "2026-10-28T00:00:00+00:00")
        current = availability.empty_source_health()
        for snapshot in (legacy, current):
            stored = {k: v for k, v in snapshot.items() if k not in ("stages", "latest", "historical")}
            (self.root / "latest_source_health.json").write_text(json.dumps(stored))
            restored = availability.load_source_health(str(self.root))
            self.assertEqual(restored, snapshot)
            self.assertEqual(set(self.states(restored).values()), {"never_checked"})
            self.assertEqual(restored["latest"], {"run_id": None, "status": None, "finished_at": None,
                                                  "stages": dict.fromkeys(STAGES, "never_checked")})
            self.assertIsNone(restored["historical"]["checked_at"])
        self.assertEqual(restored["status"], "not_checked")
        self.assertEqual(legacy["status"], "healthy")
        # Pre-existing fields are untouched by the stage block.
        self.assertEqual({k: v for k, v in legacy.items() if k not in ("stages", "latest", "historical")},
                         {k: v for k, v in availability.sanitize_source_health(legacy).items()
                          if k not in ("stages", "latest", "historical")})

    def test_oversized_or_malformed_snapshot_is_unknown_with_unknown_stages(self):
        path = self.root / "latest_source_health.json"
        path.write_text(" " * (availability.MAX_HEALTH_BYTES + 1))
        loaded = availability.load_source_health(str(self.root))
        self.assertEqual(loaded["status"], "unknown")
        self.assertEqual(set(self.states(loaded).values()), {"unknown"})
        path.write_text("[1,2,3]")
        self.assertEqual(set(self.states(availability.load_source_health(str(self.root))).values()), {"unknown"})
        path.write_text(json.dumps({**availability.empty_source_health(), "stages": "oops"}))
        self.assertEqual(set(self.states(availability.load_source_health(str(self.root))).values()), {"unknown"})

    def test_stage_block_is_bounded_and_save_load_round_trip_is_private(self):
        snap = availability.empty_source_health()
        for i, stage in enumerate(STAGES):
            snap = availability.record_stage_outcome(snap, f"run-{i}", T0, stage, "healthy", None, completed=True)
        snap = availability.record_stage_outcome(snap, "r" * 500, T1, "curation", "healthy", None, completed=True)
        self.assertEqual(snap["latest"]["run_id"], "run-4")
        snap = availability.record_stage_outcome(snap, "run-5", T1, "curation", "partial", "budget_limited", completed=True)
        availability.save_source_health(str(self.root), snap)
        path = self.root / "latest_source_health.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertLess(path.stat().st_size, availability.MAX_HEALTH_BYTES)
        self.assertEqual(availability.load_source_health(str(self.root)), snap)
        self.assertEqual(snap["historical"]["stages"]["curation"], "partial")
        self.assertEqual(snap["historical"]["stages"]["discovery"], "healthy")
        self.assertEqual(snap["historical"]["run_id"], "run-5")

    def test_carry_stage_block_survives_a_rebuilt_snapshot(self):
        recorded = availability.record_stage_outcome(availability.empty_source_health(), "run-1", T0,
                                                     "discovery", "unready", "unready_profile", completed=True)
        rebuilt = availability.build_source_health(diagnostics(), "run-2", T1, previous=recorded)
        self.assertEqual(rebuilt["stages"], recorded["stages"])
        self.assertEqual(rebuilt["historical"], recorded["historical"])
        self.assertEqual(availability.build_source_health(diagnostics(), "run-2", T1)["stages"],
                         availability.empty_source_health()["stages"])

    def test_reconcile_of_dead_run_records_interrupted_and_keeps_historical(self):
        from src import run_coordinator as coordinator_module
        from src.operations import OperationEvent
        from src.state_store import StateStore
        state_root = self.root / "state"
        with StateStore.create(state_root):
            pass
        (self.root / "episodes").mkdir()
        prior = availability.empty_source_health()
        for stage in STAGES[:4]:
            prior = availability.record_stage_outcome(prior, "run-prior", T0, stage, "healthy", None, completed=True)
        prior = availability.finish_stage_attempt(prior, "run-prior", T0, "completed")
        availability.save_source_health(str(self.root), prior)
        intent = OperationEvent.build("run", "run-dead", "intent", {"run_id": "run-dead", "trigger": "manual"},
                                      component="scheduler")
        with StateStore.open(state_root) as store:
            self.assertTrue(store.claim_run("run-dead", "nonce-dead", "old-boot", 123, "old-start",
                                            {"trigger": "manual"}, intent_event=intent))
        with patch.object(coordinator_module, "_boot_id", return_value="boot-now"):
            result = coordinator_module.reconcile_unfinished_runs(self.root)
        self.assertEqual((result["status"], result["outcome"]), ("reconciled", "interrupted"))
        health = availability.load_source_health(str(self.root))
        self.assertEqual(health["latest"]["run_id"], "run-dead")
        self.assertEqual(health["latest"]["status"], "interrupted")
        self.assertEqual(health["latest"]["stages"]["discovery"], "unfinished")
        self.assertEqual(health["latest"]["stages"]["transport"], "never_checked")
        self.assertEqual((health["stages"]["discovery"]["state"], health["stages"]["discovery"]["reason"]),
                         ("unfinished", "interrupted"))
        self.assertEqual(health["historical"], prior["historical"])
        self.assertEqual(set(health["historical"]["stages"].values()) - {"never_checked"}, {"healthy"})

    def test_polling_stage_health_performs_no_network_or_work(self):
        snap = availability.record_stage_outcome(availability.empty_source_health(), "run-1", T0,
                                                 "discovery", "unready", "unready_profile", completed=True)
        availability.save_source_health(str(self.root), snap)
        import socket
        with patch.object(socket, "socket", side_effect=AssertionError("polling must not open sockets")), \
                patch.object(socket, "create_connection", side_effect=AssertionError("no network")), \
                patch.object(socket, "getaddrinfo", side_effect=AssertionError("no DNS")), \
                patch.object(main, "ingest_all_domains", AsyncMock(side_effect=AssertionError("no ingest"))):
            for _ in range(3):
                self.assertEqual(availability.load_source_health(str(self.root)), snap)

    def test_operation_event_records_closed_stage_vocabulary_only(self):
        from src import operations
        event = operations.source_stage_event("op-1", "generation", "unavailable", "generation_failed", run_id="run-1")
        event.validate()
        self.assertEqual((event.kind, event.duty, event.phase), ("source_detail", "diagnostic", "result"))
        self.assertEqual(event.fields, {"source_stage": "generation", "stage_state": "unavailable",
                                        "stage_reason": "generation_failed", "run_id": "run-1"})
        self.assertNotIn("stage_reason", operations.source_stage_event("op-1", "transport", "healthy", "none").fields)
        for args in (("op-1", "bogus", "healthy"), ("op-1", "transport", "great"),
                     ("op-1", "transport", "unavailable", "https://x.test/?k=v"),
                     ("op-1", "transport", "unavailable", "generation_failed")):
            with self.assertRaises(ValueError):
                operations.source_stage_event(*args)
        with self.assertRaises(ValueError):
            operations.source_stage_event("op-1", "transport", "healthy", run_id="sk-secret")


if __name__=="__main__":
    try: unittest.main()
    finally: _IMPORT_STORAGE.cleanup()
