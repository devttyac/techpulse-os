"""TP38 / AC-TP38 tests for AES-256-GCM managed provider-key envelopes, key separation, rotation, and fail-closed controls."""

import asyncio
import base64
import json
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

_TMP_STORAGE = tempfile.mkdtemp(prefix="techpulse-tp38-test-")
os.environ["STORAGE_DIR"] = _TMP_STORAGE
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from src import main as app_main  # noqa: E402
from src.auth import AdminAuthService  # noqa: E402
from src.chat.requests import snapshot_chat_settings  # noqa: E402
from src.operations import OperationEvent  # noqa: E402
from src.provider_keys import (  # noqa: E402
    ProviderKeyCryptoError,
    ProviderKeyError,
    decrypt_provider_key,
    encrypt_provider_key,
    load_next_provider_encryption_key,
    load_provider_encryption_key,
    provider_record_id,
    resolve_effective_provider_credential,
)
from src.settings import (  # noqa: E402
    SettingsConflict,
    SettingsIntegrityError,
    SettingsService,
    SettingsValidationError,
)
from src.state_store import StateStore, StoreIntegrityError  # noqa: E402


MFA_KEY_HEX = "01" * 32
PROV_KEY_1_HEX = "02" * 32
PROV_KEY_2_HEX = "03" * 32
WRONG_KEY_HEX = "04" * 32
BOOTSTRAP_TOKEN = "bootstrap-token-for-tp38-test-only"
ADMIN_PASS = "Correct-Horse-Battery-Staple-38!"
API_SECRET = "programmatic-api-secret-tp38"
HTTPS_ORIGIN = "https://app.example.test"
PRIV_HTTP_ORIGIN = "http://127.0.0.1:8000"

VALID_SETTINGS = {
    "max_episodes_retained": 14,
    "cron_schedule": "0 7 * * *",
    "timezone_id": "Asia/Singapore",
    "chat_provider": "gemini",
    "chat_model": "gemini-3.6-flash",
}


class _CapturedLogs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(self.format(record))


