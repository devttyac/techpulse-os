"""TP22 in-app audio route: auth, bounded Range, leases, zero synthesis, no RSS."""

import asyncio
import hashlib
import json
import os
import sqlite3
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
for entry in (str(ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

_IMPORT_STORAGE = tempfile.TemporaryDirectory(prefix="techpulse-audio-import-")
os.environ["STORAGE_DIR"] = _IMPORT_STORAGE.name
os.environ["GEMINI_API_KEY"] = ""
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
with patch("dotenv.load_dotenv"):
    from src import main

from src.state_store import StateStore
from src.tts_engine import render_episode_main_audio
import test_tts_measured_audio as fixtures  # noqa: E402  (reuses the TP21 audio fixtures)

KEY = "in-app-audio-suite-key"


def mp3(frames=40):
    return fixtures._make_mp3_bytes(frames)


async def render_main_audio(store, episode_id, version_tag="v1"):
    """Persist a real immutable main_audio artifact through the TP21 renderer."""
    script = fixtures._build_validated_script(episode_id=episode_id)
    segment = mp3(40)

    async def render(_text, _voice, out_path):
        Path(out_path).write_bytes(segment)

    async def concat(paths, out_path, _deadline):
        Path(out_path).write_bytes(b"".join(Path(p).read_bytes() for p in paths))

    outcome = await render_episode_main_audio(
        script, tts_pin_receipt=fixtures._approved_pin_receipt(), state_store=store,
        version_tag=version_tag, segment_renderer=render, audio_concatenator=concat)
    assert outcome.audio_available, outcome.failure_reason
    return outcome.artifact


class AudioRouteBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-audio-")
        self.root = Path(self.tmp.name)
        (self.root / "episodes").mkdir()
        (self.root / "audio").mkdir()
        self.state_root = self.root / "state"
        patches = [patch.object(main, name, value) for name, value in {
            "STORAGE_DIR": str(self.root), "EPISODES_DIR": str(self.root / "episodes"),
            "AUDIO_DIR": str(self.root / "audio")}.items()]
        patches.append(patch.dict(os.environ, {"API_SECRET_KEY": KEY, "GEMINI_API_KEY": ""}))
        patches.append(patch.object(main, "generate_episode_podcast_audio",
                                    AsyncMock(side_effect=AssertionError("read must not synthesize"))))
        patches.append(patch("src.tts_engine.generate_segment_audio",
                             AsyncMock(side_effect=AssertionError("read must not synthesize"))))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.tmp.cleanup)
        with StateStore.create(self.state_root) as store:
            self.artifact = await render_main_audio(store, "ep-204")
            store.publish_episode(
                "ep-204", [self.artifact.artifact_id], ["cov-ep-204"],
                {"id": "ep-204", "audio": {"status": "available",
                                           "artifact_id": self.artifact.artifact_id,
                                           "reason": None}})
            self.audio = store.read_artifact(self.artifact.artifact_id)[0]
            self.blob = store.artifact_file(self.artifact.artifact_id)

    def client(self, key=KEY, **kwargs):
        headers = {"X-API-Key": key} if key else {}
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                 base_url="http://test", headers=headers, **kwargs)

    def lease_count(self):
        with StateStore.open(self.state_root) as store:
            return store._db.execute("SELECT COUNT(*) FROM lifecycle_leases").fetchone()[0]


