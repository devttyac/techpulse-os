"""TP24 tests for sole-admin bootstrap, session/UTC clocks, optional MFA, and transport/CSRF/proxy controls."""

import asyncio
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

_TMP_STORAGE = tempfile.mkdtemp(prefix="techpulse-tp24-test-")
os.environ["STORAGE_DIR"] = _TMP_STORAGE
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from src import main as app_main  # noqa: E402
from src.auth import (  # noqa: E402
    ABSOLUTE_TIMEOUT_SECONDS,
    IDLE_TIMEOUT_SECONDS,
    MAX_FAILED_ATTEMPTS,
    MAX_MFA_ATTEMPTS,
    RATE_WINDOW_SECONDS,
    RECOVERY_CODE_COUNT,
    SESSION_COOKIE_NAME,
    AdminAuthService,
    AuthIntegrityError,
    MfaCryptoError,
    MfaKeyError,
    compute_totp,
    constant_time_equals,
    decrypt_mfa_seed,
    encrypt_mfa_seed,
    generate_totp_secret,
    hash_password,
    load_mfa_encryption_key,
    resolve_transport_policy,
    totp_step_for_time,
    verify_password,
    verify_totp_code,
)
from src.lifecycle import measure_storage  # noqa: E402
from src.operations import OperationEvent  # noqa: E402
from src.settings import SettingsService  # noqa: E402


MFA_KEY_HEX = "01" * 32
OTHER_KEY_HEX = "02" * 32
BOOTSTRAP_TOKEN = "bootstrap-token-for-tp24-test-only"
ADMIN_PASS = "Correct-Horse-Battery-Staple-24!"
HTTPS_ORIGIN = "https://app.example.test"


class _CapturedLogs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(self.format(record))


