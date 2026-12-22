"""Unit and ASGI tests for Wave 2 PR 1 audio-only session cookie & static Cache-Control."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


async def _asgi_request(app, method, path, *, headers=None, cookies=None, json_body=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="https://techpulse.example.test",
        cookies=cookies or {},
    ) as client:
        return await client.request(method, path, headers=headers or {}, json=json_body)


class AudioSessionAndCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-audio-sess-")
        self.addCleanup(self.tmp.cleanup)
        self.secret = "wave2-unit-test-secret-0123456789abcdef"
        env = {
            "STORAGE_DIR": self.tmp.name,
            "API_SECRET_KEY": self.secret,
            "HOST_URL": "https://techpulse.example.test",
            "TECHPULSE_PRIVATE_HTTP_OPT_IN": "0",
        }
        self._env_patch = patch.dict(os.environ, env, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        import src.main as main_mod
        self.main = main_mod
        self._storage_patch = patch.multiple(
            main_mod,
            STORAGE_DIR=self.tmp.name,
            EPISODES_DIR=os.path.join(self.tmp.name, "episodes"),
            AUDIO_DIR=os.path.join(self.tmp.name, "audio"),
        )
        os.makedirs(os.path.join(self.tmp.name, "episodes"), exist_ok=True)
        os.makedirs(os.path.join(self.tmp.name, "audio"), exist_ok=True)
        self._storage_patch.start()
        self.addCleanup(self._storage_patch.stop)

        # Copy real seed_data ep-142 mp3 + json fixture so mutagen & audio_availability pass
        import shutil
        shutil.copyfile(
            REPO_ROOT / "seed_data" / "audio" / "ep-142.mp3",
            os.path.join(self.tmp.name, "audio", "ep-142.mp3"),
        )
        shutil.copyfile(
            REPO_ROOT / "seed_data" / "episodes" / "ep-142.json",
            os.path.join(self.tmp.name, "episodes", "ep-142.json"),
        )

    async def test_audio_session_requires_api_key_and_sets_hardened_cookie(self):
        unauth = await _asgi_request(self.main.app, "POST", "/api/audio-session")
        self.assertEqual(unauth.status_code, 401)

        bad_key = await _asgi_request(
            self.main.app, "POST", "/api/audio-session", headers={"X-API-Key": "wrong"}
        )
        self.assertEqual(bad_key.status_code, 401)

        ok = await _asgi_request(
            self.main.app, "POST", "/api/audio-session", headers={"X-API-Key": self.secret}
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.headers.get("cache-control"), "no-store")
        set_cookie = ok.headers.get("set-cookie", "")
        self.assertIn("techpulse_audio_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Path=/audio/", set_cookie)
        self.assertIn("SameSite=lax", set_cookie)
        self.assertIn("Secure", set_cookie)

    async def test_private_http_opt_in_omits_secure_flag_only_when_opted_in(self):
        with patch.dict(
            os.environ,
            {"HOST_URL": "http://127.0.0.1:18090", "TECHPULSE_PRIVATE_HTTP_OPT_IN": "1"},
            clear=False,
        ):
            ok = await _asgi_request(
                self.main.app, "POST", "/api/audio-session", headers={"X-API-Key": self.secret}
            )
        self.assertEqual(ok.status_code, 200)
        set_cookie = ok.headers.get("set-cookie", "")
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("Path=/audio/", set_cookie)
        self.assertNotIn("; Secure", set_cookie)

        with patch.dict(
            os.environ,
            {"HOST_URL": "http://127.0.0.1:18090", "TECHPULSE_PRIVATE_HTTP_OPT_IN": "0"},
            clear=False,
        ):
            fail_closed = await _asgi_request(
                self.main.app, "POST", "/api/audio-session", headers={"X-API-Key": self.secret}
            )
        self.assertEqual(fail_closed.status_code, 200)
        self.assertIn("Secure", fail_closed.headers.get("set-cookie", ""))

    async def test_audio_cookie_allows_range_audio_only_and_never_api_routes(self):
        no_auth = await _asgi_request(self.main.app, "GET", "/audio/ep-142.mp3")
        self.assertEqual(no_auth.status_code, 401)

        mint = await _asgi_request(
            self.main.app, "POST", "/api/audio-session", headers={"X-API-Key": self.secret}
        )
        token = mint.cookies.get("techpulse_audio_session")
        self.assertTrue(token)

        full = await _asgi_request(
            self.main.app,
            "GET",
            "/audio/ep-142.mp3",
            cookies={"techpulse_audio_session": token},
        )
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.headers.get("accept-ranges"), "bytes")

        head = await _asgi_request(
            self.main.app,
            "HEAD",
            "/audio/ep-142.mp3",
            cookies={"techpulse_audio_session": token},
        )
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.headers.get("accept-ranges"), "bytes")
        self.assertEqual(head.content, b"")

        rng = await _asgi_request(
            self.main.app,
            "GET",
            "/audio/ep-142.mp3",
            headers={"Range": "bytes=0-15"},
            cookies={"techpulse_audio_session": token},
        )
        self.assertEqual(rng.status_code, 206)
        self.assertEqual(len(rng.content), 16)

        # Cookie MUST NOT authorize /api/* routes
        api_get = await _asgi_request(
            self.main.app,
            "GET",
            "/api/episodes",
            cookies={"techpulse_audio_session": token},
        )
        self.assertEqual(api_get.status_code, 401)

        api_post = await _asgi_request(
            self.main.app,
            "POST",
            "/api/settings",
            cookies={"techpulse_audio_session": token},
            json_body={"max_episodes_retained": 10},
        )
        self.assertEqual(api_post.status_code, 401)

        # Tampered and expired cookies MUST fail closed (401)
        tampered = await _asgi_request(
            self.main.app,
            "GET",
            "/audio/ep-142.mp3",
            cookies={"techpulse_audio_session": token[:-1] + ("0" if token[-1] != "0" else "1")},
        )
        self.assertEqual(tampered.status_code, 401)

        expired_tok = self.main._sign_audio_session_token(self.secret, int(time.time()) - 10)
        expired = await _asgi_request(
            self.main.app,
            "GET",
            "/audio/ep-142.mp3",
            cookies={"techpulse_audio_session": expired_tok},
        )
        self.assertEqual(expired.status_code, 401)

        # Malformed non-ASCII / oversized cookies MUST fail closed with 401 (never 500)
        # Use raw ASGI scope so latin-1 bytes reach Starlette without httpx ASCII rejection.
        for bad_tok in (
            "\u00b2." + ("a" * 64),
            "9999999999." + ("\u00e9" * 64),
            ("9" * 5000) + "." + ("a" * 64),
        ):
            cookie_bytes = f"techpulse_audio_session={bad_tok}".encode("latin-1")
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "https",
                "path": "/audio/ep-142.mp3",
                "raw_path": b"/audio/ep-142.mp3",
                "query_string": b"",
                "headers": [
                    (b"host", b"techpulse.example.test"),
                    (b"cookie", cookie_bytes),
                ],
                "client": ("127.0.0.1", 12345),
                "server": ("techpulse.example.test", 443),
            }
            sent = []

            async def _recv():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def _send(msg):
                sent.append(msg)

            await self.main.app(scope, _recv, _send)
            start = next(m for m in sent if m["type"] == "http.response.start")
            self.assertEqual(start["status"], 401)

    async def test_static_css_and_js_set_cache_control_no_cache(self):
        for path in ("/static/styles.css", "/static/js/audio.js"):
            res = await _asgi_request(self.main.app, "GET", path)
            self.assertEqual(res.status_code, 200, path)
            self.assertEqual(res.headers.get("cache-control"), "no-cache", path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