class ManagedAudioTests(AudioRouteBase):
    async def test_committed_main_audio_streams_exact_bytes_with_range_headers(self):
        async with self.client() as client:
            full = await client.get("/audio/ep-204.mp3")
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.content, self.audio)
        self.assertEqual(full.headers["accept-ranges"], "bytes")
        self.assertEqual(full.headers["content-type"], "audio/mpeg")
        self.assertEqual(full.headers["content-length"], str(len(self.audio)))
        self.assertEqual(hashlib.sha256(full.content).hexdigest(), self.artifact.content_sha256)
        self.assertEqual(self.lease_count(), 0)

    async def test_bounded_byte_ranges_return_206_and_416(self):
        size = len(self.audio)
        async with self.client() as client:
            first = await client.get("/audio/ep-204.mp3", headers={"Range": "bytes=10-19"})
            suffix = await client.get("/audio/ep-204.mp3", headers={"Range": "bytes=-25"})
            open_ended = await client.get("/audio/ep-204.mp3", headers={"Range": f"bytes={size - 5}-"})
            clipped = await client.get("/audio/ep-204.mp3", headers={"Range": f"bytes=0-{size * 10}"})
            with patch.object(main, "MAX_AUDIO_RANGE_BYTES", 64):
                capped = await client.get("/audio/ep-204.mp3", headers={"Range": "bytes=0-"})
            refusals = {}
            for header in ("bytes=0-1,5-9", "items=0-5", f"bytes={size}-", "bytes=9-3", "bytes=-0",
                           "bytes=-", "bytes=x-y", "bytes=0-5; evil"):
                refusals[header] = await client.get("/audio/ep-204.mp3", headers={"Range": header})
        self.assertEqual((first.status_code, first.content), (206, self.audio[10:20]))
        self.assertEqual(first.headers["content-range"], f"bytes 10-19/{size}")
        self.assertEqual((suffix.status_code, suffix.content), (206, self.audio[-25:]))
        self.assertEqual(open_ended.content, self.audio[-5:])
        self.assertEqual(clipped.headers["content-range"], f"bytes 0-{size - 1}/{size}")
        self.assertEqual((capped.status_code, len(capped.content)), (206, 64))
        self.assertEqual(capped.headers["content-range"], f"bytes 0-63/{size}")
        for header, response in refusals.items():
            self.assertEqual(response.status_code, 416, header)
            self.assertEqual(response.headers["content-range"], f"bytes */{size}")
            self.assertEqual(response.headers["accept-ranges"], "bytes")
        self.assertEqual(self.lease_count(), 0)

    async def test_lifecycle_lease_is_held_while_reading_and_always_released(self):
        seen = []
        original = main.verify_decoded_audio_bytes

        def spy(*args, **kwargs):
            seen.append(self.lease_count())
            return original(*args, **kwargs)

        with patch.object(main, "verify_decoded_audio_bytes", spy):
            async with self.client() as client:
                self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 200)
        self.assertEqual(seen, [1], "the committed artifact must be leased during the read")
        self.assertEqual(self.lease_count(), 0)
        with patch.object(main, "verify_decoded_audio_bytes", side_effect=OSError("boom")):
            async with self.client() as client:
                self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 404)
        self.assertEqual(self.lease_count(), 0, "a failed read releases its lease")

    async def test_corrupt_or_missing_committed_bytes_are_unavailable_without_repair(self):
        original = self.blob.read_bytes()
        try:
            self.blob.write_bytes(b"corrupt" * 400)
            async with self.client() as client:
                response = await client.get("/audio/ep-204.mp3")
            self.assertEqual(response.status_code, 404)
            self.assertEqual(self.blob.read_bytes(), b"corrupt" * 400, "no repair or promotion on read")
            self.blob.unlink()
            async with self.client() as client:
                self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 404)
            self.assertFalse(self.blob.exists())
        finally:
            self.blob.write_bytes(original)
        self.assertEqual(self.lease_count(), 0)

    async def test_file_system_audio_cannot_stand_in_for_missing_committed_audio(self):
        (self.root / "audio" / "ep-204.mp3").write_bytes(self.audio)
        (self.root / "episodes" / "ep-204.json").write_text(json.dumps({
            "id": "ep-204", "audio_url": "/audio/ep-204.mp3",
            "audio_availability": {"podcast": {"status": "available"}}}))
        self.blob.unlink()
        async with self.client() as client:
            self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 404)

    async def test_domain_audio_is_rejected_for_managed_and_manifested_episodes(self):
        (self.root / "audio" / "ep-204-ai.mp3").write_bytes(self.audio)
        (self.root / "episodes" / "ep-204.json").write_text(json.dumps({
            "id": "ep-204", "domain_audio": {"ai": "/audio/ep-204-ai.mp3"},
            "content_availability": {"domains": {"ai": {"status": "available"}}},
            "audio_availability": {"domains": {"ai": {"status": "available"}}}}))
        manifested = {"id": "ep-300", "story_manifest": {"schema_version": 1},
                      "domain_audio": {"ai": "/audio/ep-300-ai.mp3"},
                      "content_availability": {"domains": {"ai": {"status": "available"}}},
                      "audio_availability": {"domains": {"ai": {"status": "available"}}}}
        (self.root / "episodes" / "ep-300.json").write_text(json.dumps(manifested))
        (self.root / "audio" / "ep-300-ai.mp3").write_bytes(self.audio)
        async with self.client() as client:
            self.assertEqual((await client.get("/audio/ep-204-ai.mp3")).status_code, 404)
            self.assertEqual((await client.get("/audio/ep-300-ai.mp3")).status_code, 404)

    async def test_unavailable_audio_metadata_never_streams(self):
        with StateStore.open(self.state_root) as store:
            store.put_artifact("summary-ep-205", "episode-summary-v1", b"summary",
                               {"kind": "summary"})
            store.publish_episode("ep-205", ["summary-ep-205"], ["cov-ep-205"],
                                  {"id": "ep-205", "audio": {"status": "unavailable",
                                                             "artifact_id": None,
                                                             "reason": "audio_not_generated"}})
            store.publish_episode("ep-206", [self.artifact.artifact_id], ["cov-ep-206"],
                                  {"id": "ep-206", "audio": {"status": "available",
                                                             "artifact_id": self.artifact.artifact_id,
                                                             "reason": None}})
        async with self.client() as client:
            self.assertEqual((await client.get("/audio/ep-205.mp3")).status_code, 404)
            # Another episode may not claim ep-204's artifact.
            self.assertEqual((await client.get("/audio/ep-206.mp3")).status_code, 404)
            self.assertEqual((await client.get("/audio/ep-999.mp3")).status_code, 404)
            self.assertEqual((await client.get("/audio/../state/x.mp3")).status_code, 404)
            self.assertEqual((await client.get("/audio/ep-204.wav")).status_code, 404)

    async def test_managed_episode_takes_precedence_over_a_same_id_file(self):
        (self.root / "audio" / "ep-204.mp3").write_bytes(mp3(10))
        (self.root / "episodes" / "ep-204.json").write_text(json.dumps({"id": "ep-204"}))
        async with self.client() as client:
            body = (await client.get("/audio/ep-204.mp3")).content
        self.assertEqual(body, self.audio)


    async def test_oversized_range_digits_are_416_never_a_server_error(self):
        size = len(self.audio)
        giant = "9" * 5000
        headers = [f"bytes={giant}-", f"bytes=0-{giant}", f"bytes=-{giant}", f"bytes={giant}-{giant}",
                   "bytes=" + "1" * 20 + "-", "bytes=0-" + "1" * 20, "bytes=-" + "1" * 20]
        async with self.client() as client:
            for header in headers:
                response = await client.get("/audio/ep-204.mp3", headers={"Range": header})
                self.assertEqual(response.status_code, 416, header[:30])
                self.assertEqual(response.headers["content-range"], f"bytes */{size}")
            # A 19-digit end is still a valid, clipped range.
            clipped = await client.get("/audio/ep-204.mp3", headers={"Range": "bytes=0-" + "9" * 19})
            suffix = await client.get("/audio/ep-204.mp3", headers={"Range": "bytes=-" + "9" * 19})
        self.assertEqual((clipped.status_code, clipped.content), (206, self.audio))
        self.assertEqual((suffix.status_code, suffix.content), (206, self.audio))
        self.assertEqual(main._parse_audio_range("bytes=0-1", 0 if False else size), (0, 1))
        with patch.object(main, "_RANGE_RE", main.re.compile(r"bytes=([0-9]*)-([0-9]*)\Z")):
            with self.assertRaises(main._RangeNotSatisfiable):
                main._parse_audio_range(f"bytes={'9' * 5000}-", size)

    async def test_locked_or_failing_store_is_503_with_retry_and_no_leaked_lease(self):
        locked = sqlite3.OperationalError("database is locked")
        async with self.client() as client:
            with patch.object(StateStore, "open", side_effect=locked):
                response = await client.get("/audio/ep-204.mp3")
            self.assertEqual((response.status_code, response.headers.get("retry-after")), (503, "5"))
            with patch.object(StateStore, "episode", side_effect=locked):
                self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 503)
            with patch.object(StateStore, "read_artifact", side_effect=locked):
                self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 503)
            with patch.object(StateStore, "acquire_lifecycle_lease", side_effect=locked):
                self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 503)
            # a failing lease release is logged, never turned into a 500 or a stale handle
            with patch.object(StateStore, "release_lifecycle_lease", side_effect=locked):
                self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 200)
        with StateStore.open(self.state_root) as store:
            store._db.execute("DELETE FROM lifecycle_leases")
            store._db.commit()
        async with self.client() as client:
            self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 200)
        self.assertEqual(self.lease_count(), 0)


