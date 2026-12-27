import asyncio
import json
import os
import shutil
import sys
import tempfile
from unittest.mock import patch

import httpx

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

# src.main creates storage directories at import time. Point it at a throwaway
# directory before import so the test never touches real episode data.
_TMP_STORAGE = tempfile.mkdtemp(prefix="techpulse-auth-test-")
os.environ["STORAGE_DIR"] = _TMP_STORAGE
os.environ.pop("API_SECRET_KEY", None)

from src import main as app_main  # noqa: E402
from src.settings import SettingsService

TEST_KEY = "test-secret-not-a-real-credential"
HOSTILE_SETTINGS = {"max_episodes_retained": 1}


def _client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_main.app), base_url="http://test"
    )


def _run(coro):
    return asyncio.run(coro)


class _env:
    """Set or clear API_SECRET_KEY for the duration of a block, then restore."""

    def __init__(self, value):
        self.value = value

    def __enter__(self):
        self.prev = os.environ.get("API_SECRET_KEY")
        if self.value is None:
            os.environ.pop("API_SECRET_KEY", None)
        else:
            os.environ["API_SECRET_KEY"] = self.value

    def __exit__(self, *exc):
        if self.prev is None:
            os.environ.pop("API_SECRET_KEY", None)
        else:
            os.environ["API_SECRET_KEY"] = self.prev


def _saved_config():
    path = os.path.join(_TMP_STORAGE, "config.json")
    if not os.path.exists(path):
        return {}
    with open(path) as fp:
        return json.load(fp)


# --- No key configured: read-only mode -------------------------------------

def test_no_key_get_api_is_allowed():
    async def go():
        with _env(None):
            async with _client() as c:
                r = await c.get("/api/episodes")
                assert r.status_code == 200, f"expected 200, got {r.status_code}"
    _run(go())


def test_no_key_post_is_rejected_and_does_not_mutate():
    async def go():
        with _env(None):
            async with _client() as c:
                r = await c.post("/api/settings", json=HOSTILE_SETTINGS)
                assert r.status_code == 401, f"expected 401, got {r.status_code}"
                assert "read-only" in r.json()["detail"].lower()
                assert "API_SECRET_KEY" in r.json()["detail"]
    _run(go())
    assert _saved_config().get("max_episodes_retained") != 1, "rejected POST still mutated config"


def test_no_key_other_mutating_routes_are_rejected():
    async def go():
        with _env(None):
            async with _client() as c:
                # /api/export-vault is retired (410) but stays behind the gate: auth comes first.
                for path in ("/api/refresh", "/api/refresh/cancel", "/api/refresh/reset",
                             "/api/settings/cleanup", "/api/chat", "/api/export-vault"):
                    r = await c.post(path, json={})
                    assert r.status_code == 401, f"POST {path}: expected 401, got {r.status_code}"
    _run(go())


def test_no_key_whitespace_only_key_counts_as_unset():
    async def go():
        with _env("   "):
            async with _client() as c:
                r = await c.post("/api/settings", json={})
                assert r.status_code == 401, f"expected 401, got {r.status_code}"
    _run(go())


# --- Key configured --------------------------------------------------------

def test_key_set_missing_header_is_rejected():
    async def go():
        with _env(TEST_KEY):
            async with _client() as c:
                for method, path in (("GET", "/api/episodes"), ("GET", "/api/refresh/status"), ("POST", "/api/settings")):
                    r = await c.request(method, path, json={} if method == "POST" else None)
                    assert r.status_code == 401, f"{method} {path}: expected 401, got {r.status_code}"
    _run(go())


def test_key_set_wrong_header_is_rejected():
    async def go():
        with _env(TEST_KEY):
            async with _client() as c:
                for method, path in (("GET", "/api/episodes"), ("GET", "/api/refresh/status"), ("POST", "/api/settings")):
                    r = await c.request(
                        method, path, headers={"X-API-Key": "wrong"},
                        json={} if method == "POST" else None,
                    )
                    assert r.status_code == 401, f"{method} {path}: expected 401, got {r.status_code}"
    _run(go())


def test_key_set_correct_header_is_accepted_on_get_and_post():
    async def go():
        with _env(TEST_KEY):
            async with _client() as c:
                h = {"X-API-Key": TEST_KEY}
                r = await c.get("/api/episodes", headers=h)
                assert r.status_code == 200, f"GET: expected 200, got {r.status_code}"
                r = await c.post("/api/settings", headers=h, json={})
                assert r.status_code == 422, f"incomplete Settings must fail, got {r.status_code}"
    _run(go())


