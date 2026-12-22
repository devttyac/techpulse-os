#!/usr/bin/env python3
"""Stdlib-only live Docker container E2E smoke test for TechPulse OS.

Builds the image from the repository root, launches a fresh isolated container
on Colima/Docker (127.0.0.1:18089:8000 with an empty /app/data volume), checks
all live Phase B boot/audio/feed/proxy invariants, confirms zero
SettingsIntegrityError spam after 5 seconds, and removes the temporary container.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request


REPO_ROOT = Path(__file__).resolve().parent.parent


def _run(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=check, text=True, capture_output=True)


def _http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method="GET", headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def _wait_for_healthz(base_url: str, timeout_seconds: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout_seconds
    last_error = "not started"
    while time.monotonic() < deadline:
        try:
            status, _headers, body = _http_get(f"{base_url}/healthz", timeout=3.0)
            if status == 200:
                return json.loads(body.decode("utf-8"))
            last_error = f"HTTP {status}"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for {base_url}/healthz ({last_error})")


def _assert(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(message)


def run_smoke(
    *,
    image_tag: str,
    container_name: str,
    port: int,
    trusted_proxies: str,
    skip_build: bool,
) -> None:
    base_url = f"http://127.0.0.1:{port}"
    if not skip_build:
        print(f"[build] docker build -t {image_tag} {REPO_ROOT}")
        build = _run(["docker", "build", "-t", image_tag, str(REPO_ROOT)], check=False)
        if build.returncode != 0:
            raise RuntimeError(f"docker build failed:\n{build.stdout}\n{build.stderr}")

    _run(["docker", "rm", "-f", container_name], check=False)
    try:
        print(f"[start] {container_name} on {base_url} (TRUSTED_PROXIES={trusted_proxies})")
        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container_name,
                "-p",
                f"127.0.0.1:{port}:8000",
                "-e",
                "TZ=Asia/Singapore",
                "-e",
                f"HOST_URL={base_url}",
                "-e",
                "STORAGE_DIR=/app/data",
                "-e",
                f"TRUSTED_PROXIES={trusted_proxies}",
                "-e",
                "TECHPULSE_PRIVATE_HTTP_OPT_IN=1",
                "-e",
                "TECHPULSE_AUTH_SECURITY_ACCEPTED=true",
                image_tag,
            ]
        )

        # 1. GET /healthz == 200
        health = _wait_for_healthz(base_url, timeout_seconds=30.0)
        _assert(health.get("status") == "healthy", f"unexpected health status: {health}")
        _assert(health.get("episodes_count") == 4, f"expected 4 episodes, got {health.get('episodes_count')}")
        _assert(
            health.get("scheduler_status", {}).get("status") == "ready",
            f"expected scheduler ready, got {health.get('scheduler_status')}",
        )
        print(
            f"[pass] GET /healthz -> 200 "
            f"(episodes={health['episodes_count']}, scheduler={health['scheduler_status']})"
        )

        # 2. GET /api/settings == 200 (not 409)
        status, _hdrs, body = _http_get(f"{base_url}/api/settings")
        _assert(status == 200, f"GET /api/settings expected 200, got {status}: {body!r}")
        settings_data = json.loads(body.decode("utf-8"))
        _assert(settings_data.get("revision") == 1, f"expected revision 1, got {settings_data.get('revision')}")
        _assert(settings_data.get("selected_model_status") == "disabled", "chat model must stay disabled")
        _assert(settings_data.get("approved_chat_available") is False, "approved_chat_available must stay False")
        print(
            f"[pass] GET /api/settings -> 200 "
            f"(revision={settings_data['revision']}, schedule={settings_data['application_status']['schedule']})"
        )

        # 3. GET /api/episodes returns 4 episodes with non-empty audio_url
        status, _hdrs, body = _http_get(f"{base_url}/api/episodes")
        _assert(status == 200, f"GET /api/episodes expected 200, got {status}")
        episodes = json.loads(body.decode("utf-8")).get("episodes", [])
        _assert(len(episodes) == 4, f"expected 4 episodes, got {len(episodes)}")
        for ep in episodes:
            _assert(bool(ep.get("audio_url")), f"empty audio_url for {ep.get('id')}")
            _assert(
                ep.get("audio_availability", {}).get("podcast", {}).get("status") == "available",
                f"podcast audio unavailable for {ep.get('id')}",
            )
        print(f"[pass] GET /api/episodes -> 200 (4 episodes, all playable: {[e['id'] for e in episodes]})")

        # 4. GET /audio/ep-142.mp3 == 200 (audio/mpeg) and Range: bytes=0-1023 == 206
        status, hdrs, full_audio = _http_get(f"{base_url}/audio/ep-142.mp3")
        _assert(status == 200, f"GET /audio/ep-142.mp3 expected 200, got {status}")
        _assert(hdrs.get("content-type", "").startswith("audio/mpeg"), f"unexpected content-type: {hdrs}")
        _assert(hdrs.get("accept-ranges") == "bytes", f"missing Accept-Ranges: bytes ({hdrs})")
        _assert(len(full_audio) > 1024, f"audio body too small: {len(full_audio)}")

        status_r, hdrs_r, part_audio = _http_get(
            f"{base_url}/audio/ep-142.mp3",
            headers={"Range": "bytes=0-1023"},
        )
        _assert(status_r == 206, f"Range GET /audio/ep-142.mp3 expected 206, got {status_r}")
        _assert(len(part_audio) == 1024, f"expected 1024 range bytes, got {len(part_audio)}")
        _assert(part_audio == full_audio[:1024], "range bytes mismatch full body prefix")
        _assert(
            hdrs_r.get("content-range") == f"bytes 0-1023/{len(full_audio)}",
            f"unexpected Content-Range: {hdrs_r.get('content-range')}",
        )
        print(
            f"[pass] GET /audio/ep-142.mp3 -> 200 ({len(full_audio)} bytes, audio/mpeg) "
            f"& Range: bytes=0-1023 -> 206 ({hdrs_r['content-range']})"
        )

        # 5. GET /feed.xml == 410
        status, _hdrs, body = _http_get(f"{base_url}/feed.xml")
        _assert(status == 410, f"GET /feed.xml expected 410, got {status}: {body!r}")
        detail = json.loads(body.decode("utf-8")).get("detail", "")
        _assert(detail == "Podcast RSS retired; use in-app playback", f"unexpected detail: {detail!r}")
        print(f"[pass] GET /feed.xml -> 410 ({detail})")

        # 6. GET /auth/status: direct plain == 200; spoofed X-Forwarded-For from untrusted Docker bridge peer == 403;
        # trusted proxy peer IP check verified via validate_proxy_and_client_ip inside the running container.
        status, _hdrs, body = _http_get(f"{base_url}/auth/status")
        _assert(status == 200, f"GET /auth/status plain expected 200, got {status}: {body!r}")
        auth_plain = json.loads(body.decode("utf-8"))
        _assert(auth_plain.get("security_acceptance_active") is True, "security_acceptance_active should be True")
        _assert(auth_plain.get("transport", {}).get("allowed") is True, f"transport blocked: {auth_plain.get('transport')}")
        print("[pass] GET /auth/status (direct peer) -> 200 (security_acceptance_active=True, transport.allowed=True)")

        status_untrusted, _hdrs_u, body_u = _http_get(
            f"{base_url}/auth/status",
            headers={"X-Forwarded-For": trusted_proxies},
        )
        _assert(
            status_untrusted == 403,
            f"expected 403 untrusted_proxy_headers from Docker bridge peer, got {status_untrusted}: {body_u!r}",
        )
        detail_u = json.loads(body_u.decode("utf-8")).get("detail", "")
        _assert(detail_u == "untrusted_proxy_headers", f"unexpected untrusted proxy detail: {detail_u!r}")
        print(
            "[pass] GET /auth/status (X-Forwarded-For from untrusted Docker bridge peer) -> 403 untrusted_proxy_headers "
            "(validate_proxy_and_client_ip checks TCP peer IP, not X-Forwarded-For)"
        )

        # Verify trusted TCP peer IP handling inside the running container against its live env.
        trusted_check = _run(
            [
                "docker",
                "exec",
                container_name,
                "python",
                "-c",
                (
                    "import sys; "
                    "from src.auth.service import resolve_transport_policy, validate_proxy_and_client_ip; "
                    "p = resolve_transport_policy(); "
                    "ip = validate_proxy_and_client_ip(p, peer_ip=sys.argv[1], "
                    "headers={'x-forwarded-for': '203.0.113.9'}); "
                    "assert ip == '203.0.113.9', ip; "
                    "print('trusted_peer_ip=' + ip)"
                ),
                trusted_proxies,
            ]
        )
        print(f"[pass] live container trusted-proxy policy check -> {trusted_check.stdout.strip()}")

        # 7. Wait 5s and confirm zero SettingsIntegrityError lines in docker logs.
        time.sleep(5.0)
        logs_res = _run(["docker", "logs", container_name])
        combined_logs = logs_res.stdout + "\n" + logs_res.stderr
        bad_lines = [line for line in combined_logs.splitlines() if "SettingsIntegrityError" in line]
        _assert(not bad_lines, f"Found SettingsIntegrityError in logs:\n" + "\n".join(bad_lines))
        print("[pass] docker logs after 5s -> 0 SettingsIntegrityError lines")
        print("\nSMOKE PASS")
    finally:
        print(f"[cleanup] docker rm -f {container_name}")
        _run(["docker", "rm", "-f", container_name], check=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Docker container smoke test for TechPulse OS")
    parser.add_argument("--image", default="techpulse-os:smoke-local")
    parser.add_argument("--name", default="techpulse-smoke-18089")
    parser.add_argument("--port", type=int, default=18089)
    parser.add_argument("--trusted-proxies", default="10.10.7.1")
    parser.add_argument("--skip-build", action="store_true")
    args = parser.parse_args()
    run_smoke(
        image_tag=args.image,
        container_name=args.name,
        port=args.port,
        trusted_proxies=args.trusted_proxies,
        skip_build=args.skip_build,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
