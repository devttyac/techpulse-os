import asyncio
import json
import os
import shutil
import sys
import tempfile

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

# src.main creates storage directories at import time. Point it at a throwaway
# directory before import so the test never touches real episode data.
_TMP_STORAGE = tempfile.mkdtemp(prefix="techpulse-escaping-test-")
os.environ["STORAGE_DIR"] = _TMP_STORAGE
os.environ["HOST_URL"] = "https://feed.example.test"

import httpx  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from src import main as app_main  # noqa: E402
from src.main import _safe_url, podcast_rss  # noqa: E402

HOSTILE_TITLE = '" onmouseover="alert(1)'
HOSTILE_URL = "javascript:alert(1)"
HOSTILE_SUMMARY = (
    'Hostile summary words <script>alert(1)</script> '
    '<a href="x" onmouseover="alert(1)">link text</a>'
)


class _StubRequest:
    """Minimal stand-in for fastapi.Request; the retired route reads nothing."""
    base_url = "https://feed.example.test/"


def test_safe_url_rejects_javascript_scheme():
    assert _safe_url("javascript:alert(1)") == ""
    assert _safe_url("  JaVaScRiPt:alert(1)") == ""


def test_safe_url_rejects_data_uri():
    assert _safe_url("data:text/html,<script>alert(1)</script>") == ""


def test_safe_url_rejects_file_scheme():
    assert _safe_url("file:///etc/passwd") == ""


def test_safe_url_rejects_empty_none_and_non_string():
    for bad in ("", "   ", None, 0, 42, [], {}, b"https://example.com", object()):
        assert _safe_url(bad) == "", f"expected rejection of {bad!r}"


def test_safe_url_rejects_scheme_without_host():
    assert _safe_url("https://") == ""
    assert _safe_url("//example.com/x") == ""


def test_safe_url_passes_normal_https_url_unchanged():
    url = "https://example.com/a?b=c"
    assert _safe_url(url) == url
    assert _safe_url("http://example.com/path") == "http://example.com/path"


def _write_hostile_episode():
    for name in os.listdir(app_main.EPISODES_DIR):
        os.remove(os.path.join(app_main.EPISODES_DIR, name))
    episode = {
        "id": "ep-900",
        "episode_number": 900,
        "title": "Escaping Fixture",
        "date": "Jan 01, 2026",
        "summary": HOSTILE_SUMMARY,
        "duration": "05:20",
        "chapters": [
            {"time": "00:00", "seconds": 0, "title": HOSTILE_TITLE,
             "source_name": HOSTILE_TITLE, "source_url": HOSTILE_URL},
            {"time": "01:00", "seconds": 60, "title": "Benign chapter & friends",
             "source_name": "Example", "source_url": "https://example.com/a?b=c&d=e"},
        ],
    }
    with open(os.path.join(app_main.EPISODES_DIR, "ep-900.json"), "w") as fp:
        json.dump(episode, fp)


def test_retired_feed_never_renders_hostile_episode_content():
    _write_hostile_episode()
    try:
        asyncio.run(podcast_rss(_StubRequest()))
    except HTTPException as exc:
        assert exc.status_code == 410
        assert "Podcast RSS retired" in str(exc.detail)
        for leaked in ("onmouseover", "javascript:", "<script", "enclosure", "Escaping Fixture"):
            assert leaked not in str(exc.detail)
    else:
        raise AssertionError("retired /feed.xml returned content")


def test_feed_route_is_gone_and_not_the_spa_index():
    _write_hostile_episode()

    async def fetch():
        transport = httpx.ASGITransport(app=app_main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/feed.xml")

    response = asyncio.run(fetch())
    assert response.status_code == 410
    assert "<html" not in response.text.lower()
    assert "rss" not in response.headers.get("content-type", "").lower()
    assert "<enclosure" not in response.text and "<item>" not in response.text


def test_retired_summary_exports_never_emit_hostile_markdown():
    _write_hostile_episode()

    key = "escaping-suite-key"

    async def fetch():
        transport = httpx.ASGITransport(app=app_main.app)
        headers = {"X-API-Key": key}
        async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                     headers=headers) as client:
            return (await client.get("/api/export-markdown/ep-900"),
                    await client.post("/api/export-vault", json={"episode_id": "ep-900"}))

    from unittest.mock import patch
    with patch.dict(os.environ, {"API_SECRET_KEY": key}):
        responses = asyncio.run(fetch())
    for response in responses:
        assert response.status_code == 410
        assert "summary_export_retired" in response.text
        assert "Hostile summary" not in response.text and "onmouseover" not in response.text


def main():
    tests = [
        test_safe_url_rejects_javascript_scheme,
        test_safe_url_rejects_data_uri,
        test_safe_url_rejects_file_scheme,
        test_safe_url_rejects_empty_none_and_non_string,
        test_safe_url_rejects_scheme_without_host,
        test_safe_url_passes_normal_https_url_unchanged,
        test_retired_feed_never_renders_hostile_episode_content,
        test_feed_route_is_gone_and_not_the_spa_index,
        test_retired_summary_exports_never_emit_hostile_markdown,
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
                print(f"✗ {t.__name__} ERRORED: {e}")
    finally:
        shutil.rmtree(_TMP_STORAGE, ignore_errors=True)

    print("\n=======================================================")
    if failures:
        print(f"{failures} TEST(S) FAILED")
    else:
        print("ALL ESCAPING TESTS PASSED")
    print("=======================================================")

    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