class AudioAuthTests(AudioRouteBase):
    async def test_audio_requires_credentials_when_a_key_is_configured(self):
        async with self.client(key=None) as anonymous:
            self.assertEqual((await anonymous.get("/audio/ep-204.mp3")).status_code, 401)
        async with self.client(key="wrong-key") as wrong:
            self.assertEqual((await wrong.get("/audio/ep-204.mp3")).status_code, 401)
        async with self.client() as client:
            self.assertEqual((await client.get("/audio/ep-204.mp3")).status_code, 200)

    async def test_admin_session_cookie_authorizes_safe_audio_reads_only(self):
        class Service:
            def __init__(self, _root):
                pass

            def validate_session(self, token):
                return (object(), "csrf") if token == "valid-session" else None

        with patch.object(main, "AdminAuthService", Service), patch.object(
                main, "is_security_acceptance_active", return_value=True):
            async with self.client(key=None, cookies={main.SESSION_COOKIE_NAME: "valid-session"}) as admin:
                self.assertEqual((await admin.get("/audio/ep-204.mp3")).status_code, 200)
                self.assertEqual((await admin.post("/api/settings", json={})).status_code, 403,
                                 "cookie without Origin/CSRF never authorizes mutating /api/* writes")
                self.assertEqual((await admin.get("/api/episodes")).status_code, 200,
                                 "valid sole-admin session authorizes safe /api/* reads")
            async with self.client(key=None, cookies={main.SESSION_COOKIE_NAME: "forged"}) as forged:
                self.assertEqual((await forged.get("/audio/ep-204.mp3")).status_code, 401)
                self.assertEqual((await forged.get("/api/episodes")).status_code, 401)
        with patch.object(main, "AdminAuthService", Service), patch.object(
                main, "is_security_acceptance_active", return_value=False):
            async with self.client(key=None, cookies={main.SESSION_COOKIE_NAME: "valid-session"}) as admin:
                self.assertEqual((await admin.get("/audio/ep-204.mp3")).status_code, 401,
                                 "unaccepted security state fails closed")

    async def test_session_validation_errors_fail_closed(self):
        service = MagicMock()
        service.return_value.validate_session.side_effect = RuntimeError("store down")
        with patch.object(main, "AdminAuthService", service), patch.object(
                main, "is_security_acceptance_active", return_value=True):
            async with self.client(key=None, cookies={main.SESSION_COOKIE_NAME: "valid-session"}) as admin:
                self.assertEqual((await admin.get("/audio/ep-204.mp3")).status_code, 401)