def test_authenticated_settings_expose_credential_status_without_values():
    config = {"max_episodes_retained": 14, "cron_schedule": "0 7 * * *",
              "timezone_id": "Asia/Singapore", "chat_provider": "gemini",
              "chat_model": "gemini-3.6-flash"}
    with tempfile.TemporaryDirectory(prefix="techpulse-auth-settings-") as root:
        SettingsService(root).save(config, expected_revision=0, initialization="fresh")

        async def go():
            with _env(TEST_KEY), patch.object(app_main, "STORAGE_DIR", root), patch.dict(
                os.environ, {"GEMINI_API_KEY": "fixture-gemini-secret",
                             "OPENROUTER_API_KEY": "fixture-router-secret"}):
                async with _client() as c:
                    return await c.get("/api/settings", headers={"X-API-Key": TEST_KEY})

        response = _run(go())
        assert response.status_code == 200, response.text
        assert response.json()["provider_credentials"]["gemini"] == {
            "source": "environment", "status": "present_unverified"}
        assert response.json()["provider_credentials"]["openrouter"] == {
            "source": "environment", "status": "present_unverified"}
        assert "fixture-gemini-secret" not in response.text
        assert "fixture-router-secret" not in response.text


def test_authenticated_fresh_settings_expose_only_approved_defaults():
    async def go(root):
        with _env(TEST_KEY), patch.object(app_main, "STORAGE_DIR", root):
            async with _client() as c:
                return await c.get("/api/settings", headers={"X-API-Key": TEST_KEY})

    with tempfile.TemporaryDirectory(prefix="techpulse-fresh-settings-") as root:
        response = _run(go(root))
        assert response.status_code == 409
        assert response.json()["detail"] == {
            "message": "Settings require explicit fresh initialization",
            "initialization": "fresh",
            "fresh_defaults": {"max_episodes_retained": 14,
                               "timezone_id": "Asia/Singapore"}}
        assert "cron_schedule" not in response.text
    with tempfile.TemporaryDirectory(prefix="techpulse-migrate-settings-") as root:
        with open(os.path.join(root, "config.json"), "w") as stream:
            stream.write("{}")
        response = _run(go(root))
        assert response.status_code == 409
        assert response.json()["detail"]["initialization"] == "migrate"
        assert "fresh_defaults" not in response.json()["detail"]


def test_saved_settings_survive_storage_stat_read_failure():
    config = {"max_episodes_retained": 14, "cron_schedule": "0 7 * * *",
              "timezone_id": "Asia/Singapore", "chat_provider": "gemini",
              "chat_model": "gemini-3.6-flash"}
    with tempfile.TemporaryDirectory(prefix="techpulse-stats-settings-") as root:
        SettingsService(root).save(config, expected_revision=0, initialization="fresh")
        async def go():
            with _env(TEST_KEY), patch.object(app_main, "STORAGE_DIR", root), \
                 patch.object(app_main, "get_storage_stats", side_effect=OSError("offline")):
                async with _client() as c:
                    return await c.get("/api/settings", headers={"X-API-Key": TEST_KEY})
        response = _run(go())
        assert response.status_code == 200
        assert response.json()["revision"] == 1
        assert response.json()["storage_status"] == "unavailable"
        assert response.json()["storage"] is None


def test_key_set_non_ascii_header_is_rejected_not_crashed():
    # hmac.compare_digest raises TypeError on non-ASCII str; the dependency must
    # compare bytes so a hostile header yields 401, not a 500.
    async def go():
        with _env(TEST_KEY):
            async with _client() as c:
                r = await c.get("/api/episodes", headers={"X-API-Key": "café".encode("utf-8")})
                assert r.status_code == 401, f"expected 401, got {r.status_code}"
    _run(go())


# --- Always open -----------------------------------------------------------

def test_healthz_open_in_both_modes():
    async def go():
        for value in (None, TEST_KEY):
            with _env(value):
                async with _client() as c:
                    r = await c.get("/healthz")
                    assert r.status_code == 200, f"key={value!r}: expected 200, got {r.status_code}"
    _run(go())


# --- TP22 / TP27 / TP29 routes ---------------------------------------------

def test_audio_export_and_health_routes_require_the_key_or_an_admin_session():
    async def go():
        with _env(TEST_KEY):
            async with _client() as c:
                for path in ("/audio/ep-142.mp3", "/api/episodes/ep-142/export-zip",
                             "/api/source-health", "/api/export-markdown/ep-142"):
                    for headers in ({}, {"X-API-Key": "wrong"}):
                        r = await c.get(path, headers=headers)
                        assert r.status_code == 401, f"GET {path} {headers}: expected 401, got {r.status_code}"
                r = await c.get("/api/source-health", headers={"X-API-Key": TEST_KEY})
                assert r.status_code == 200 and "source_health" in r.json()
                for path in ("/api/export-markdown/ep-142", "/api/episodes/ep-142/export-zip"):
                    r = await c.get(path, headers={"X-API-Key": TEST_KEY})
                    assert r.status_code in (404, 409, 410), f"{path}: {r.status_code}"
                r = await c.post("/api/export-vault", json={}, headers={"X-API-Key": TEST_KEY})
                assert r.status_code == 410, f"retired export-vault must be Gone, got {r.status_code}"
                r = await c.get("/feed.xml")
                assert r.status_code == 410, "Podcast RSS stays retired and unauthenticated routes expose nothing"
    _run(go())