class ProviderKeyEnvelopeCryptoTests(unittest.TestCase):
    def test_aes_gcm_envelope_fresh_nonce_canonical_aad_and_tamper_guards(self):
        key = bytes.fromhex(PROV_KEY_1_HEX)
        rec_id = provider_record_id("gemini", 1)
        secret = "AIzaSyTestProviderKeyFixture0001"

        env1 = encrypt_provider_key(
            secret, key=key, provider="gemini", record_id=rec_id, key_version="kv-1"
        )
        env2 = encrypt_provider_key(
            secret, key=key, provider="gemini", record_id=rec_id, key_version="kv-1"
        )
        self.assertEqual(env1["v"], 1)
        self.assertEqual(env1["alg"], "AES-256-GCM")
        self.assertNotEqual(env1["nonce_b64"], env2["nonce_b64"])
        self.assertNotEqual(env1["ciphertext_b64"], env2["ciphertext_b64"])
        self.assertEqual(len(base64.b64decode(env1["nonce_b64"], validate=True)), 12)
        self.assertEqual(
            decrypt_provider_key(
                env1, key=key, provider="gemini", record_id=rec_id, key_version="kv-1"
            ),
            secret,
        )

        # AAD mismatches fail closed.
        with self.assertRaises(ProviderKeyCryptoError):
            decrypt_provider_key(
                env1, key=key, provider="openrouter", record_id=rec_id, key_version="kv-1"
            )
        with self.assertRaises(ProviderKeyCryptoError):
            decrypt_provider_key(
                env1,
                key=key,
                provider="gemini",
                record_id=provider_record_id("gemini", 2),
                key_version="kv-1",
            )
        with self.assertRaises(ProviderKeyCryptoError):
            decrypt_provider_key(
                env1, key=key, provider="gemini", record_id=rec_id, key_version="kv-2"
            )
        with self.assertRaises(ProviderKeyCryptoError):
            decrypt_provider_key(
                env1,
                key=bytes.fromhex(WRONG_KEY_HEX),
                provider="gemini",
                record_id=rec_id,
                key_version="kv-1",
            )

        # Strict type(x) is int / bool guard.
        bool_ver = dict(env1)
        bool_ver["v"] = True
        with self.assertRaises(ProviderKeyCryptoError):
            decrypt_provider_key(
                bool_ver, key=key, provider="gemini", record_id=rec_id, key_version="kv-1"
            )

        # Strict base64 validation and ciphertext bit-flip fail closed.
        bad_b64 = dict(env1)
        bad_b64["ciphertext_b64"] = bad_b64["ciphertext_b64"] + "!"
        with self.assertRaises(ProviderKeyCryptoError):
            decrypt_provider_key(
                bad_b64, key=key, provider="gemini", record_id=rec_id, key_version="kv-1"
            )

        tampered = dict(env1)
        raw_ct = bytearray(base64.b64decode(tampered["ciphertext_b64"], validate=True))
        raw_ct[-1] ^= 0x01
        tampered["ciphertext_b64"] = base64.b64encode(bytes(raw_ct)).decode("ascii")
        with self.assertRaises(ProviderKeyCryptoError):
            decrypt_provider_key(
                tampered, key=key, provider="gemini", record_id=rec_id, key_version="kv-1"
            )

    def test_key_loader_and_strict_mfa_separation(self):
        key_bytes = bytes.fromhex(PROV_KEY_1_HEX)
        std_b64 = base64.b64encode(key_bytes).decode("ascii")
        url_b64 = base64.urlsafe_b64encode(key_bytes).decode("ascii").rstrip("=")

        self.assertEqual(
            load_provider_encryption_key({"TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_1_HEX}),
            key_bytes,
        )
        self.assertEqual(
            load_provider_encryption_key({"TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": std_b64}),
            key_bytes,
        )
        self.assertEqual(
            load_provider_encryption_key({"TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": url_b64}),
            key_bytes,
        )

        # Missing / malformed / bad length rejected.
        for bad in ("", "short", "02" * 31, std_b64 + "!", "a" * 5):
            with self.assertRaises(ProviderKeyError):
                load_provider_encryption_key({"TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": bad})

        # Same raw string as MFA key rejected.
        with self.assertRaises(ProviderKeyError) as ctx:
            load_provider_encryption_key({
                "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": MFA_KEY_HEX,
                "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            })
        self.assertEqual(ctx.exception.reason, "key_separation_violation")

        # Different string representation of the EXACT SAME 32-byte MFA key rejected.
        mfa_b64 = base64.b64encode(bytes.fromhex(MFA_KEY_HEX)).decode("ascii")
        with self.assertRaises(ProviderKeyError) as ctx2:
            load_provider_encryption_key({
                "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": mfa_b64,
                "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            })
        self.assertEqual(ctx2.exception.reason, "key_separation_violation")

        # Next key must differ from both active key and MFA key.
        with self.assertRaises(ProviderKeyError):
            load_next_provider_encryption_key({
                "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_1_HEX,
                "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT": std_b64,
                "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            })
        with self.assertRaises(ProviderKeyError):
            load_next_provider_encryption_key({
                "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_1_HEX,
                "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT": MFA_KEY_HEX,
                "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            })


class ProviderCredentialLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-tp38-svc-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = {
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_1_HEX,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
        }
        self.svc = SettingsService(self.root)
        self.svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")

    def test_v4_to_v5_migration_preserves_existing_state(self):
        # The store is created at the current schema (v6); rewind it to a genuine v4 shape by
        # removing the later v5 (provider_credentials) and v6 (chat) tables.
        with StateStore.open(self.root / "state") as store:
            self.assertEqual(store.schema_version(), 6)
            store.put_artifact("art-1", "article", b"retained body", {})
        with sqlite3.connect(self.root / "state" / "state.sqlite3") as db:
            db.execute("DROP TABLE chat_events")
            db.execute("DROP TABLE chat_attempts")
            db.execute("DROP TABLE provider_credentials")
            db.execute("PRAGMA user_version = 4")
        with StateStore.open(self.root / "state") as store:
            self.assertEqual(store.schema_version(), 6)
            self.assertEqual(store.read_artifact("art-1")[0], b"retained body")
            self.assertEqual(store.read_provider_credentials(), {})
            self.assertEqual(store.read_chat_attempts(), [])

        # Obstructed provider_credentials table during v4->v5 migration fails closed.
        with sqlite3.connect(self.root / "state" / "state.sqlite3") as db:
            db.execute("DROP TABLE chat_events")
            db.execute("DROP TABLE chat_attempts")
            db.execute("DROP TABLE provider_credentials")
            db.execute("CREATE TABLE provider_credentials (obstruction TEXT)")
            db.execute("PRAGMA user_version = 4")
        with self.assertRaises(StoreIntegrityError):
            StateStore.open(self.root / "state")
        with sqlite3.connect(self.root / "state" / "state.sqlite3") as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)

    def test_no_auto_import_durable_disabled_tombstone_and_explicit_env_switch(self):
        env_with_legacy = {
            **self.env,
            "GEMINI_API_KEY": "legacy-env-gemini-secret-1",
            "OPENROUTER_API_KEY": "legacy-env-router-secret-1",
        }
        # Unpersisted implicit environment state preserves exact 2-key shape.
        read_implicit = self.svc.read(environ=env_with_legacy)
        self.assertEqual(
            read_implicit["provider_credentials"]["gemini"],
            {"source": "environment", "status": "present_unverified"},
        )
        self.assertEqual(
            read_implicit["provider_credentials"]["openrouter"],
            {"source": "environment", "status": "present_unverified"},
        )
        with StateStore.open(self.root / "state") as store:
            self.assertEqual(store.read_provider_credentials(), {})

        # Setting managed Gemini key takes precedence; OpenRouter remains implicit env.
        res_set = self.svc.set_managed_provider_key(
            "gemini", "managed-gemini-secret-1", environ=env_with_legacy
        )
        self.assertEqual(res_set["credential"]["source"], "managed")
        self.assertEqual(res_set["credential"]["status"], "configured")
        self.assertNotIn("managed-gemini-secret-1", json.dumps(res_set))
        self.assertEqual(
            res_set["provider_credentials"]["openrouter"],
            {"source": "environment", "status": "present_unverified"},
        )

        # Server-only resolution picks managed secret for Gemini, env for OpenRouter.
        resolved_g = resolve_effective_provider_credential(
            self.root, "gemini", environ=env_with_legacy
        )
        self.assertTrue(resolved_g.available)
        self.assertEqual(resolved_g.source, "managed")
        self.assertEqual(resolved_g.api_key, "managed-gemini-secret-1")
        self.assertNotIn("managed-gemini-secret-1", repr(resolved_g))

        resolved_or = resolve_effective_provider_credential(
            self.root, "openrouter", environ=env_with_legacy
        )
        self.assertTrue(resolved_or.available)
        self.assertEqual(resolved_or.source, "environment")
        self.assertEqual(resolved_or.api_key, "legacy-env-router-secret-1")

        # Removing Gemini writes durable disabled tombstone blocking silent env reactivation.
        res_rm = self.svc.remove_provider_key("gemini", environ=env_with_legacy)
        self.assertEqual(res_rm["credential"]["source"], "disabled")
        self.assertEqual(res_rm["credential"]["status"], "disabled")
        resolved_disabled = resolve_effective_provider_credential(
            self.root, "gemini", environ=env_with_legacy
        )
        self.assertFalse(resolved_disabled.available)
        self.assertEqual(resolved_disabled.source, "disabled")
        self.assertIsNone(resolved_disabled.api_key)

        # Explicit switch back to available environment key works; fails if env key absent.
        with self.assertRaises(SettingsValidationError):
            self.svc.select_environment_provider_source("gemini", environ=self.env)
        res_env = self.svc.select_environment_provider_source(
            "gemini", environ=env_with_legacy
        )
        self.assertEqual(res_env["credential"]["source"], "environment")
        self.assertEqual(res_env["credential"]["status"], "present_unverified")
        resolved_re_env = resolve_effective_provider_credential(
            self.root, "gemini", environ=env_with_legacy
        )
        self.assertTrue(resolved_re_env.available)
        self.assertEqual(resolved_re_env.api_key, "legacy-env-gemini-secret-1")

    def test_audit_failure_and_stale_revision_roll_back_cleanly(self):
        self.svc.set_managed_provider_key("gemini", "secret-v1", environ=self.env)
        with self.assertRaises(SettingsConflict):
            self.svc.set_managed_provider_key(
                "gemini", "secret-stale", expected_revision=0, environ=self.env
            )
        with patch.object(StateStore, "_insert_required_event", side_effect=OSError("audit down")):
            with self.assertRaises(OSError):
                self.svc.set_managed_provider_key(
                    "gemini", "secret-v2", expected_revision=1, environ=self.env
                )
        resolved = resolve_effective_provider_credential(self.root, "gemini", environ=self.env)
        self.assertEqual(resolved.api_key, "secret-v1")
        self.assertEqual(resolved.credential_revision, "gemini:managed:rev-1")

    def test_tamper_missing_and_wrong_key_fail_closed_preserving_unrelated_state(self):
        # Set up auth account + MFA + episode/artifact + both managed & env providers.
        auth_svc = AdminAuthService(self.root)
        auth_svc.initialize_fresh_marker(now_epoch=1_760_000_000.0)
        boot = auth_svc.complete_bootstrap(
            "admin", ADMIN_PASS, BOOTSTRAP_TOKEN, now_epoch=1_760_000_001.0,
            environ={**self.env, "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN},
        )
        self.assertTrue(boot.ok)
        with StateStore.open(self.root / "state") as store:
            store.put_artifact("art-saved", "article", b"authoritative saved body", {})
            store.publish_episode("ep-200", ["art-saved"], ["cov-1"], {"title": "Preserved"})

        self.svc.set_managed_provider_key("gemini", "gemini-secret-ok", environ=self.env)
        env_both = {**self.env, "GEMINI_API_KEY": "old-env-must-never-fallback"}

        # 1. Missing protection key -> gemini unreadable, zero silent env fallback.
        no_key_env = {"GEMINI_API_KEY": "old-env-must-never-fallback"}
        settings_no_key = self.svc.read(environ=no_key_env)
        self.assertEqual(settings_no_key["provider_credentials"]["gemini"]["source"], "unreadable")
        self.assertEqual(settings_no_key["provider_credentials"]["gemini"]["status"], "unreadable")
        res_no_key = resolve_effective_provider_credential(self.root, "gemini", environ=no_key_env)
        self.assertFalse(res_no_key.available)
        self.assertEqual(res_no_key.source, "unreadable")
        self.assertIsNone(res_no_key.api_key)

        # 2. Wrong protection key -> gemini unreadable, zero silent env fallback.
        wrong_env = {
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": WRONG_KEY_HEX,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            "GEMINI_API_KEY": "old-env-must-never-fallback",
        }
        self.assertEqual(
            self.svc.read(environ=wrong_env)["provider_credentials"]["gemini"]["status"],
            "unreadable",
        )
        self.assertFalse(
            resolve_effective_provider_credential(self.root, "gemini", environ=wrong_env).available
        )

        # 3. Restoring backup key recovers managed credential cleanly.
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "gemini", environ=env_both).api_key,
            "gemini-secret-ok",
        )

        # 4. Tamper ciphertext in SQLite -> only gemini unreadable; unrelated episode/auth/openrouter intact.
        with sqlite3.connect(self.root / "state" / "state.sqlite3") as db:
            raw_json = db.execute(
                "SELECT envelope_json FROM provider_credentials WHERE provider='gemini'"
            ).fetchone()[0]
            obj = json.loads(raw_json)
            obj["ciphertext_b64"] = ("B" if obj["ciphertext_b64"][0] != "B" else "C") + obj["ciphertext_b64"][1:]
            db.execute(
                "UPDATE provider_credentials SET envelope_json = ? WHERE provider='gemini'",
                (json.dumps(obj),),
            )
        tamper_env = {**env_both, "OPENROUTER_API_KEY": "openrouter-unaffected"}
        read_tampered = self.svc.read(environ=tamper_env)
        self.assertEqual(read_tampered["provider_credentials"]["gemini"]["status"], "unreadable")
        self.assertEqual(read_tampered["provider_credentials"]["openrouter"]["status"], "present_unverified")
        self.assertFalse(
            resolve_effective_provider_credential(self.root, "gemini", environ=tamper_env).available
        )
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "openrouter", environ=tamper_env).api_key,
            "openrouter-unaffected",
        )
        # Unrelated account & episode remain intact.
        self.assertIsNotNone(auth_svc.account_state())
        with StateStore.open(self.root / "state") as store:
            self.assertEqual(store.episode("ep-200")["metadata"]["title"], "Preserved")
            self.assertEqual(store.read_artifact("art-saved")[0], b"authoritative saved body")

        # 5. Recovery after key loss/tamper via explicit reentry with new key.
        new_key_env = {
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_2_HEX,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
        }
        recovered = self.svc.set_managed_provider_key(
            "gemini", "gemini-secret-recovered", environ=new_key_env
        )
        self.assertEqual(recovered["credential"]["status"], "configured")
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "gemini", environ=new_key_env).api_key,
            "gemini-secret-recovered",
        )

    def test_key_rotation_staging_verification_and_interrupted_rollback(self):
        self.svc.set_managed_provider_key("gemini", "g-secret-rot", environ=self.env)
        self.svc.set_managed_provider_key("openrouter", "or-secret-rot", environ=self.env)
        with StateStore.open(self.root / "state") as store:
            before_rows = store.read_provider_credentials()

        # Interrupted rotation right before commit rolls back cleanly.
        staged_env = {
            **self.env,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT": PROV_KEY_2_HEX,
        }
        with patch.object(SettingsService, "_before_rotation_commit", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.svc.rotate_provider_key_encryption_key(environ=staged_env)
        with StateStore.open(self.root / "state") as store:
            self.assertEqual(store.read_provider_credentials(), before_rows)
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "gemini", environ=self.env).api_key,
            "g-secret-rot",
        )

        # Successful rotation re-encrypts both providers with fresh nonces & new key_version.
        rot = self.svc.rotate_provider_key_encryption_key(environ=staged_env)
        self.assertEqual(rot["status"], "rotated")
        self.assertEqual(rot["rotated_providers"], ["gemini", "openrouter"])
        self.assertEqual(rot["key_version"], "kv-2")

        with StateStore.open(self.root / "state") as store:
            after_rows = store.read_provider_credentials()
        for prov in ("gemini", "openrouter"):
            self.assertEqual(after_rows[prov]["key_version"], "kv-2")
            self.assertEqual(after_rows[prov]["credential_revision"], 2)
            old_env = json.loads(before_rows[prov]["envelope_json"])
            new_env = json.loads(after_rows[prov]["envelope_json"])
            self.assertNotEqual(old_env["nonce_b64"], new_env["nonce_b64"])

        # Works while old+next are staged AND after retiring old key; old key alone fails closed.
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "gemini", environ=staged_env).api_key,
            "g-secret-rot",
        )
        retired_env = {
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_2_HEX,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
        }
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "gemini", environ=retired_env).api_key,
            "g-secret-rot",
        )
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "openrouter", environ=retired_env).api_key,
            "or-secret-rot",
        )
        self.assertFalse(
            resolve_effective_provider_credential(self.root, "gemini", environ=self.env).available
        )

    def test_staged_rotation_overlap_and_cross_key_reject_managed_write(self):
        # Set gemini under K1, then stage rotation (_NEXT = K2) without running rotation yet.
        self.svc.set_managed_provider_key("gemini", "g-secret-k1", environ=self.env)
        staged_env = {
            **self.env,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT": PROV_KEY_2_HEX,
        }
        with self.assertRaises(SettingsConflict):
            self.svc.set_managed_provider_key("openrouter", "or-secret-overlap", environ=staged_env)
        with self.assertRaises(SettingsConflict):
            self.svc.set_managed_provider_key("gemini", "g-secret-overlap", environ=staged_env)

        # Rotate gemini to K2 (kv-2), then clear _NEXT while primary key is still K1 (incomplete retirement).
        self.svc.rotate_provider_key_encryption_key(environ=staged_env)
        with self.assertRaises(SettingsConflict):
            self.svc.set_managed_provider_key("openrouter", "or-secret-mixed-key", environ=self.env)

        # Ensure gemini stays on K2 kv-2 and openrouter was not written.
        retired_env = {
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_2_HEX,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
        }
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "gemini", environ=retired_env).api_key,
            "g-secret-k1",
        )
        with StateStore.open(self.root / "state") as store:
            rows = store.read_provider_credentials()
            self.assertEqual(set(rows), {"gemini"})
            self.assertEqual(rows["gemini"]["key_version"], "kv-2")

        # Once K2 is active in primary env without _NEXT, adding openrouter succeeds under kv-2.
        or_res = self.svc.set_managed_provider_key("openrouter", "or-secret-k2", environ=retired_env)
        self.assertEqual(or_res["credential"]["key_version"], "kv-2")
        self.assertEqual(
            resolve_effective_provider_credential(self.root, "openrouter", environ=retired_env).api_key,
            "or-secret-k2",
        )

    def test_next_request_resolution_without_restart_vs_active_request_pinning(self):
        self.svc.set_managed_provider_key("gemini", "key-rev-1", environ=self.env)
        snap_req_a = snapshot_chat_settings(self.svc.read(environ=self.env))
        cred_req_a = self.svc.resolve_provider_credential("gemini", environ=self.env)
        self.assertEqual(snap_req_a.credential_revision, "gemini:managed:rev-1")
        self.assertEqual(cred_req_a.api_key, "key-rev-1")
        self.assertFalse(snap_req_a.approved_chat_available)  # TP19/TP44 registry gate intact

        # Rotate/replace key while request A is in flight.
        self.svc.set_managed_provider_key("gemini", "key-rev-2", environ=self.env)
        # Request A retains starting revision & secret.
        self.assertEqual(snap_req_a.credential_revision, "gemini:managed:rev-1")
        self.assertEqual(cred_req_a.api_key, "key-rev-1")

        # Next request B immediately resolves rev-2 without restart.
        snap_req_b = snapshot_chat_settings(self.svc.read(environ=self.env))
        cred_req_b = self.svc.resolve_provider_credential("gemini", environ=self.env)
        self.assertEqual(snap_req_b.credential_revision, "gemini:managed:rev-2")
        self.assertEqual(cred_req_b.api_key, "key-rev-2")


class AsgiProviderRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-tp38-asgi-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _run(self, coro):
        return asyncio.run(coro)

    def test_security_acceptance_gate_blocks_provider_routes(self):
        AdminAuthService(self.root).initialize_fresh_marker()
        env = {
            "HOST_URL": HTTPS_ORIGIN,
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_1_HEX,
        }

        async def go():
            with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.dict(os.environ, env, clear=False):
                os.environ.pop("TECHPULSE_AUTH_SECURITY_ACCEPTED", None)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app_main.app), base_url=HTTPS_ORIGIN
                ) as c:
                    for path, body in (
                        ("/auth/providers/gemini/managed", {"api_key": "secret-123"}),
                        ("/auth/providers/gemini/environment", {}),
                        ("/auth/providers/gemini/disable", {}),
                        ("/auth/providers/rotate-key", {}),
                    ):
                        r = await c.post(path, headers={"Origin": HTTPS_ORIGIN}, json=body)
                        self.assertEqual(r.status_code, 503)
                        self.assertNotIn("access-control-allow-origin", {k.lower() for k in r.headers})
                        self.assertEqual(r.headers.get("cache-control"), "no-store")

        self._run(go())

    def test_asgi_provider_key_lifecycle_zero_plaintext_and_csrf_guards(self):
        env = {
            "HOST_URL": HTTPS_ORIGIN,
            "TECHPULSE_AUTH_SECURITY_ACCEPTED": "1",
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_1_HEX,
            "API_SECRET_KEY": API_SECRET,
            "GEMINI_API_KEY": "legacy-env-secret-tp38",
        }
        AdminAuthService(self.root).initialize_fresh_marker()
        SettingsService(self.root).save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        log_handler = _CapturedLogs()
        logging.getLogger("techpulse.main").addHandler(log_handler)
        self.addCleanup(logging.getLogger("techpulse.main").removeHandler, log_handler)

        submitted_secret_1 = "AIzaSyTestManagedSecretOne"
        submitted_secret_2 = "AIzaSyTestManagedSecretTwo"

        async def go():
            with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.dict(os.environ, env, clear=False):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app_main.app), base_url=HTTPS_ORIGIN
                ) as c:
                    # Unauthenticated caller rejected (401).
                    unauth = await c.post(
                        "/auth/providers/gemini/managed",
                        headers={"Origin": HTTPS_ORIGIN},
                        json={"api_key": submitted_secret_1},
                    )
                    self.assertEqual(unauth.status_code, 401)

                    setup = await c.post(
                        "/auth/setup",
                        headers={"Origin": HTTPS_ORIGIN},
                        json={"username": "admin", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN},
                    )
                    self.assertEqual(setup.status_code, 200, setup.text)
                    csrf = setup.json()["csrf_token"]

                    # Missing CSRF or bad Origin rejected (403).
                    no_csrf = await c.post(
                        "/auth/providers/gemini/managed",
                        headers={"Origin": HTTPS_ORIGIN},
                        json={"api_key": submitted_secret_1},
                    )
                    self.assertEqual(no_csrf.status_code, 403)
                    bad_origin = await c.post(
                        "/auth/providers/gemini/managed",
                        headers={"Origin": "https://evil.example.test", "X-CSRF-Token": csrf},
                        json={"api_key": submitted_secret_1},
                    )
                    self.assertEqual(bad_origin.status_code, 403)

                    # Extra fields on rotate-key or invalid provider rejected (422).
                    bad_prov = await c.post(
                        "/auth/providers/unknown/managed",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={"api_key": submitted_secret_1},
                    )
                    self.assertEqual(bad_prov.status_code, 422)
                    bad_rot_body = await c.post(
                        "/auth/providers/rotate-key",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={"new_key": PROV_KEY_2_HEX},
                    )
                    self.assertEqual(bad_rot_body.status_code, 422)
                    self.assertNotIn(PROV_KEY_2_HEX, bad_rot_body.text)
                    self.assertNotIn('"input"', bad_rot_body.text)

                    # TP38-F03: malformed non-string secret payload must not echo submitted value on 422.
                    bad_type_key = await c.post(
                        "/auth/providers/gemini/managed",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={"api_key": 12345},
                    )
                    self.assertEqual(bad_type_key.status_code, 422)
                    self.assertNotIn("12345", bad_type_key.text)
                    self.assertNotIn('"input"', bad_type_key.text)
                    self.assertEqual(bad_type_key.headers.get("cache-control"), "no-store")

                    # Save managed key -> 200 status-only, no secret/ciphertext/nonce/key readback.
                    set_res = await c.post(
                        "/auth/providers/gemini/managed",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={"api_key": submitted_secret_1},
                    )
                    self.assertEqual(set_res.status_code, 200, set_res.text)
                    self.assertEqual(set_res.headers.get("cache-control"), "no-store")
                    self.assertNotIn("access-control-allow-origin", {k.lower() for k in set_res.headers})
                    self.assertEqual(set_res.json()["credential"]["source"], "managed")
                    self.assertEqual(set_res.json()["credential"]["status"], "configured")
                    for sensitive in (
                        submitted_secret_1,
                        PROV_KEY_1_HEX,
                        PROV_KEY_2_HEX,
                        "ciphertext_b64",
                        "nonce_b64",
                        "envelope_json",
                        "legacy-env-secret-tp38",
                    ):
                        self.assertNotIn(sensitive, set_res.text)

                    # GET /api/settings returns status-only managed state, chat still blocked.
                    cfg_res = await c.get("/api/settings", headers={"X-API-Key": API_SECRET})
                    self.assertEqual(cfg_res.status_code, 200)
                    self.assertEqual(cfg_res.json()["provider_credentials"]["gemini"]["source"], "managed")
                    self.assertEqual(cfg_res.json()["provider_credentials"]["gemini"]["status"], "configured")
                    self.assertFalse(cfg_res.json()["approved_chat_available"])
                    self.assertNotIn(submitted_secret_1, cfg_res.text)
                    self.assertNotIn("ciphertext_b64", cfg_res.text)

                    # POST /api/chat remains blocked (503 pending TP19/TP44).
                    chat_res = await c.post(
                        "/api/chat",
                        headers={"X-API-Key": API_SECRET},
                        json={"query": "hello", "episode_id": "ep-142"},
                    )
                    self.assertEqual(chat_res.status_code, 503)

                    # Replace key -> rev-2, stage rotation (_NEXT), reject overlapping managed write (409), then rotate -> rev-3 kv-2.
                    rep_res = await c.post(
                        "/auth/providers/gemini/managed",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={"api_key": submitted_secret_2, "expected_revision": 1},
                    )
                    self.assertEqual(rep_res.status_code, 200, rep_res.text)
                    self.assertEqual(rep_res.json()["credential"]["credential_revision"], "gemini:managed:rev-2")

                    with patch.dict(os.environ, {"TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY_NEXT": PROV_KEY_2_HEX}):
                        overlap_res = await c.post(
                            "/auth/providers/openrouter/managed",
                            headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                            json={"api_key": "should-fail-409"},
                        )
                        self.assertEqual(overlap_res.status_code, 409)
                        self.assertNotIn("should-fail-409", overlap_res.text)

                        rot_res = await c.post(
                            "/auth/providers/rotate-key",
                            headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                            json={},
                        )
                        self.assertEqual(rot_res.status_code, 200, rot_res.text)
                        self.assertEqual(rot_res.json()["key_version"], "kv-2")
                        self.assertNotIn(submitted_secret_2, rot_res.text)
                        self.assertNotIn(PROV_KEY_2_HEX, rot_res.text)

                    # Disable -> durable tombstone, then explicit switch back to environment.
                    dis_res = await c.post(
                        "/auth/providers/gemini/disable",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={},
                    )
                    self.assertEqual(dis_res.status_code, 200, dis_res.text)
                    self.assertEqual(dis_res.json()["credential"]["source"], "disabled")

                    env_res = await c.post(
                        "/auth/providers/gemini/environment",
                        headers={"Origin": HTTPS_ORIGIN, "X-CSRF-Token": csrf},
                        json={},
                    )
                    self.assertEqual(env_res.status_code, 200, env_res.text)
                    self.assertEqual(env_res.json()["credential"]["source"], "environment")
                    self.assertNotIn("legacy-env-secret-tp38", env_res.text)

        self._run(go())
        logs = "\n".join(log_handler.records)
        for secret in (submitted_secret_1, submitted_secret_2, PROV_KEY_1_HEX, PROV_KEY_2_HEX, MFA_KEY_HEX, "legacy-env-secret-tp38"):
            self.assertNotIn(secret, logs)
        with StateStore.open(self.root / "state") as store:
            events_raw = json.dumps([
                store._db.execute("SELECT fields_json FROM operation_events").fetchall()
            ])
        for secret in (submitted_secret_1, submitted_secret_2, PROV_KEY_1_HEX, PROV_KEY_2_HEX):
            self.assertNotIn(secret, events_raw)

    def test_private_http_limited_trust_warning_on_provider_routes(self):
        env = {
            "HOST_URL": PRIV_HTTP_ORIGIN,
            "TECHPULSE_PRIVATE_HTTP_OPT_IN": "1",
            "TECHPULSE_AUTH_SECURITY_ACCEPTED": "1",
            "TECHPULSE_BOOTSTRAP_TOKEN": BOOTSTRAP_TOKEN,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_1_HEX,
        }
        AdminAuthService(self.root).initialize_fresh_marker()

        async def go():
            with patch.object(app_main, "STORAGE_DIR", str(self.root)), patch.dict(os.environ, env, clear=False):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app_main.app), base_url=PRIV_HTTP_ORIGIN
                ) as c:
                    setup = await c.post(
                        "/auth/setup",
                        headers={"Origin": PRIV_HTTP_ORIGIN},
                        json={"username": "admin", "password": ADMIN_PASS, "bootstrap_token": BOOTSTRAP_TOKEN},
                    )
                    self.assertEqual(setup.status_code, 200)
                    csrf = setup.json()["csrf_token"]
                    res = await c.post(
                        "/auth/providers/gemini/managed",
                        headers={"Origin": PRIV_HTTP_ORIGIN, "X-CSRF-Token": csrf},
                        json={"api_key": "private-http-test-key"},
                    )
                    self.assertEqual(res.status_code, 200, res.text)
                    self.assertIn("LIMITED-TRUST PRIVATE HTTP MODE", res.json()["transport_warning"])

                    # Missing protection key fails closed with 503 on managed write and rotation.
                    with patch.dict(os.environ, {"TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": ""}):
                        miss_set = await c.post(
                            "/auth/providers/gemini/managed",
                            headers={"Origin": PRIV_HTTP_ORIGIN, "X-CSRF-Token": csrf},
                            json={"api_key": "should-not-save"},
                        )
                        self.assertEqual(miss_set.status_code, 503)
                        self.assertNotIn("should-not-save", miss_set.text)
                        miss_rot = await c.post(
                            "/auth/providers/rotate-key",
                            headers={"Origin": PRIV_HTTP_ORIGIN, "X-CSRF-Token": csrf},
                            json={},
                        )
                        self.assertEqual(miss_rot.status_code, 503)

        self._run(go())


def main():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    shutil.rmtree(_TMP_STORAGE, ignore_errors=True)
    if not result.wasSuccessful():
        sys.exit(1)


if __name__ == "__main__":
    main()
