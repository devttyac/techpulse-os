"""End-to-end ASGI tests for PR A: sole-admin + MFA cutover on /api/* and /healthz."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

from src import main as app_main
from src.auth import (
    SESSION_COOKIE_NAME,
    AdminAuthService,
    compute_totp,
    totp_step_for_time,
)


HTTPS_ORIGIN = "https://techpulse.example.test"
BOOTSTRAP_TOKEN = "bootstrap-token-for-pra-cutover-only"
MFA_KEY_HEX = "11" * 32
ADMIN_USER = "soleadmin"
ADMIN_PASS = "Correct-Horse-Battery-Staple-2026!"


class SoleAdminApiCutoverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="tp-pra-cutover-")
        self.storage = Path(self.tmpdir)
        (self.storage / "episodes").mkdir(parents=True, exist_ok=True)
        (self.storage / "audio").mkdir(parents=True, exist_ok=True)
        self.prev_storage = app_main.STORAGE_DIR
        self.prev_episodes = app_main.EPISODES_DIR
        self.prev_audio = app_main.AUDIO_DIR
        app_main.STORAGE_DIR = str(self.storage)
        app_main.EPISODES_DIR = str(self.storage / "episodes")
        app_main.AUDIO_DIR = str(self.storage / "audio")
        self.env_patch = patch.dict(
            os.environ,
            {
                "API_SECRET_KEY": "",
                "HOST_URL": HTTPS_ORIGIN,
                "TECHPULSE_AUTH_SECURITY_ACCEPTED": "true",
                "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
                "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
                "TECHPULSE_PRIVATE_HTTP_OPT_IN": "0",
                "TRUSTED_PROXIES": "",
            },
            clear=False,
        )
        self.env_patch.start()
        AdminAuthService(str(self.storage)).initialize_fresh_marker()

    def tearDown(self):
        self.env_patch.stop()
        app_main.STORAGE_DIR = self.prev_storage
        app_main.EPISODES_DIR = self.prev_episodes
        app_main.AUDIO_DIR = self.prev_audio
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_main.app),
            base_url=HTTPS_ORIGIN,
        )

    async def test_setup_session_csrf_origin_mfa_and_proxy_enforcement(self):
        async with self._client() as c:
            # Before admin setup, fresh install status reports setup_open=True.
            st = await c.get("/auth/status")
            self.assertEqual(st.status_code, 200, st.text)
            self.assertTrue(st.json()["setup_open"])

            # Complete sole-admin setup (no API_SECRET_KEY set anywhere).
            setup = await c.post(
                "/auth/setup",
                headers={"Origin": HTTPS_ORIGIN},
                json={
                    "username": ADMIN_USER,
                    "password": ADMIN_PASS,
                    "bootstrap_token": BOOTSTRAP_TOKEN,
                },
            )
            self.assertEqual(setup.status_code, 200, setup.text)
            csrf = setup.json()["csrf_token"]
            cookie_val = c.cookies.get(SESSION_COOKIE_NAME)
            self.assertTrue(cookie_val)

            # Unauthenticated read fails closed 401 once admin account exists (even with blank API_SECRET_KEY).
            unauth_client = self._client()
            try:
                r_unauth = await unauth_client.get("/api/episodes")
                self.assertEqual(r_unauth.status_code, 401)
                r_unauth_health = await unauth_client.get("/api/source-health")
                self.assertEqual(r_unauth_health.status_code, 401)
            finally:
                await unauth_client.aclose()

            # Authenticated GET works with session cookie alone.
            r_eps = await c.get("/api/episodes")
            self.assertEqual(r_eps.status_code, 200, r_eps.text)

            # Mutating /api/settings requires Origin AND X-CSRF-Token.
            settings_body = {
                "expected_revision": 0,
                "initialization": "fresh",
                "config": {
                    "max_episodes_retained": 14,
                    "cron_schedule": "0 6 * * *",
                    "timezone_id": "Asia/Singapore",
                    "chat_provider": "gemini",
                    "chat_model": "gemini-3.6-flash",
                },
            }
            self.assertEqual(
                (await c.post("/api/settings", json=settings_body)).status_code,
                403,
            )
            self.assertEqual(
                (await c.post("/api/settings", headers={"Origin": HTTPS_ORIGIN}, json=settings_body)).status_code,
                403,
            )
            self.assertEqual(
                (await c.post("/api/settings", headers={"Origin": "https://evil.example.test", "X-CSRF-Token": csrf}, json=settings_body)).status_code,
                403,
            )
            r_save = await c.post(
                "/api/settings",
                headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                json=settings_body,
            )
            self.assertEqual(r_save.status_code, 200, r_save.text)
            self.assertEqual(r_save.json()["revision"], 1)

            # Untrusted forwarding header rejected 403 on session-authenticated /api/* reads.
            r_proxy = await c.get("/api/episodes", headers={"X-Forwarded-For": "203.0.113.10"})
            self.assertEqual(r_proxy.status_code, 403, r_proxy.text)

            # Enroll and verify TOTP MFA, then logout and require MFA on next login.
            enroll = await c.post(
                "/auth/mfa/enroll",
                headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                json={"password": ADMIN_PASS},
            )
            self.assertEqual(enroll.status_code, 200, enroll.text)
            secret_b32 = enroll.json()["enrollment_secret"]
            totp_code = compute_totp(secret_b32, totp_step_for_time(time.time()))
            verify = await c.post(
                "/auth/mfa/verify",
                headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                json={"totp_code": totp_code},
            )
            self.assertEqual(verify.status_code, 200, verify.text)
            csrf = verify.json()["csrf_token"]

            logout = await c.post(
                "/auth/logout",
                headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
            )
            self.assertEqual(logout.status_code, 200, logout.text)

            # Password-only login now requires MFA.
            login_no_mfa = await c.post(
                "/auth/login",
                headers={"Origin": HTTPS_ORIGIN},
                json={"username": ADMIN_USER, "password": ADMIN_PASS},
            )
            self.assertEqual(login_no_mfa.status_code, 401, login_no_mfa.text)
            self.assertIn("mfa", login_no_mfa.text.lower())

            # Advance to next TOTP window to avoid replay rejection, then login with valid MFA.
            next_ts = time.time() + 30
            totp_next = compute_totp(secret_b32, totp_step_for_time(next_ts))
            with patch("src.auth.service.time.time", return_value=next_ts):
                login_mfa = await c.post(
                    "/auth/login",
                    headers={"Origin": HTTPS_ORIGIN},
                    json={"username": ADMIN_USER, "password": ADMIN_PASS, "totp_code": totp_next},
                )
            self.assertEqual(login_mfa.status_code, 200, login_mfa.text)
            self.assertEqual(login_mfa.json()["status"], "authenticated")
            self.assertTrue(login_mfa.json()["csrf_token"])

            # Fresh MFA-verified session authorizes /api/episodes and safe /audio/* reads.
            self.assertEqual((await c.get("/api/episodes")).status_code, 200)
            self.assertEqual((await c.get("/audio/ep-999999.mp3")).status_code, 404)

    async def test_healthz_counts_legacy_and_managed_episodes_without_double_count(self):
        state_root = self.storage / "state"
        state_root.mkdir(parents=True, exist_ok=True)
        legacy_file = self.storage / "episodes" / "ep-142.json"
        legacy_file.write_text(json.dumps({"id": "ep-142", "title": "Legacy"}), encoding="utf-8")

        async with self._client() as c:
            with patch.object(
                app_main,
                "list_managed_episode_summaries",
                return_value=({"ep-142": {}, "ep-143": {}}, {"ep-142", "ep-143"}),
            ):
                r = await c.get("/healthz")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["episodes_count"], 2)

    async def test_init_seed_data_initializes_fresh_marker_only_on_empty_install(self):
        with tempfile.TemporaryDirectory(prefix="tp-pra-empty-") as empty_dir:
            empty_path = Path(empty_dir)
            (empty_path / "episodes").mkdir()
            (empty_path / "audio").mkdir()
            prev_s, prev_e, prev_a = app_main.STORAGE_DIR, app_main.EPISODES_DIR, app_main.AUDIO_DIR
            try:
                app_main.STORAGE_DIR = str(empty_path)
                app_main.EPISODES_DIR = str(empty_path / "episodes")
                app_main.AUDIO_DIR = str(empty_path / "audio")
                app_main.init_seed_data()
                async with self._client() as c:
                    st = await c.get("/auth/status")
                    self.assertEqual(st.status_code, 200, st.text)
                    self.assertTrue(st.json()["setup_open"])
                    self.assertFalse(st.json()["account_configured"])
                    # Setup once, then ensure calling init_seed_data() again never reopens setup.
                    setup = await c.post(
                        "/auth/setup",
                        headers={"Origin": HTTPS_ORIGIN},
                        json={
                            "username": ADMIN_USER,
                            "password": ADMIN_PASS,
                            "bootstrap_token": BOOTSTRAP_TOKEN,
                        },
                    )
                    self.assertEqual(setup.status_code, 200, setup.text)
                    app_main.init_seed_data()
                    st2 = await c.get("/auth/status")
                    self.assertFalse(st2.json()["setup_open"])
                    self.assertTrue(st2.json()["account_configured"])
            finally:
                app_main.STORAGE_DIR, app_main.EPISODES_DIR, app_main.AUDIO_DIR = prev_s, prev_e, prev_a


if __name__ == "__main__":
    unittest.main()