class CryptoAndContractsTests(unittest.TestCase):
    def test_argon2id_hashing_and_constant_time_compare(self):
        digest = hash_password(ADMIN_PASS)
        self.assertTrue(digest.startswith("$argon2id$"))
        self.assertIn("m=65536,t=3,p=1", digest)
        self.assertTrue(verify_password(digest, ADMIN_PASS))
        self.assertFalse(verify_password(digest, "wrong-password"))
        self.assertFalse(verify_password(None, ADMIN_PASS))
        self.assertTrue(constant_time_equals("café", "café"))
        self.assertFalse(constant_time_equals("café", "cafe"))

    def test_rfc6238_totp_window_and_replay_rejection(self):
        secret = "JBSWY3DPEHPK3PXP"  # test-only RFC 4648 base32 fixture
        base_ts = 1_760_000_000.0
        step = totp_step_for_time(base_ts)
        code_prev = compute_totp(secret, step - 1)
        code_curr = compute_totp(secret, step)
        code_next = compute_totp(secret, step + 1)
        code_old = compute_totp(secret, step - 2)
        self.assertEqual(len(code_curr), 6)
        self.assertEqual(verify_totp_code(secret, code_prev, now=base_ts), step - 1)
        self.assertEqual(verify_totp_code(secret, code_curr, now=base_ts), step)
        self.assertEqual(verify_totp_code(secret, code_next, now=base_ts), step + 1)
        self.assertIsNone(verify_totp_code(secret, code_old, now=base_ts))
        self.assertIsNone(verify_totp_code(secret, code_curr, now=base_ts, min_valid_step=step))
        self.assertEqual(verify_totp_code(secret, code_next, now=base_ts, min_valid_step=step), step + 1)

    def test_aes_gcm_mfa_seed_encryption_aad_and_key_separation(self):
        with patch.dict(os.environ, {"TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX}, clear=False):
            key = load_mfa_encryption_key()
            self.assertEqual(len(key), 32)

        with patch.dict(
            os.environ,
            {
                "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
                "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": MFA_KEY_HEX,
            },
            clear=False,
        ):
            with self.assertRaises(MfaKeyError):
                load_mfa_encryption_key()

        with patch.dict(os.environ, {"TECHPULSE_MFA_ENCRYPTION_KEY": "too-short"}, clear=False):
            with self.assertRaises(MfaKeyError):
                load_mfa_encryption_key()

        # TP24-F07: stray non-base64 characters must be rejected rather than silently stripped.
        bad_b64 = "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=!"
        with patch.dict(os.environ, {"TECHPULSE_MFA_ENCRYPTION_KEY": bad_b64}, clear=False):
            with self.assertRaises(MfaKeyError):
                load_mfa_encryption_key()

        seed = generate_totp_secret()
        env1 = encrypt_mfa_seed(seed, key=bytes.fromhex(MFA_KEY_HEX), account_id="admin", purpose="totp_seed")
        env2 = encrypt_mfa_seed(seed, key=bytes.fromhex(MFA_KEY_HEX), account_id="admin", purpose="totp_seed")
        self.assertNotEqual(env1["nonce_b64"], env2["nonce_b64"])
        self.assertEqual(
            decrypt_mfa_seed(env1, key=bytes.fromhex(MFA_KEY_HEX), account_id="admin", purpose="totp_seed"),
            seed,
        )
        # TP24-F07: boolean v=True must fail exact integer check.
        bool_ver = dict(env1)
        bool_ver["v"] = True
        with self.assertRaises(MfaCryptoError):
            decrypt_mfa_seed(bool_ver, key=bytes.fromhex(MFA_KEY_HEX), account_id="admin", purpose="totp_seed")
        with self.assertRaises(MfaCryptoError):
            decrypt_mfa_seed(env1, key=bytes.fromhex(OTHER_KEY_HEX), account_id="admin", purpose="totp_seed")
        with self.assertRaises(MfaCryptoError):
            decrypt_mfa_seed(env1, key=bytes.fromhex(MFA_KEY_HEX), account_id="other", purpose="totp_seed")
        tampered = dict(env1)
        tampered["ciphertext_b64"] = ("B" if tampered["ciphertext_b64"][0] == "A" else "A") + tampered["ciphertext_b64"][1:]
        with self.assertRaises(MfaCryptoError):
            decrypt_mfa_seed(tampered, key=bytes.fromhex(MFA_KEY_HEX), account_id="admin", purpose="totp_seed")


class AdminAuthServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-auth-svc-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = {
            "HOST_URL": HTTPS_ORIGIN,
            "TECHPULSE_AUTH_SECURITY_ACCEPTED": "1",
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": OTHER_KEY_HEX,
        }

    def test_bootstrap_requires_durable_marker_atomicity_and_rejects_replay(self):
        svc = AdminAuthService(self.root)
        # Missing marker fails closed.
        self.assertFalse(svc.bootstrap_state(environ=self.env).setup_open)
        with self.assertRaises(AuthIntegrityError):
            svc.complete_bootstrap("admin", ADMIN_PASS, BOOTSTRAP_TOKEN, environ=self.env)

        state = svc.initialize_fresh_marker(now_epoch=1000.0, environ=self.env)
        self.assertTrue(state.setup_open)
        self.assertEqual(state.marker_state, "fresh_open")
        mode = stat.S_IMODE((self.root / "state" / "auth.sqlite3").stat().st_mode)
        self.assertEqual(mode, 0o600)

        # Simulated crash before commit leaves no partial account and keeps marker open.
        with patch.object(AdminAuthService, "_before_bootstrap_commit", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                svc.complete_bootstrap("admin", ADMIN_PASS, BOOTSTRAP_TOKEN, now_epoch=1005.0, environ=self.env)
        self.assertIsNone(svc.account_state())
        self.assertTrue(svc.bootstrap_state(environ=self.env).setup_open)

        # Wrong token fails closed.
        bad = svc.complete_bootstrap("admin", ADMIN_PASS, "wrong-token", now_epoch=1006.0, environ=self.env)
        self.assertFalse(bad.ok)
        self.assertTrue(svc.bootstrap_state(environ=self.env).setup_open)

        # Valid bootstrap succeeds and atomically closes marker.
        ok = svc.complete_bootstrap("admin", ADMIN_PASS, BOOTSTRAP_TOKEN, now_epoch=1010.0, environ=self.env)
        self.assertTrue(ok.ok)
        self.assertEqual(ok.status, "setup_complete")
        self.assertIsNotNone(ok.session_token)
        self.assertFalse(svc.bootstrap_state(environ=self.env).setup_open)

        # Replay of same bootstrap token fails closed even with token still in env.
        replay = svc.complete_bootstrap("other", ADMIN_PASS, BOOTSTRAP_TOKEN, now_epoch=1020.0, environ=self.env)
        self.assertFalse(replay.ok)
        self.assertEqual(replay.reason, "bootstrap_closed")

        # Re-initializing marker on existing auth volume fails closed.
        with self.assertRaises(AuthIntegrityError):
            svc.initialize_fresh_marker()

        # Storage accounting classifies auth.sqlite3 as audit_control.
        usage = measure_storage(self.root)
        self.assertGreater(usage["bytes_by_class"]["audit_control"], 0)

    def test_corrupt_or_missing_account_fails_closed_without_reopening_setup(self):
        svc = AdminAuthService(self.root)
        svc.initialize_fresh_marker(now_epoch=1000.0)
        svc.complete_bootstrap("admin", ADMIN_PASS, BOOTSTRAP_TOKEN, now_epoch=1010.0, environ=self.env)

        # Delete admin_account row directly to simulate lost account on closed marker.
        db = sqlite3.connect(self.root / "state" / "auth.sqlite3")
        db.execute("DELETE FROM admin_account")
        db.commit()
        db.close()

        snap, _ = svc.get_status(environ=self.env)
        self.assertFalse(snap.setup_open)
        self.assertEqual(snap.fail_closed_reason, "auth_state_corrupt")
        with self.assertRaises(AuthIntegrityError):
            svc.login("admin", ADMIN_PASS, environ=self.env)

    def test_login_rate_limit_session_rotation_expiry_and_timezone_invariance(self):
        svc = AdminAuthService(self.root)
        svc.initialize_fresh_marker(now_epoch=1_760_000_000.0)
        boot = svc.complete_bootstrap(
            "admin", ADMIN_PASS, BOOTSTRAP_TOKEN, now_epoch=1_760_000_010.0, environ=self.env
        )
        t0 = 1_760_000_100.0

        # 5 failed password attempts trigger bounded rate limit on 6th.
        for i in range(MAX_FAILED_ATTEMPTS):
            res = svc.login("admin", "bad-pass", client_ip="198.51.100.10", now_epoch=t0 + i, environ=self.env)
            self.assertFalse(res.ok)
            self.assertEqual(res.status, "rejected")
        limited = svc.login("admin", ADMIN_PASS, client_ip="198.51.100.10", now_epoch=t0 + 10, environ=self.env)
        self.assertFalse(limited.ok)
        self.assertEqual(limited.status, "rate_limited")

        # After 15m window passes, login succeeds and rotates prior session.
        t_login = t0 + RATE_WINDOW_SECONDS + 1
        logged = svc.login(
            "admin",
            ADMIN_PASS,
            client_ip="198.51.100.10",
            current_session_token=boot.session_token,
            now_epoch=t_login,
            environ=self.env,
        )
        self.assertTrue(logged.ok)
        self.assertIsNone(svc.validate_session(boot.session_token, now_epoch=t_login))
        self.assertIsNotNone(svc.validate_session(logged.session_token, now_epoch=t_login))

        # Business timezone save via SettingsService & TZ env change do NOT affect UTC expiry/clocks (T70).
        SettingsService(self.root).save(
            {
                "max_episodes_retained": 14,
                "cron_schedule": "0 7 * * *",
                "timezone_id": "Asia/Singapore",
                "chat_provider": "gemini",
                "chat_model": "gemini-3.6-flash",
            },
            expected_revision=0,
            initialization="fresh",
        )
        SettingsService(self.root).save(
            {
                "max_episodes_retained": 14,
                "cron_schedule": "0 7 * * *",
                "timezone_id": "America/New_York",
                "chat_provider": "gemini",
                "chat_model": "gemini-3.6-flash",
            },
            expected_revision=1,
        )
        with patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
            # Still valid at +15m, expires at +30m idle.
            self.assertIsNotNone(svc.validate_session(logged.session_token, now_epoch=t_login + 900))
            self.assertIsNone(
                svc.validate_session(logged.session_token, now_epoch=t_login + 900 + IDLE_TIMEOUT_SECONDS)
            )

        # Absolute 12h timeout cannot be extended past 12h by frequent activity.
        t_abs = t_login + 5000
        fresh = svc.login("admin", ADMIN_PASS, now_epoch=t_abs, environ=self.env)
        self.assertTrue(fresh.ok)
        step = t_abs
        while step + 1500 < t_abs + ABSOLUTE_TIMEOUT_SECONDS:
            step += 1500
            self.assertIsNotNone(svc.validate_session(fresh.session_token, now_epoch=step))
        self.assertIsNone(svc.validate_session(fresh.session_token, now_epoch=t_abs + ABSOLUTE_TIMEOUT_SECONDS))

    def test_optional_totp_mfa_replay_recovery_and_fresh_auth_disable(self):
        svc = AdminAuthService(self.root)
        t0 = 1_760_000_000.0
        svc.initialize_fresh_marker(now_epoch=t0)
        boot = svc.complete_bootstrap("admin", ADMIN_PASS, BOOTSTRAP_TOKEN, now_epoch=t0 + 1, environ=self.env)

        # Start enrollment: missing or conflicting MFA key fails closed.
        bad_env = {**self.env, "TECHPULSE_MFA_ENCRYPTION_KEY": OTHER_KEY_HEX}
        self.assertEqual(
            svc.start_mfa_enrollment(boot.session_token, now_epoch=t0 + 2, environ=bad_env).status,
            "blocked",
        )

        enroll = svc.start_mfa_enrollment(boot.session_token, now_epoch=t0 + 2, environ=self.env)
        self.assertTrue(enroll.ok)
        self.assertTrue(enroll.enrollment_uri.startswith("otpauth://totp/"))
        self.assertFalse(svc.account_state().mfa_enabled)

        # Invalid proof leaves MFA disabled.
        bad_verify = svc.verify_mfa_enrollment(boot.session_token, "000000", now_epoch=t0 + 3, environ=self.env)
        self.assertFalse(bad_verify.ok)
        self.assertFalse(svc.account_state().mfa_enabled)

        # Valid proof activates MFA, rotates session, and returns 6 single-use recovery codes.
        step0 = totp_step_for_time(t0 + 5)
        code0 = compute_totp(enroll.enrollment_secret, step0)
        verified = svc.verify_mfa_enrollment(boot.session_token, code0, now_epoch=t0 + 5, environ=self.env)
        self.assertTrue(verified.ok)
        self.assertTrue(verified.mfa_enabled)
        self.assertEqual(len(verified.recovery_codes), RECOVERY_CODE_COUNT)
        self.assertIsNone(svc.validate_session(boot.session_token, now_epoch=t0 + 5))
        self.assertIsNotNone(svc.validate_session(verified.session_token, now_epoch=t0 + 5))

        # Password-only login fails with mfa_required and issues no session.
        pw_only = svc.login("admin", ADMIN_PASS, now_epoch=t0 + 35, environ=self.env)
        self.assertFalse(pw_only.ok)
        self.assertEqual(pw_only.status, "mfa_required")
        self.assertIsNone(pw_only.session_token)

        # Replaying enrollment step0 fails closed.
        replay = svc.login("admin", ADMIN_PASS, totp_code=code0, now_epoch=t0 + 10, environ=self.env)
        self.assertFalse(replay.ok)

        # Next TOTP step succeeds, and replaying it fails atomically.
        t_next = t0 + 35
        step1 = totp_step_for_time(t_next)
        code1 = compute_totp(enroll.enrollment_secret, step1)
        mfa_ok = svc.login("admin", ADMIN_PASS, totp_code=code1, now_epoch=t_next, environ=self.env)
        self.assertTrue(mfa_ok.ok)
        mfa_replay = svc.login("admin", ADMIN_PASS, totp_code=code1, now_epoch=t_next + 1, environ=self.env)
        self.assertFalse(mfa_replay.ok)

        # Recovery code requires password and is single-use.
        rec_code = verified.recovery_codes[0]
        rec_bad_pw = svc.login("admin", "wrong-password", recovery_code=rec_code, now_epoch=t_next + 2, environ=self.env)
        self.assertFalse(rec_bad_pw.ok)
        rec_ok = svc.login("admin", ADMIN_PASS, recovery_code=rec_code, now_epoch=t_next + 3, environ=self.env)
        self.assertTrue(rec_ok.ok)
        rec_reuse = svc.login("admin", ADMIN_PASS, recovery_code=rec_code, now_epoch=t_next + 4, environ=self.env)
        self.assertFalse(rec_reuse.ok)

        # MFA rate limit is enforced separately (after 15m window reset from rec_reuse).
        t_mfa_rl = t_next + RATE_WINDOW_SECONDS + 10
        for i in range(MAX_MFA_ATTEMPTS):
            r = svc.login("admin", ADMIN_PASS, totp_code="999999", client_ip="198.51.100.20", now_epoch=t_mfa_rl + i, environ=self.env)
            self.assertEqual(r.status, "rejected")
        r_lim = svc.login("admin", ADMIN_PASS, totp_code="999999", client_ip="198.51.100.20", now_epoch=t_mfa_rl + 20, environ=self.env)
        self.assertEqual(r_lim.status, "rate_limited")

        # Disabling MFA requires fresh password + current factor/recovery proof, rotates session.
        # Refresh session activity within the 30m idle window before advancing past the 15m rate limit.
        self.assertIsNotNone(svc.validate_session(rec_ok.session_token, now_epoch=t_mfa_rl + 100))
        t_dis = t_mfa_rl + RATE_WINDOW_SECONDS + 10
        dis_no_proof = svc.disable_mfa(rec_ok.session_token, password=ADMIN_PASS, now_epoch=t_dis, environ=self.env)
        self.assertFalse(dis_no_proof.ok)
        dis_ok = svc.disable_mfa(
            rec_ok.session_token,
            password=ADMIN_PASS,
            recovery_code=verified.recovery_codes[1],
            now_epoch=t_dis + 1,
            environ=self.env,
        )
        self.assertTrue(dis_ok.ok, dis_ok.reason)
        self.assertFalse(dis_ok.mfa_enabled)
        self.assertIsNone(svc.validate_session(rec_ok.session_token, now_epoch=t_dis + 1))
        self.assertIsNotNone(svc.validate_session(dis_ok.session_token, now_epoch=t_dis + 1))

        # Audit log contains only sanitized OperationEvents and zero secrets.
        raw_db_text = json.dumps(svc.audit_events())
        for secret in (ADMIN_PASS, BOOTSTRAP_TOKEN, enroll.enrollment_secret, MFA_KEY_HEX, *verified.recovery_codes):
            self.assertNotIn(secret, raw_db_text)


class AsgiAuthRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-auth-asgi-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _run(self, coro):
        return asyncio.run(coro)

    def test_transport_policy_matrix(self):
        self.assertFalse(resolve_transport_policy({"HOST_URL": ""}).allowed)
        pub_https = resolve_transport_policy({"HOST_URL": "https://tp.example.com"})
        self.assertTrue(pub_https.allowed)
        self.assertTrue(pub_https.cookie_secure)
        self.assertIsNone(pub_https.transport_warning)

        pub_http = resolve_transport_policy(
            {"HOST_URL": "http://tp.example.com", "TECHPULSE_PRIVATE_HTTP_OPT_IN": "1"}
        )
        self.assertFalse(pub_http.allowed)
        self.assertEqual(pub_http.block_reason, "https_required_for_public_host")

        priv_no_opt = resolve_transport_policy({"HOST_URL": "http://127.0.0.1:8000"})
        self.assertFalse(priv_no_opt.allowed)
        self.assertEqual(priv_no_opt.block_reason, "private_http_opt_in_required")

        priv_opt = resolve_transport_policy(
            {"HOST_URL": "http://127.0.0.1:8000", "TECHPULSE_PRIVATE_HTTP_OPT_IN": "1"}
        )
        self.assertTrue(priv_opt.allowed)
        self.assertFalse(priv_opt.cookie_secure)
        self.assertTrue(priv_opt.cookie_httponly)
        self.assertIsNotNone(priv_opt.transport_warning)

    def test_security_acceptance_gate_fails_closed_when_unset(self):
        env = {
            "HOST_URL": HTTPS_ORIGIN,
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
        }
        AdminAuthService(self.root).initialize_fresh_marker()

        async def go():
            with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.dict(os.environ, env, clear=False):
                os.environ.pop("TECHPULSE_AUTH_SECURITY_ACCEPTED", None)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app_main.app), base_url=HTTPS_ORIGIN
                ) as c:
                    st = await c.get("/auth/status")
                    self.assertEqual(st.status_code, 200)
                    self.assertFalse(st.json()["security_acceptance_active"])
                    self.assertFalse(st.json()["setup_open"])
                    r = await c.post(
                        "/auth/setup",
                        headers={"Origin": HTTPS_ORIGIN},
                        json={"username": "admin", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN},
                    )
                    self.assertEqual(r.status_code, 503)

        self._run(go())

    def test_asgi_full_https_flow_csrf_origin_proxy_and_api_key_non_regression(self):
        env = {
            "HOST_URL": HTTPS_ORIGIN,
            "TECHPULSE_AUTH_SECURITY_ACCEPTED": "1",
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": OTHER_KEY_HEX,
            "API_SECRET_KEY": "programmatic-api-key-fixture",
        }
        AdminAuthService(self.root).initialize_fresh_marker()
        log_handler = _CapturedLogs()
        logging.getLogger("techpulse.main").addHandler(log_handler)
        self.addCleanup(logging.getLogger("techpulse.main").removeHandler, log_handler)

        async def go():
            with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.dict(os.environ, env, clear=False):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app_main.app), base_url=HTTPS_ORIGIN
                ) as c:
                    # Spoofed proxy headers from untrusted peer are rejected.
                    spoof = await c.get("/auth/status", headers={"X-Forwarded-Proto": "http"})
                    self.assertEqual(spoof.status_code, 403)

                    # Origin check on POST.
                    bad_origin = await c.post(
                        "/auth/setup",
                        headers={"Origin": "https://evil.example.test"},
                        json={"username": "admin", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN},
                    )
                    self.assertEqual(bad_origin.status_code, 403)

                    # Setup succeeds with Secure; HttpOnly; SameSite=lax cookie.
                    setup_res = await c.post(
                        "/auth/setup",
                        headers={"Origin": HTTPS_ORIGIN},
                        json={"username": "admin", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN},
                    )
                    self.assertEqual(setup_res.status_code, 200, setup_res.text)
                    set_cookie = setup_res.headers.get("set-cookie", "").lower()
                    self.assertIn("httponly", set_cookie)
                    self.assertIn("secure", set_cookie)
                    self.assertIn("samesite=lax", set_cookie)
                    csrf = setup_res.json()["csrf_token"]

                    # Reload status preserves session and exposes CSRF token without localStorage.
                    st = await c.get("/auth/status")
                    self.assertEqual(st.status_code, 200)
                    self.assertTrue(st.json()["authenticated"])
                    self.assertEqual(st.json()["csrf_token"], csrf)

                    # Missing CSRF token rejected with 403.
                    no_csrf = await c.post("/auth/mfa/enroll", headers={"Origin": HTTPS_ORIGIN}, json={})
                    self.assertEqual(no_csrf.status_code, 403)

                    # Enroll & verify TOTP MFA via ASGI.
                    enroll = await c.post(
                        "/auth/mfa/enroll",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={},
                    )
                    self.assertEqual(enroll.status_code, 200, enroll.text)
                    secret_b32 = enroll.json()["enrollment_secret"]
                    code = compute_totp(secret_b32, totp_step_for_time())

                    verify = await c.post(
                        "/auth/mfa/verify",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={"totp_code": code},
                    )
                    self.assertEqual(verify.status_code, 200, verify.text)
                    new_csrf = verify.json()["csrf_token"]
                    self.assertNotEqual(new_csrf, csrf)
                    recovery_codes = verify.json()["recovery_codes"]
                    self.assertEqual(len(recovery_codes), RECOVERY_CODE_COUNT)

                    # Logout revokes session.
                    out = await c.post("/auth/logout", headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": new_csrf})
                    self.assertEqual(out.status_code, 200)
                    st_after = await c.get("/auth/status")
                    self.assertFalse(st_after.json()["authenticated"])

                    # Login with recovery code + password.
                    login_ok = await c.post(
                        "/auth/login",
                        headers={"Origin": HTTPS_ORIGIN},
                        json={"username": "admin", "password": ADMIN_PASS, "recovery_code": recovery_codes[0]},
                    )
                    self.assertEqual(login_ok.status_code, 200, login_ok.text)
                    login_csrf = login_ok.json()["csrf_token"]

                    # Disable MFA via ASGI requires fresh password + factor/recovery proof.
                    dis_bad = await c.post(
                        "/auth/mfa/disable",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": login_csrf},
                        json={"password": ADMIN_PASS},
                    )
                    self.assertEqual(dis_bad.status_code, 401)
                    dis_ok = await c.post(
                        "/auth/mfa/disable",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": login_csrf},
                        json={"password": ADMIN_PASS, "recovery_code": recovery_codes[1]},
                    )
                    self.assertEqual(dis_ok.status_code, 200, dis_ok.text)
                    self.assertFalse(dis_ok.json()["mfa_enabled"])
                    self.assertNotEqual(dis_ok.json()["csrf_token"], login_csrf)

                    # PR A cutover: valid sole-admin session cookie authorizes safe /api/* reads;
                    # unauthenticated requests stay 401 and programmatic X-API-Key remains intact.
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app_main.app),
                        base_url=HTTPS_ORIGIN,
                    ) as anon:
                        api_unauth = await anon.get("/api/episodes")
                        self.assertEqual(api_unauth.status_code, 401)
                        api_ok = await anon.get("/api/episodes", headers={"X-API-Key": "programmatic-api-key-fixture"})
                        self.assertEqual(api_ok.status_code, 200)
                    api_session = await c.get("/api/episodes")
                    self.assertEqual(api_session.status_code, 200)

        self._run(go())
        joined_logs = "\n".join(log_handler.records)
        self.assertNotIn(ADMIN_PASS, joined_logs)
        self.assertNotIn(BOOTSTRAP_TOKEN, joined_logs)
        self.assertNotIn(MFA_KEY_HEX, joined_logs)

    def test_private_http_limited_trust_warning_and_trusted_proxy(self):
        priv_origin = "http://127.0.0.1:8000"
        env = {
            "HOST_URL": priv_origin,
            "TECHPULSE_PRIVATE_HTTP_OPT_IN": "1",
            "TRUSTED_PROXIES": "127.0.0.1/32",
            "TECHPULSE_AUTH_SECURITY_ACCEPTED": "1",
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
        }
        AdminAuthService(self.root).initialize_fresh_marker()

        async def go():
            with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.dict(os.environ, env, clear=False):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app_main.app), base_url=priv_origin
                ) as c:
                    res = await c.post(
                        "/auth/setup",
                        headers={
                            "Origin": priv_origin,
                            "X-Forwarded-Proto": "http",
                            "X-Forwarded-Host": "127.0.0.1:8000",
                            "X-Forwarded-For": "192.168.1.50",
                        },
                        json={"username": "admin", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN},
                    )
                    self.assertEqual(res.status_code, 200, res.text)
                    self.assertIn("LIMITED-TRUST PRIVATE HTTP MODE", res.json()["transport_warning"])
                    set_cookie = res.headers.get("set-cookie", "").lower()
                    self.assertIn("httponly", set_cookie)
                    self.assertIn("samesite=lax", set_cookie)
                    self.assertNotIn("secure", set_cookie)

                    # Mismatched forwarded host from trusted proxy still rejected.
                    bad_fwd = await c.get(
                        "/auth/status",
                        headers={"X-Forwarded-Proto": "http", "X-Forwarded-Host": "evil.example.test"},
                    )
                    self.assertEqual(bad_fwd.status_code, 403)
                    # TP24-F06: even error responses on /auth/* omit wildcard CORS and carry no-store headers.
                    self.assertNotIn("access-control-allow-origin", {k.lower() for k in bad_fwd.headers})
                    self.assertEqual(bad_fwd.headers.get("cache-control"), "no-store")
                    self.assertEqual(bad_fwd.headers.get("pragma"), "no-cache")
                    self.assertEqual(bad_fwd.headers.get("x-content-type-options"), "nosniff")

        self._run(go())

    def test_bootstrap_rate_limit_bounded_audits_and_fresh_auth_password_throttling(self):
        svc = AdminAuthService(self.root)
        t0 = 1_760_000_000.0
        svc.initialize_fresh_marker(now_epoch=t0)
        env = {
            "HOST_URL": HTTPS_ORIGIN,
            "TECHPULSE_AUTH_SECURITY_ACCEPTED": "1",
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": OTHER_KEY_HEX,
        }

        # TP24-F02: bootstrap token guessing is rate-limited after 5 failures and repeated throttled calls do not grow audit log.
        for i in range(MAX_FAILED_ATTEMPTS):
            r = svc.complete_bootstrap("admin", ADMIN_PASS, "wrong-token", client_ip="198.51.100.30", now_epoch=t0 + i, environ=env)
            self.assertEqual(r.status, "rejected")
        audit_before_rl = len(svc.audit_events())
        for i in range(5):
            r = svc.complete_bootstrap("admin", ADMIN_PASS, BOOTSTRAP_TOKEN, client_ip="198.51.100.30", now_epoch=t0 + 10 + i, environ=env)
            self.assertEqual(r.status, "rate_limited")
        self.assertEqual(len(svc.audit_events()), audit_before_rl)

        # After 15m window, valid bootstrap completes; post-close replay calls do not grow audit log.
        t_boot = t0 + RATE_WINDOW_SECONDS + 5
        boot = svc.complete_bootstrap("admin", ADMIN_PASS, BOOTSTRAP_TOKEN, client_ip="198.51.100.30", now_epoch=t_boot, environ=env)
        self.assertTrue(boot.ok)
        audit_after_boot = len(svc.audit_events())
        for i in range(5):
            rep = svc.complete_bootstrap("admin", ADMIN_PASS, BOOTSTRAP_TOKEN, client_ip="198.51.100.30", now_epoch=t_boot + 1 + i, environ=env)
            self.assertEqual(rep.status, "blocked")
            self.assertEqual(rep.reason, "bootstrap_closed")
        self.assertEqual(len(svc.audit_events()), audit_after_boot)

        # Enroll MFA and verify double-verify cannot execute twice (TP24-F03).
        enroll = svc.start_mfa_enrollment(boot.session_token, now_epoch=t_boot + 10, environ=env)
        code = compute_totp(enroll.enrollment_secret, totp_step_for_time(t_boot + 11))
        v1 = svc.verify_mfa_enrollment(boot.session_token, code, now_epoch=t_boot + 11, environ=env)
        self.assertTrue(v1.ok)
        v2 = svc.verify_mfa_enrollment(v1.session_token, code, now_epoch=t_boot + 11, environ=env)
        self.assertFalse(v2.ok)
        self.assertEqual(v2.reason, "no_pending_enrollment")

        # TP24-F01: wrong fresh passwords in start_mfa_enrollment & disable_mfa enforce pwd_buckets rate limit.
        for i in range(MAX_FAILED_ATTEMPTS):
            bad_dis = svc.disable_mfa(
                v1.session_token,
                password="wrong-password",
                recovery_code=v1.recovery_codes[0],
                client_ip="198.51.100.31",
                now_epoch=t_boot + 20 + i,
                environ=env,
            )
            self.assertEqual(bad_dis.status, "rejected")
            self.assertEqual(bad_dis.reason, "invalid_credentials")
        lim_dis = svc.disable_mfa(
            v1.session_token,
            password=ADMIN_PASS,
            recovery_code=v1.recovery_codes[0],
            client_ip="198.51.100.31",
            now_epoch=t_boot + 30,
            environ=env,
        )
        self.assertEqual(lim_dis.status, "rate_limited")
        lim_reenroll = svc.start_mfa_enrollment(
            v1.session_token,
            password=ADMIN_PASS,
            current_recovery_code=v1.recovery_codes[0],
            client_ip="198.51.100.31",
            now_epoch=t_boot + 31,
            environ=env,
        )
        self.assertEqual(lim_reenroll.status, "rate_limited")

        # TP24-F04: missing MFA encryption key maps start_mfa_enrollment to blocked (not rejected).
        t_rec = t_boot + RATE_WINDOW_SECONDS + 50
        self.assertIsNotNone(svc.validate_session(v1.session_token, now_epoch=t_rec))
        blk = svc.start_mfa_enrollment(
            v1.session_token,
            password=ADMIN_PASS,
            current_recovery_code=v1.recovery_codes[0],
            now_epoch=t_rec + 1,
            environ={**env, "TECHPULSE_MFA_ENCRYPTION_KEY": ""},
        )
        self.assertEqual(blk.status, "blocked")

    def test_rfc7239_quoted_forwarded_duplicate_headers_cors_and_route_meta(self):
        env = {
            "HOST_URL": HTTPS_ORIGIN,
            "TRUSTED_PROXIES": "127.0.0.1/32",
            "TECHPULSE_AUTH_SECURITY_ACCEPTED": "1",
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
        }
        AdminAuthService(self.root).initialize_fresh_marker()

        async def go():
            with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.dict(os.environ, env, clear=False):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app_main.app), base_url=HTTPS_ORIGIN
                ) as c:
                    # TP24-F05: quoted proto="http" in RFC 7239 Forwarded on HTTPS HOST_URL must be rejected.
                    quoted_downgrade = await c.get(
                        "/auth/status",
                        headers={"Forwarded": 'for=192.0.2.1;proto="http";host=app.example.test'},
                    )
                    self.assertEqual(quoted_downgrade.status_code, 403)
                    self.assertNotIn("access-control-allow-origin", {k.lower() for k in quoted_downgrade.headers})
                    self.assertEqual(quoted_downgrade.headers.get("cache-control"), "no-store")

                    # TP24-F05: duplicate Origin or X-Forwarded-Proto headers must be rejected.
                    dup_origin = await c.post(
                        "/auth/setup",
                        headers=[("Origin", HTTPS_ORIGIN), ("Origin", "https://evil.example.test")],
                        json={"username": "admin", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN},
                    )
                    self.assertEqual(dup_origin.status_code, 403)
                    self.assertNotIn("access-control-allow-origin", {k.lower() for k in dup_origin.headers})

                    dup_proto = await c.get(
                        "/auth/status",
                        headers=[("X-Forwarded-Proto", "https"), ("X-Forwarded-Proto", "http")],
                    )
                    self.assertEqual(dup_proto.status_code, 403)

                    # TP24-F06: valid /auth/status omits wildcard CORS and keeps no-store headers.
                    ok_st = await c.get("/auth/status", headers={"Origin": HTTPS_ORIGIN})
                    self.assertEqual(ok_st.status_code, 200)
                    self.assertNotIn("access-control-allow-origin", {k.lower() for k in ok_st.headers})
                    self.assertEqual(ok_st.headers.get("cache-control"), "no-store")

        self._run(go())

        # TP24-F08 / TP38-F02: meta-test asserting every /auth/* route is unique and declares expected preflight & session/CSRF dependencies.
        auth_routes = {}
        seen_route_methods = set()
        for route in app_main.app.routes:
            path = getattr(route, "path", "")
            if not path.startswith("/auth/"):
                continue
            route_key = (path, tuple(sorted(getattr(route, "methods", ()) or ())))
            self.assertNotIn(route_key, seen_route_methods, f"Duplicate /auth/* route registration: {route_key}")
            seen_route_methods.add(route_key)
            calls = {d.call for d in route.dependant.dependencies}
            auth_routes[path] = calls
        expected_paths = {
            "/auth/status",
            "/auth/setup",
            "/auth/login",
            "/auth/logout",
            "/auth/mfa/enroll",
            "/auth/mfa/verify",
            "/auth/mfa/disable",
            "/auth/providers/rotate-key",
            "/auth/providers/{provider}/managed",
            "/auth/providers/{provider}/environment",
            "/auth/providers/{provider}/test",
            "/auth/providers/{provider}/disable",
        }
        self.assertEqual(set(auth_routes), expected_paths)
        self.assertIn(app_main._dep_auth_read_preflight, auth_routes["/auth/status"])
        for mutating_path in expected_paths - {"/auth/status"}:
            self.assertIn(app_main._dep_auth_write_preflight, auth_routes[mutating_path])
        for session_path in (
            "/auth/logout",
            "/auth/mfa/enroll",
            "/auth/mfa/verify",
            "/auth/mfa/disable",
            "/auth/providers/rotate-key",
            "/auth/providers/{provider}/managed",
            "/auth/providers/{provider}/environment",
            "/auth/providers/{provider}/test",
            "/auth/providers/{provider}/disable",
        ):
            self.assertIn(app_main._dep_auth_session_csrf, auth_routes[session_path])


def main():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    shutil.rmtree(_TMP_STORAGE, ignore_errors=True)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
