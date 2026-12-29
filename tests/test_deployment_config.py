"""Fixture-only tests for generic deployment preflight, serve, and healthcheck."""

import asyncio
import base64
from contextlib import contextmanager
import http.client
import http.server
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from unittest.mock import patch

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML optional outside dev venv
    yaml = None

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.auth import (  # noqa: E402
    AdminAuthService,
    TransportPolicyError,
    validate_origin,
    validate_proxy_and_client_ip,
)
from src.auth.service import _PRIVATE_HTTP_WARNING  # noqa: E402
from src.settings import (  # noqa: E402
    COMPOSE_SECRET_ENV_NAMES,
    DeploymentConfigError,
    SettingsService,
    _cli_main,
    render_compose_model,
    resolve_configured_app_base,
    resolve_runtime_storage_dir,
    run_listener_serve,
    run_loopback_healthcheck,
    validate_data_dir,
    validate_deployment_config,
    validate_listener_port,
    validate_storage_dir,
)


def _b64_key(byte_val: int) -> str:
    return base64.b64encode(bytes([byte_val]) * 32).decode("ascii")


def _hex_key(byte_val: int) -> str:
    return (bytes([byte_val]) * 32).hex()


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def _loopback_healthz_server(*, status: int, payload: object):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path != "/healthz":
                self.send_response(404)
                self.end_headers()
                return
            raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class DeploymentConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="techpulse-tp25-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _install_a_env(self) -> dict[str, str]:
        return {
            "HOST_URL": "https://alpha.example.test",
            "PORT": "8443",
            "TECHPULSE_LISTEN_PORT": "9101",
            "TRUSTED_PROXIES": "172.20.0.0/16,10.24.0.10/32",
            "TECHPULSE_PRIVATE_HTTP_OPT_IN": "0",
            "STORAGE_DIR": "/var/lib/techpulse-alpha",
            "TECHPULSE_DATA_DIR": "/srv/alpha/data",
            "API_SECRET_KEY": "alpha-api-secret-fixture-value-001",
            "GEMINI_API_KEY": "alpha-gemini-fixture-value-002",
            "OPENROUTER_API_KEY": "alpha-openrouter-fixture-value-003",
            "TECHPULSE_BOOTSTRAP_TOKEN": "alpha-bootstrap-fixture-value-004",
            "TECHPULSE_MFA_ENCRYPTION_KEY": _hex_key(0x11),
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": _b64_key(0x22),
        }

    def _install_b_env(self) -> dict[str, str]:
        return {
            "HOST_URL": "http://127.0.0.1:18080",
            "PORT": "18080",
            "TECHPULSE_LISTEN_PORT": "9202",
            "TRUSTED_PROXIES": "",
            "TECHPULSE_PRIVATE_HTTP_OPT_IN": "1",
            "STORAGE_DIR": "/app/data",
            "TECHPULSE_DATA_DIR": "techpulse_b_data",
            "API_SECRET_KEY": "beta-api-secret-fixture-value-101",
            "GEMINI_API_KEY": "",
            "OPENROUTER_API_KEY": "",
            "TECHPULSE_BOOTSTRAP_TOKEN": "beta-bootstrap-fixture-value-104",
            "TECHPULSE_MFA_ENCRYPTION_KEY": _hex_key(0x33),
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": _b64_key(0x44),
        }

    def test_two_independent_installations_propagate_ports_storage_and_transport_policy(self):
        env_a = self._install_a_env()
        env_b = self._install_b_env()

        cfg_a = validate_deployment_config(env_a)
        cfg_b = validate_deployment_config(env_b)

        self.assertEqual((cfg_a.host_port, cfg_a.listen_port), (8443, 9101))
        self.assertEqual(cfg_a.host_url, "https://alpha.example.test")
        self.assertEqual(cfg_a.transport_policy.mode, "https_public")
        self.assertTrue(cfg_a.transport_policy.cookie_secure)
        self.assertIsNone(cfg_a.transport_policy.transport_warning)
        self.assertEqual(cfg_a.storage_dir, "/var/lib/techpulse-alpha")
        self.assertEqual(cfg_a.data_dir, "/srv/alpha/data")
        self.assertEqual(resolve_configured_app_base(env_a), "https://alpha.example.test")

        self.assertEqual((cfg_b.host_port, cfg_b.listen_port), (18080, 9202))
        self.assertEqual(cfg_b.host_url, "http://127.0.0.1:18080")
        self.assertEqual(cfg_b.transport_policy.mode, "private_http_limited_trust")
        self.assertFalse(cfg_b.transport_policy.cookie_secure)
        self.assertTrue(cfg_b.transport_policy.cookie_httponly)
        self.assertEqual(cfg_b.transport_policy.cookie_samesite, "lax")
        self.assertEqual(cfg_b.transport_policy.transport_warning, _PRIVATE_HTTP_WARNING)
        self.assertEqual(cfg_b.storage_dir, "/app/data")
        self.assertEqual(cfg_b.data_dir, "techpulse_b_data")
        self.assertEqual(resolve_configured_app_base(env_b), "http://127.0.0.1:18080")

        model_a = render_compose_model(cfg_a)
        model_b = render_compose_model(cfg_b)

        self.assertIn('"8443:9101"', model_a)
        self.assertIn("- TECHPULSE_LISTEN_PORT=9101", model_a)
        self.assertIn("- PORT=8443", model_a)
        self.assertIn("- HOST_URL=https://alpha.example.test", model_a)
        self.assertIn("- TRUSTED_PROXIES=172.20.0.0/16,10.24.0.10/32", model_a)
        self.assertIn("- TECHPULSE_PRIVATE_HTTP_OPT_IN=0", model_a)
        self.assertIn("- /srv/alpha/data:/var/lib/techpulse-alpha", model_a)
        self.assertNotIn("\nvolumes:\n", model_a)

        if yaml is not None:
            parsed_a = yaml.safe_load(model_a)
            self.assertEqual(parsed_a["services"]["techpulse-os"]["ports"], ["8443:9101"])
            self.assertIn("TECHPULSE_LISTEN_PORT=9101", parsed_a["services"]["techpulse-os"]["environment"])
            self.assertIn("HOST_URL=https://alpha.example.test", parsed_a["services"]["techpulse-os"]["environment"])
            self.assertEqual(parsed_a["services"]["techpulse-os"]["volumes"], ["/srv/alpha/data:/var/lib/techpulse-alpha"])
            self.assertNotIn("volumes", parsed_a)

        self.assertIn('"18080:9202"', model_b)
        self.assertIn("- TECHPULSE_LISTEN_PORT=9202", model_b)
        self.assertIn("- PORT=18080", model_b)
        self.assertIn("- HOST_URL=http://127.0.0.1:18080", model_b)
        self.assertIn("- TECHPULSE_PRIVATE_HTTP_OPT_IN=1", model_b)
        self.assertIn("- techpulse_b_data:/app/data", model_b)
        self.assertIn("\nvolumes:\n  techpulse_b_data:\n    driver: local", model_b)

        if yaml is not None:
            parsed_b = yaml.safe_load(model_b)
            self.assertEqual(parsed_b["services"]["techpulse-os"]["ports"], ["18080:9202"])
            self.assertIn("TECHPULSE_LISTEN_PORT=9202", parsed_b["services"]["techpulse-os"]["environment"])
            self.assertIn("HOST_URL=http://127.0.0.1:18080", parsed_b["services"]["techpulse-os"]["environment"])
            self.assertEqual(parsed_b["services"]["techpulse-os"]["volumes"], ["techpulse_b_data:/app/data"])
            self.assertEqual(parsed_b["volumes"], {"techpulse_b_data": {"driver": "local"}})

        for model, env in ((model_a, env_a), (model_b, env_b)):
            self.assertNotIn("TECHPULSE_AUTH_SECURITY_ACCEPTED", model)
            self.assertNotIn("docker.sock", model)
            for secret_name in COMPOSE_SECRET_ENV_NAMES:
                self.assertIn(f"- {secret_name}\n", model)
                secret_val = env.get(secret_name, "")
                if secret_val:
                    self.assertNotIn(secret_val, model)
                    self.assertNotIn(secret_val, repr(cfg_a))
                    self.assertNotIn(secret_val, repr(cfg_b))

        # Verify serve and healthcheck both propagate exact TECHPULSE_LISTEN_PORT when PORT differs
        served_ports = []
        run_listener_serve(
            env_a,
            runner=lambda target, **kw: served_ports.append((target, kw)),
        )
        run_listener_serve(
            env_b,
            runner=lambda target, **kw: served_ports.append((target, kw)),
        )
        self.assertEqual(
            served_ports,
            [
                ("src.main:app", {"host": "0.0.0.0", "port": 9101, "workers": 1}),
                ("src.main:app", {"host": "0.0.0.0", "port": 9202, "workers": 1}),
            ],
        )

        probed_urls = []
        for env, expected_url in (
            (env_a, "http://127.0.0.1:9101/healthz"),
            (env_b, "http://127.0.0.1:9202/healthz"),
        ):
            def _opener(req, timeout=0):
                probed_urls.append(req.full_url)
                return _FakeHTTPResponse(
                    200,
                    json.dumps({"status": "healthy", "service": "techpulse-os"}).encode("utf-8"),
                )
            payload = run_loopback_healthcheck(env, opener=_opener)
            self.assertEqual(payload["status"], "healthy")
            self.assertEqual(probed_urls[-1], expected_url)

        # Verify proxy allowlist and separate storage roots across both installations
        client_ip = validate_proxy_and_client_ip(
            cfg_a.transport_policy,
            peer_ip="172.20.0.5",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "alpha.example.test",
                "X-Forwarded-For": "203.0.113.42",
            },
        )
        self.assertEqual(client_ip, "203.0.113.42")
        validate_origin(cfg_a.transport_policy, {"Origin": "https://alpha.example.test"})
        with self.assertRaises(TransportPolicyError):
            validate_proxy_and_client_ip(
                cfg_a.transport_policy,
                peer_ip="198.51.100.20",
                headers={"X-Forwarded-For": "203.0.113.42"},
            )
        with self.assertRaises(TransportPolicyError):
            validate_proxy_and_client_ip(
                cfg_a.transport_policy,
                peer_ip="172.20.0.5",
                headers={"X-Forwarded-Proto": "http", "X-Forwarded-Host": "alpha.example.test"},
            )

        root_a = self.root / "storage_a"
        root_b = self.root / "storage_b"
        SettingsService(root_a).save(
            {
                "max_episodes_retained": 21,
                "cron_schedule": "0 5 * * *",
                "timezone_id": "Asia/Singapore",
                "chat_provider": "gemini",
                "chat_model": "gemini-3.6-flash",
            },
            expected_revision=0,
            initialization="fresh",
        )
        SettingsService(root_b).save(
            {
                "max_episodes_retained": 7,
                "cron_schedule": "30 8 * * *",
                "timezone_id": "UTC",
                "chat_provider": "gemini",
                "chat_model": "gemini-3.6-flash",
            },
            expected_revision=0,
            initialization="fresh",
        )
        self.assertEqual(SettingsService(root_a).read()["config"]["max_episodes_retained"], 21)
        self.assertEqual(SettingsService(root_b).read()["config"]["max_episodes_retained"], 7)

        snap_b, _ = AdminAuthService(root_b).get_status(environ=env_b)
        self.assertEqual(snap_b.transport.transport_warning, _PRIVATE_HTTP_WARNING)
        self.assertFalse(snap_b.transport.cookie_secure)

    def test_serve_and_healthcheck_do_not_require_host_url_and_default_only_when_unset(self):
        captured = []
        port = run_listener_serve({}, runner=lambda target, **kw: captured.append((target, kw)))
        self.assertEqual(port, 8000)
        self.assertEqual(captured[-1], ("src.main:app", {"host": "0.0.0.0", "port": 8000, "workers": 1}))

        port2 = run_listener_serve(
            {"TECHPULSE_LISTEN_PORT": "9333", "PORT": "18080"},
            runner=lambda target, **kw: captured.append((target, kw)),
        )
        self.assertEqual(port2, 9333)
        self.assertEqual(captured[-1], ("src.main:app", {"host": "0.0.0.0", "port": 9333, "workers": 1}))

        seen = []
        run_loopback_healthcheck(
            {"TECHPULSE_LISTEN_PORT": "9333", "PORT": "18080"},
            opener=lambda req, timeout=0: (
                seen.append(req.full_url)
                or _FakeHTTPResponse(200, b'{"status":"healthy","service":"techpulse-os"}')
            ),
        )
        self.assertEqual(seen, ["http://127.0.0.1:9333/healthz"])

        # preflight and /feed.xml app-base resolution MUST fail closed when HOST_URL is missing
        with self.assertRaises(DeploymentConfigError):
            validate_deployment_config({})
        with self.assertRaises(DeploymentConfigError):
            resolve_configured_app_base({})

    def test_cli_preflight_serve_and_healthcheck_subprocesses(self):
        env_a = self._install_a_env()
        base_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHON_DOTENV_DISABLED": "1",
        }

        ok_preflight = subprocess.run(
            [sys.executable, "-m", "src.settings", "preflight"],
            cwd=str(REPO_ROOT),
            env={**base_env, **env_a},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ok_preflight.returncode, 0, ok_preflight.stderr)
        self.assertIn('"8443:9101"', ok_preflight.stdout)
        for secret_name in COMPOSE_SECRET_ENV_NAMES:
            if env_a[secret_name]:
                self.assertNotIn(env_a[secret_name], ok_preflight.stdout)
                self.assertNotIn(env_a[secret_name], ok_preflight.stderr)

        bad_preflight = subprocess.run(
            [
                sys.executable,
                "-m",
                "src.settings",
                "preflight",
            ],
            cwd=str(REPO_ROOT),
            env={
                **base_env,
                **env_a,
                "TECHPULSE_LISTEN_PORT": "8000;id",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(bad_preflight.returncode, 0)
        self.assertEqual(bad_preflight.stdout, "")
        for secret_name in COMPOSE_SECRET_ENV_NAMES:
            if env_a[secret_name]:
                self.assertNotIn(env_a[secret_name], bad_preflight.stderr)

        bad_serve = subprocess.run(
            [sys.executable, "-m", "src.settings", "serve"],
            cwd=str(REPO_ROOT),
            env={**base_env, "TECHPULSE_LISTEN_PORT": "notaport"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(bad_serve.returncode, 0)

        bad_hc_port = subprocess.run(
            [sys.executable, "-m", "src.settings", "healthcheck"],
            cwd=str(REPO_ROOT),
            env={**base_env, "TECHPULSE_LISTEN_PORT": "8000;id"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(bad_hc_port.returncode, 0)

        # Verify CLI entrypoint wiring for serve and healthcheck unconditionally offline
        cli_served = []
        with patch.dict(os.environ, {"TECHPULSE_LISTEN_PORT": "9444", "PORT": "18080"}, clear=True), \
             patch("uvicorn.run", side_effect=lambda target, **kw: cli_served.append((target, kw))):
            self.assertEqual(_cli_main(["serve"]), 0)
        self.assertEqual(
            cli_served,
            [("src.main:app", {"host": "0.0.0.0", "port": 9444, "workers": 1})],
        )

        hc_urls = []
        proxy_settings = []

        class _MockOpener:
            def open(self, req, timeout=0):
                hc_urls.append(req.full_url)
                return _FakeHTTPResponse(200, b'{"status":"healthy","service":"techpulse-os"}')

        def _fake_build_opener(*handlers):
            for handler in handlers:
                if isinstance(handler, urllib.request.ProxyHandler):
                    proxy_settings.append(dict(handler.proxies))
            return _MockOpener()

        with patch.dict(
            os.environ,
            {
                "TECHPULSE_LISTEN_PORT": "9444",
                "PORT": "18080",
                "HTTP_PROXY": "http://198.51.100.99:3128",
                "http_proxy": "http://198.51.100.99:3128",
            },
            clear=True,
        ), patch("urllib.request.build_opener", side_effect=_fake_build_opener):
            self.assertEqual(_cli_main(["healthcheck"]), 0)
        self.assertEqual(hc_urls, ["http://127.0.0.1:9444/healthz"])
        self.assertEqual(proxy_settings, [{}])

        class _UnhealthyOpener:
            def open(self, req, timeout=0):
                return _FakeHTTPResponse(503, b'{"status":"unhealthy","service":"techpulse-os"}')

        with patch.dict(os.environ, {"TECHPULSE_LISTEN_PORT": "9444"}, clear=True), \
             patch("urllib.request.build_opener", return_value=_UnhealthyOpener()):
            self.assertEqual(_cli_main(["healthcheck"]), 1)

        # Also exercise a real loopback HTTP server subprocess whenever the OS permits loopback sockets
        with _loopback_healthz_server(
            status=200,
            payload={"status": "healthy", "service": "techpulse-os"},
        ) as port:
            hc_ok = subprocess.run(
                [sys.executable, "-m", "src.settings", "healthcheck"],
                cwd=str(REPO_ROOT),
                env={
                    **base_env,
                    "TECHPULSE_LISTEN_PORT": str(port),
                    "PORT": "8000",
                },
                capture_output=True,
                text=True,
                check=False,
            )
            sandbox_blocked_loopback = (
                hc_ok.returncode != 0
                and "URLError" in hc_ok.stderr
                and os.environ.get("CI", "").lower() != "true"
            )
            if not sandbox_blocked_loopback:
                self.assertEqual(hc_ok.returncode, 0, hc_ok.stderr)
                with _loopback_healthz_server(
                    status=503,
                    payload={"status": "unhealthy", "service": "techpulse-os"},
                ) as bad_port:
                    hc_fail = subprocess.run(
                        [sys.executable, "-m", "src.settings", "healthcheck"],
                        cwd=str(REPO_ROOT),
                        env={**base_env, "TECHPULSE_LISTEN_PORT": str(bad_port)},
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(hc_fail.returncode, 0)

    def test_negative_ports_origins_proxies_storage_and_key_separation(self):
        for bad_port in (
            "0",
            "-1",
            "65536",
            "+8000",
            "08000",
            "8000.0",
            "   ",
            " 8000",
            "8000 ",
            "true",
            True,
            False,
            "8000;rm -rf /",
            "8000\n",
            "$(id)",
        ):
            with self.assertRaises(DeploymentConfigError, msg=f"accepted {bad_port!r}"):
                validate_listener_port(bad_port, env_name="TECHPULSE_LISTEN_PORT")
            env_bad_port = self._install_a_env()
            env_bad_port["PORT"] = bad_port
            with self.assertRaises(DeploymentConfigError, msg=f"accepted PORT={bad_port!r}"):
                validate_deployment_config(env_bad_port)

        for bad_host in (
            "",
            "   ",
            "ftp://example.test",
            "https://user:pass@example.test",
            "https://example.test/subpath",
            "https://example.test?query=1",
            "https://example.test#frag",
            "http://public.example.test",
            "http://127.0.0.1:8000",
            "https://foo\x00bar.test",
            "https://foo\nbar.test",
            "https://foo\rbar.test",
            "https://foo\tbar.test",
            "https://foo bar.test",
            " https://alpha.example.test",
            'https://foo"bar.test',
            "https://foo'bar.test",
            "https://foo`bar.test",
            "https://foo${BAR}.test",
            "https://foo$bar.test",
            "https://foo\\bar.test",
            "https://foo_bar.test",
            "https://-bad.test",
            "https://bad..test",
            "https://bad.test.",
            "https://f\u00f3o.test",
        ):
            env_bad = self._install_a_env()
            env_bad["HOST_URL"] = bad_host
            env_bad["TECHPULSE_PRIVATE_HTTP_OPT_IN"] = "0"
            with self.assertRaises(DeploymentConfigError, msg=f"accepted HOST_URL={bad_host!r}"):
                validate_deployment_config(env_bad)
            with self.assertRaises(DeploymentConfigError, msg=f"base accepted HOST_URL={bad_host!r}"):
                resolve_configured_app_base(env_bad)

        # Verify /feed.xml fails closed (503) for injected/control/whitespace/non-RFC HOST_URL
        from fastapi import HTTPException
        with patch.dict(os.environ, {"STORAGE_DIR": str(self.root)}):
            from src import main as app_main

        class _StubRequest:
            base_url = "https://should-never-fallback.test/"

        for bad_feed_host in (
            "https://foo\nbar.test",
            "https://foo\rbar.test",
            "https://foo${BAR}.test",
            "https://foo bar.test",
            "https://foo_bar.test",
        ):
            with patch.dict(os.environ, {"HOST_URL": bad_feed_host, "TECHPULSE_PRIVATE_HTTP_OPT_IN": "0"}):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(app_main.podcast_rss(_StubRequest()))
                self.assertEqual(ctx.exception.status_code, 503)

        with patch.object(
            app_main.os,
            "environ",
            {"HOST_URL": "https://foo\x00bar.test", "TECHPULSE_PRIVATE_HTTP_OPT_IN": "0"},
        ):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(app_main.podcast_rss(_StubRequest()))
            self.assertEqual(ctx.exception.status_code, 503)

        # Public HTTP remains blocked even when private opt-in is set
        env_pub_http = self._install_b_env()
        env_pub_http["HOST_URL"] = "http://public.example.test"
        with self.assertRaises(DeploymentConfigError):
            validate_deployment_config(env_pub_http)

        # Bogus opt-in flag is rejected
        env_bad_opt_in = self._install_a_env()
        env_bad_opt_in["TECHPULSE_PRIVATE_HTTP_OPT_IN"] = "maybe"
        with self.assertRaises(DeploymentConfigError):
            validate_deployment_config(env_bad_opt_in)

        # Invalid TRUSTED_PROXIES rejected
        env_bad_proxy = self._install_a_env()
        env_bad_proxy["TRUSTED_PROXIES"] = "not-a-cidr"
        with self.assertRaises(DeploymentConfigError):
            validate_deployment_config(env_bad_proxy)

        # Invalid STORAGE_DIR and TECHPULSE_DATA_DIR rejected (including leading //)
        for bad_storage in (
            "relative/data",
            "//var/lib/data",
            "/app/../etc",
            "/",
            "   ",
            "/app/data\n",
            "/app/$HOME",
        ):
            with self.assertRaises(DeploymentConfigError, msg=f"accepted STORAGE_DIR={bad_storage!r}"):
                validate_storage_dir(bad_storage)
        with self.assertRaises(DeploymentConfigError):
            validate_storage_dir("/app/secret-overlap", environ={"API_SECRET_KEY": "/app/secret-overlap"})
        for bad_data_dir in ("bad;cmd", "../escape", "${INJECT}", "vol name", "/srv/../etc", "//srv/data"):
            with self.assertRaises(DeploymentConfigError, msg=f"accepted TECHPULSE_DATA_DIR={bad_data_dir!r}"):
                validate_data_dir(bad_data_dir)

        # Empty STORAGE_DIR falls back cleanly instead of resolving to relative CWD paths
        self.assertEqual(
            resolve_runtime_storage_dir({"STORAGE_DIR": ""}, default="/app/data"),
            "/app/data",
        )
        self.assertEqual(
            resolve_runtime_storage_dir({}, default="/app/data"),
            "/app/data",
        )
        for bad_runtime_storage in ("   ", "relative/path", "//leading-double"):
            with self.assertRaises(DeploymentConfigError):
                resolve_runtime_storage_dir({"STORAGE_DIR": bad_runtime_storage}, default="/app/data")

        # Verify importing src.main with STORAGE_DIR="" resolves to an absolute non-CWD path
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import os; from unittest.mock import patch; "
                    "p = patch('os.makedirs'); p.start(); "
                    "import src.main as m; "
                    "print(m.STORAGE_DIR); print(m.EPISODES_DIR)"
                ),
            ],
            cwd=str(self.root),
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONPATH": str(REPO_ROOT),
                "PYTHON_DOTENV_DISABLED": "1",
                "STORAGE_DIR": "",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        resolved_storage, resolved_episodes = probe.stdout.strip().splitlines()
        self.assertTrue(os.path.isabs(resolved_storage))
        self.assertEqual(resolved_storage, str((REPO_ROOT / "data").resolve()))
        self.assertEqual(resolved_episodes, str((REPO_ROOT / "data" / "episodes").resolve()))

        # Equal MFA and provider encryption keys (even across hex vs base64 encodings) blocked
        env_same_keys = self._install_a_env()
        env_same_keys["TECHPULSE_MFA_ENCRYPTION_KEY"] = _hex_key(0x55)
        env_same_keys["TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY"] = _b64_key(0x55)
        with self.assertRaises(DeploymentConfigError):
            validate_deployment_config(env_same_keys)

        # Malformed encryption key blocked
        env_bad_enc = self._install_a_env()
        env_bad_enc["TECHPULSE_MFA_ENCRYPTION_KEY"] = "too-short"
        with self.assertRaises(DeploymentConfigError):
            validate_deployment_config(env_bad_enc)

        # Reused API_SECRET_KEY and TECHPULSE_BOOTSTRAP_TOKEN blocked
        env_reused_secret = self._install_a_env()
        env_reused_secret["TECHPULSE_BOOTSTRAP_TOKEN"] = env_reused_secret["API_SECRET_KEY"]
        with self.assertRaises(DeploymentConfigError):
            validate_deployment_config(env_reused_secret)

        # Unhealthy / bad-JSON / non-200 / HTTPException healthcheck responses fail closed
        for bad_resp in (
            _FakeHTTPResponse(503, b'{"status":"healthy","service":"techpulse-os"}'),
            _FakeHTTPResponse(200, b"not-json"),
            _FakeHTTPResponse(200, b'{"status":"degraded","service":"techpulse-os"}'),
            _FakeHTTPResponse(200, b'{"status":"healthy","service":"other"}'),
        ):
            with self.assertRaises(DeploymentConfigError):
                run_loopback_healthcheck({}, opener=lambda req, timeout=0, r=bad_resp: r)

        for http_exc in (
            http.client.BadStatusLine("HTTP/1.1"),
            http.client.IncompleteRead(b"partial"),
        ):
            def _raise_http(req, timeout=0, exc=http_exc):
                raise exc
            with self.assertRaises(DeploymentConfigError):
                run_loopback_healthcheck({}, opener=_raise_http)

    def test_static_container_and_repository_hygiene(self):
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('CMD ["python", "-m", "src.settings", "healthcheck"]', dockerfile)
        self.assertIn('CMD ["python", "-m", "src.settings", "serve"]', dockerfile)
        self.assertNotIn("curl -f", dockerfile)
        for line in dockerfile.splitlines():
            if line.strip().startswith(("HEALTHCHECK", "CMD ")):
                self.assertNotIn("8000", line)

        compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('"${TECHPULSE_BIND_HOST:-127.0.0.1}:${PORT:-8000}:${TECHPULSE_LISTEN_PORT:-8000}"', compose)
        self.assertIn("cap_drop:\n      - ALL", compose)
        self.assertIn("no-new-privileges:true", compose)
        self.assertIn("mem_limit: 1g", compose)
        self.assertIn("cpus: 2.0", compose)
        self.assertIn("${TECHPULSE_DATA_DIR:-techpulse_data}:/app/data", compose)
        self.assertNotIn("http://localhost:8000", compose)
        self.assertIn("TECHPULSE_AUTH_SECURITY_ACCEPTED=${TECHPULSE_AUTH_SECURITY_ACCEPTED:-false}", compose)
        self.assertIn("TECHPULSE_LLM_KEYGATE_ENABLED=${TECHPULSE_LLM_KEYGATE_ENABLED:-0}", compose)
        for required_name in (
            "HOST_URL",
            "PORT",
            "TECHPULSE_LISTEN_PORT",
            "TRUSTED_PROXIES",
            "TECHPULSE_PRIVATE_HTTP_OPT_IN",
            "TECHPULSE_AUTH_SECURITY_ACCEPTED",
            "TECHPULSE_LLM_KEYGATE_ENABLED",
            "TECHPULSE_LLM_KEYGATE_GEMINI_URL",
            "TECHPULSE_LLM_KEYGATE_OPENROUTER_URL",
            "TECHPULSE_LLM_KEYGATE_CALLER_TOKEN_FILE",
            "STORAGE_DIR=/app/data",
            *COMPOSE_SECRET_ENV_NAMES,
        ):
            self.assertIn(required_name, compose)

        personal_pat = re.compile(
            r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"
            r"|192\.168\."
            r"|\b172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}\b"
            r"|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"
            r"|100\.x\.y\.z"
            r"|/(?:Users|home)/[A-Za-z0-9._-]+"
            r"|[A-Za-z0-9-]+\.(?:local|ts\.net|home\.arpa)\b"
        )
        scan_targets = [
            REPO_ROOT / ".env.example",
            REPO_ROOT / "Dockerfile",
            REPO_ROOT / "docker-compose.yml",
            REPO_ROOT / "DEPLOYMENT.md",
            REPO_ROOT / "README.md",
        ]
        binary_exts = {
            ".woff2", ".woff", ".ttf", ".otf",
            ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
            ".mp3", ".wav",
        }
        for folder in (REPO_ROOT / "src", REPO_ROOT / "static"):
            for path in sorted(folder.rglob("*")):
                if (
                    path.is_file()
                    and "__pycache__" not in path.parts
                    and path.suffix.lower() not in binary_exts
                ):
                    scan_targets.append(path)

        for target in scan_targets:
            text = target.read_text(encoding="utf-8")
            match = personal_pat.search(text)
            self.assertIsNone(match, f"Unexpected personal pattern {match.group(0) if match else ''} in {target}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