class RetiredPodcastRssTests(AudioRouteBase):
    async def test_feed_is_gone_not_the_single_page_app(self):
        async with self.client(key=None) as client:
            for path in ("/feed.xml", "/feed.xml?x=1"):
                response = await client.get(path)
                self.assertIn(response.status_code, (404, 410))
                self.assertNotIn("<html", response.text.lower())
                self.assertNotIn("<rss", response.text.lower())
                self.assertNotIn("enclosure", response.text.lower())
        self.assertFalse(hasattr(main, "generate_markdown_content"))
        self.assertFalse(hasattr(main, "sanitize_existing_episodes"))


class LegacyRetainedAudioTests(AudioRouteBase):
    async def test_unmanifested_domain_clip_stays_readable_but_manifested_one_is_not(self):
        clip = mp3(60)
        (self.root / "audio" / "ep-998-ai.mp3").write_bytes(clip)
        base = {"id": "ep-998", "duration": "00:00", "domain_audio": {"ai": "/audio/ep-998-ai.mp3"},
                "content_availability": {"domains": {"ai": {"status": "available"}}},
                "audio_availability": {"domains": {"ai": {"status": "available"}}}}
        path = self.root / "episodes" / "ep-998.json"
        path.write_text(json.dumps(base))
        async with self.client() as client:
            self.assertEqual((await client.get("/audio/ep-998-ai.mp3")).status_code, 200)
            ranged = await client.get("/audio/ep-998-ai.mp3", headers={"Range": "bytes=0-9"})
            self.assertEqual((ranged.status_code, ranged.content), (206, clip[:10]))
            path.write_text(json.dumps({**base, "story_manifest": {"schema_version": 1}}))
            self.assertEqual((await client.get("/audio/ep-998-ai.mp3")).status_code, 404)


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        _IMPORT_STORAGE.cleanup()