def test_cookie_session_cutover_and_csrf_origin_enforcement():
    class _BState:
        account_present = True
        marker_state = "closed"

    class _Service:
        def __init__(self, _root):
            pass

        def bootstrap_state(self):
            return _BState()

        def validate_session(self, token):
            return (object(), "csrf-tok-1") if token == "good" else None

    async def go():
        # When security acceptance is inactive, session cookie is rejected everywhere.
        with _env(TEST_KEY), patch.object(app_main, "AdminAuthService", _Service), patch.object(
                app_main, "is_security_acceptance_active", return_value=False):
            async with _client() as c:
                good = {app_main.SESSION_COOKIE_NAME: "good"}
                assert (await c.get("/audio/ep-424242.mp3", cookies=good)).status_code == 401
                assert (await c.get("/api/episodes", cookies=good)).status_code == 401

        # When security acceptance is active, valid session authorizes safe reads on /audio/* and /api/*,
        # forged cookie fails 401, and mutating /api/* requires matching Origin + X-CSRF-Token.
        with _env(TEST_KEY), patch.dict(os.environ, {"HOST_URL": "https://app.example.test"}, clear=False), patch.object(
                app_main, "AdminAuthService", _Service), patch.object(
                app_main, "is_security_acceptance_active", return_value=True):
            async with _client() as c:
                good = {app_main.SESSION_COOKIE_NAME: "good"}
                forged = {app_main.SESSION_COOKIE_NAME: "forged"}
                assert (await c.get("/audio/ep-424242.mp3", cookies=good)).status_code == 404
                assert (await c.get("/audio/ep-424242.mp3", cookies=forged)).status_code == 401
                assert (await c.get("/api/source-health", cookies=good)).status_code == 200
                assert (await c.get("/api/episodes", cookies=good)).status_code == 200
                assert (await c.get("/api/episodes", cookies=forged)).status_code == 401
                # Mutating request without Origin or CSRF fails closed with 403.
                assert (await c.post("/api/refresh", cookies=good, json={})).status_code == 403
                assert (await c.post(
                    "/api/refresh",
                    cookies=good,
                    headers={"Origin": "https://app.example.test"},
                    json={},
                )).status_code == 403
                assert (await c.post(
                    "/api/refresh",
                    cookies=good,
                    headers={"X-CSRF-Token": "csrf-tok-1"},
                    json={},
                )).status_code == 403
                # Valid Origin + CSRF passes auth (may return 503 if run_coordinator is uninitialized).
                authed_post = await c.post(
                    "/api/refresh",
                    cookies=good,
                    headers={
                        "Origin": "https://app.example.test",
                        "X-CSRF-Token": "csrf-tok-1",
                    },
                    json={},
                )
                assert authed_post.status_code not in (401, 403), authed_post.text
    _run(go())


# --- Meta-test -------------------------------------------------------------

def test_every_api_route_requires_auth():
    unprotected = []
    seen = 0
    for route in app_main.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        seen += 1
        calls = [d.call for d in route.dependant.dependencies]
        if app_main.require_auth not in calls:
            methods = ",".join(sorted(getattr(route, "methods", []) or []))
            unprotected.append(f"{methods} {path}")
    assert seen >= 12, f"expected at least 12 /api/ routes, found {seen}"
    assert not unprotected, (
        "Every /api/* route must declare Depends(require_auth). A route was added "
        "without it, which leaves it unauthenticated: " + "; ".join(unprotected)
    )


def main():
    tests = [
        test_no_key_get_api_is_allowed,
        test_no_key_post_is_rejected_and_does_not_mutate,
        test_no_key_other_mutating_routes_are_rejected,
        test_no_key_whitespace_only_key_counts_as_unset,
        test_key_set_missing_header_is_rejected,
        test_key_set_wrong_header_is_rejected,
        test_key_set_correct_header_is_accepted_on_get_and_post,
        test_authenticated_settings_expose_credential_status_without_values,
        test_authenticated_fresh_settings_expose_only_approved_defaults,
        test_saved_settings_survive_storage_stat_read_failure,
        test_key_set_non_ascii_header_is_rejected_not_crashed,
        test_healthz_open_in_both_modes,
        test_audio_export_and_health_routes_require_the_key_or_an_admin_session,
        test_cookie_session_cutover_and_csrf_origin_enforcement,
        test_every_api_route_requires_auth,
    ]
    failures = 0
    try:
        for t in tests:
            try:
                t()
                print(f"✓ {t.__name__}")
            except AssertionError as e:
                failures += 1
                print(f"✗ {t.__name__} FAILED: {e}")
            except Exception as e:
                failures += 1
                print(f"✗ {t.__name__} ERRORED: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(_TMP_STORAGE, ignore_errors=True)

    print("\n=======================================================")
    if failures:
        print(f"{failures} TEST(S) FAILED")
    else:
        print("ALL AUTH TESTS PASSED")
    print("=======================================================")

    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
