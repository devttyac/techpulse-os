"""Offline tests for homelab controlled fetch, admission gate, and curation wiring."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.acquisition.catalogue import EDITION_IDS
from src.acquisition.homelab_fetch import (
    HOMELAB_ACQUISITION_CLIENT,
    HOMELAB_ACQUISITION_MODE,
    HOMELAB_GENERAL_FETCH_ENV_VAR,
    MIN_HOMELAB_BODY_CHARS,
    balance_candidates_by_edition,
    extract_homelab_source_unit,
    fetch_homelab_public_html,
    is_homelab_general_fetch_enabled,
)
from src.acquisition.http import FetchFailure, FetchResult
from src.episode_projection import project_managed_episode
from src.evidence_contracts import (
    AcquisitionRecipe,
    BlockRelation,
    CompletionCheck,
    CompletionEvidence,
    DateEvidence,
    PublicationProvenance,
    SourceBlock,
    SourceLocator,
    SourceUnit,
    build_source_unit,
    validate_source_unit,
)
from src.evidence_store import EvidenceStore
from src.generation import runtime as gen_runtime
from src.generation.support_contracts import T57_CATEGORIES, CitationRef, ClaimUnit, T57Case
from src.generation.support_validator import evaluate_t57_cases
from src.operations import OperationEvent
from src.run_coordinator import capture_zone_rules, execute_coordinated_run, frozen_window
from src.settings import SettingsService
from src.state_store import StateStore


VALID_SETTINGS = {
    "max_episodes_retained": 14,
    "cron_schedule": "0 6 * * *",
    "timezone_id": "Asia/Singapore",
    "chat_provider": "gemini",
    "chat_model": "gemini-3.6-flash",
}

RICH_BODY_PARA_1 = (
    "Modern distributed storage engines rely on tiered compaction strategies to balance "
    "write amplification against read latency under sustained ingestion bursts. By separating "
    "incoming writes into immutable level-zero segments before merging them asynchronously, "
    "operators maintain predictable p99 latencies without stalling foreground client traffic."
)
RICH_BODY_PARA_2 = (
    "During production benchmarks across multi-node clusters, operators observed that tuning "
    "manifest checkpoint intervals reduced recovery replay time by forty percent after sudden "
    "node restarts. However, aggressive background compaction competes for NVMe bandwidth and "
    "CPU cache capacity, requiring careful rate limiting during peak query hours."
)
RICH_BODY_PARA_3 = (
    "Teams evaluating similar storage migrations should validate fsync behavior on target file "
    "systems, monitor disk queue saturation during bulk backfills, and retain clear rollback "
    "snapshots before enabling new compaction policies on latency-sensitive production tables."
)


def _rich_html(
    *,
    title: str = "Tiered Compaction In Production Storage Engines",
    published_meta: str | None = "2026-12-22T01:00:00Z",
    extra_para: str = "",
    site_name: str = "Engineering Notes",
) -> bytes:
    meta_date = (
        f'<meta property="article:published_time" content="{published_meta}">'
        if published_meta is not None
        else ""
    )
    extra = f"<p>{extra_para}</p>" if extra_para else ""
    return (
        f"<!doctype html><html><head><title>{title}</title>"
        f'<meta property="og:site_name" content="{site_name}">{meta_date}'
        f"</head><body><article><h1>{title}</h1>"
        f"<p>{RICH_BODY_PARA_1}</p><p>{RICH_BODY_PARA_2}</p>"
        f"<p>{RICH_BODY_PARA_3}</p>{extra}</article></body></html>"
    ).encode("utf-8")


class _FakeReader:
    def __init__(self, payload: bytes):
        self._buf = bytearray(payload)

    async def readuntil(self, separator: bytes = b"\r\n\r\n") -> bytes:
        idx = self._buf.find(separator)
        if idx < 0:
            raise asyncio.IncompleteReadError(bytes(self._buf), None)
        end = idx + len(separator)
        out = bytes(self._buf[:end])
        del self._buf[:end]
        return out

    async def readexactly(self, n: int) -> bytes:
        if len(self._buf) < n:
            partial = bytes(self._buf)
            self._buf.clear()
            raise asyncio.IncompleteReadError(partial, n)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    async def read(self, n: int = -1) -> bytes:
        if not self._buf:
            return b""
        if n < 0:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    async def readline(self) -> bytes:
        idx = self._buf.find(b"\n")
        if idx < 0:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        end = idx + 1
        out = bytes(self._buf[:end])
        del self._buf[:end]
        return out


class _FakeWriter:
    def __init__(self):
        self.written = bytearray()
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def _make_unit(
    article_id: str,
    title: str,
    body_text: str,
    *,
    published: str = "2026-12-22T01:00:00Z",
    url: str | None = None,
    mode: str = HOMELAB_ACQUISITION_MODE,
    client: str = HOMELAB_ACQUISITION_CLIENT,
    publisher: str = "Alder Labs",
    qual: str | None = None,
) -> tuple[SourceUnit, bytes]:
    raw_url = url or f"https://alder.example.com/{article_id}"
    raw_blocks = [
        ("h1", "heading", title, None),
        ("b1", "paragraph", body_text, None),
    ]
    if qual:
        raw_blocks.append(("q1", "qualification", qual, "b1"))
    raw = json.dumps({"article_id": article_id, "blocks": raw_blocks}).encode("utf-8")
    raw_sha = hashlib.sha256(raw).hexdigest()
    blocks = tuple(
        SourceBlock(
            bid,
            kind,
            text,
            SourceLocator("html", {"selector": f"#{bid}"}),
            relations=(BlockRelation("qualifies", target),) if target else (),
        )
        for bid, kind, text, target in raw_blocks
    )
    body_sha = hashlib.sha256("\n".join(b.text for b in blocks).encode("utf-8")).hexdigest()
    pub = DateEvidence("publisher_publication", "known", published, "meta:date", "instant", "Z", publisher, (), "")
    checks = tuple(
        CompletionCheck(cid, "passed", f"ref:{cid}:ok")
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    unit = build_source_unit(
        article_id=article_id,
        source_kind="publisher_article",
        unit_scope="single_html_article",
        publication=PublicationProvenance(publisher, raw_url, (pub,)),
        acquisition=AcquisitionRecipe(
            mode=mode,
            client=client,
            configuration_revision="homelab-general-v1",
            raw_representation_sha256=raw_sha,
            decoding="utf-8",
            safe_header_evidence="content-type=text/html",
            extraction_policy_revision="trafilatura-homelab-v1",
            members=(),
        ),
        completion=CompletionEvidence(
            decision_id=f"dec-{article_id}",
            profile_revision="homelab-general-v1",
            confirmed_complete=True,
            represented_body_sha256=body_sha,
            declared_scope="single_html_article",
            required_member_ids=(),
            observed_member_ids=(),
            checks=checks,
        ),
        blocks=blocks,
    )
    return unit, raw


def _cite_full(unit: SourceUnit, idx: int = 1) -> CitationRef:
    p = unit.passages[idx]
    return CitationRef(unit.article_id, unit.version_id, p.passage_id, 0, len(p.text), p.text)


def _build_fixture_t57(unit_a: SourceUnit, unit_b: SourceUnit):
    cite_a = _cite_full(unit_a, 1)
    cite_b = _cite_full(unit_b, 1)
    cases = []
    for cat in sorted(T57_CATEGORIES):
        cid = f"case-{cat}"
        if cat == "supported":
            c = ClaimUnit(cid, unit_b.passages[1].text, "fact", (cite_b,), (), unit_b.publication.publisher)
            cases.append(T57Case(cid, cat, True, "supported", (unit_b,), (c,), (unit_b.passages[1].text,)))
        elif cat == "unsupported":
            c = ClaimUnit(cid, "PineDB launches rockets to Mars daily", "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), ("PineDB launches rockets to Mars daily",)))
        elif cat == "wrongly_attributed":
            c = ClaimUnit(cid, unit_a.passages[1].text, "fact", (cite_a,), (), "Wrong Publisher")
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_a,), (c,), (unit_a.passages[1].text,)))
        elif cat == "qualification_losing":
            c = ClaimUnit(cid, unit_a.passages[1].text, "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), (unit_a.passages[1].text,)))
        elif cat == "conflicting":
            c = ClaimUnit(cid, "OakStore never batches writes into segments.", "fact", (cite_b,), (), unit_b.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_b,), (c,), ("OakStore never batches writes into segments.",)))
        elif cat == "irrelevant_citation":
            bad = CitationRef(unit_a.article_id, unit_a.version_id, "missing:passage", 0, 4, "none")
            c = ClaimUnit(cid, unit_a.passages[1].text, "fact", (bad,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "insufficient", (unit_a,), (c,), (unit_a.passages[1].text,)))
        elif cat == "unstated_assumption":
            c = ClaimUnit(cid, "PineDB achieves 99ms latency universally.", "fact", (cite_a,), (), unit_a.publication.publisher)
            cases.append(T57Case(cid, cat, False, "contradicted", (unit_a,), (c,), ("PineDB achieves 99ms latency universally.",)))
    return evaluate_t57_cases(
        "t57-homelab-fixture",
        tuple(cases),
        gen_runtime.default_generation_claim_verifier,
        is_human_frozen_gold=True,
    )


class HomelabGateAndBalancingTests(unittest.TestCase):
    def test_profiles_json_remains_empty(self):
        profiles_path = Path(__file__).resolve().parents[1] / "src" / "acquisition" / "profiles.json"
        data = json.loads(profiles_path.read_text(encoding="utf-8"))
        self.assertEqual(data, {"schema_version": 1, "profiles": []})

    def test_is_homelab_general_fetch_enabled_matrix(self):
        self.assertTrue(is_homelab_general_fetch_enabled({}))
        self.assertTrue(is_homelab_general_fetch_enabled({"TECHPULSE_DEPLOYMENT_PROFILE": "homelab"}))
        self.assertTrue(is_homelab_general_fetch_enabled({HOMELAB_GENERAL_FETCH_ENV_VAR: "true"}))
        self.assertTrue(is_homelab_general_fetch_enabled({HOMELAB_GENERAL_FETCH_ENV_VAR: "1"}))
        for off_val in ("0", "false", "FALSE", "no", "off", "maybe", "enabled"):
            with self.subTest(flag=off_val):
                self.assertFalse(is_homelab_general_fetch_enabled({HOMELAB_GENERAL_FETCH_ENV_VAR: off_val}))
        self.assertFalse(is_homelab_general_fetch_enabled({"TECHPULSE_DEPLOYMENT_PROFILE": "public"}))
        self.assertFalse(is_homelab_general_fetch_enabled({"TECHPULSE_DEPLOYMENT_PROFILE": "public", HOMELAB_GENERAL_FETCH_ENV_VAR: "1"}))
        self.assertFalse(is_homelab_general_fetch_enabled({"TECHPULSE_DEPLOYMENT_PROFILE": "staging"}))

    def test_balance_candidates_round_robin_dedup_cap_and_filter(self):
        candidates = []
        for ed in EDITION_IDS:
            for i in range(3):
                candidates.append({
                    "url": f"https://example.com/{ed}/{i}",
                    "title": f"{ed} item {i}",
                    "associations": [{"edition_id": ed, "issue_id": "2026-12-22"}],
                })
        # Duplicate URL and unsafe URLs must not survive
        candidates.append({
            "url": "https://example.com/ai/0",
            "title": "dup",
            "associations": [{"edition_id": "dev", "issue_id": "2026-12-22"}],
        })
        candidates.append({"url": "http://127.0.0.1/internal", "title": "bad", "associations": [{"edition_id": "ai"}]})
        candidates.append({"url": "https://user:pw@example.com/secret", "title": "bad", "associations": [{"edition_id": "ai"}]})
        candidates.append({"url": "https://example.com/unknown/0", "title": "unk", "associations": []})

        balanced = balance_candidates_by_edition(candidates, max_candidates=8)
        self.assertEqual(len(balanced), 8)
        self.assertEqual(
            [c["associations"][0]["edition_id"] for c in balanced[:6]],
            list(EDITION_IDS),
        )
        self.assertEqual(balanced[6]["url"], "https://example.com/ai/1")
        self.assertEqual(balanced[7]["url"], "https://example.com/infosec/1")
        self.assertEqual(len({c["url"] for c in balanced}), 8)

        all_valid = balance_candidates_by_edition(candidates, max_candidates=30)
        self.assertEqual(len(all_valid), 19)
        self.assertEqual(all_valid[-1]["url"], "https://example.com/unknown/0")


class HomelabHttpFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_ssrf_and_url_blocks(self):
        for url in (
            "http://127.0.0.1/secret",
            "http://10.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://localhost/secret",
            "https://example.com:8443/article",
            "https://user:pass@example.com/article",
        ):
            with self.subTest(url=url):
                res = await fetch_homelab_public_html(url)
                self.assertIn(res.reason, ("unsafe_url", "unsafe_address"))
                self.assertIsNone(res.raw_bytes)

    async def test_https_to_http_redirect_blocked(self):
        async def resolver(_host, _port):
            return ["93.184.216.34"]

        async def connector(_addr, _port, _host, _tls):
            resp = b"HTTP/1.1 302 Found\r\nLocation: http://example.com/insecure\r\nContent-Length: 0\r\n\r\n"
            return _FakeReader(resp), _FakeWriter()

        res = await fetch_homelab_public_html(
            "https://example.com/start",
            resolver=resolver,
            connector=connector,
        )
        self.assertEqual(res.reason, "unsafe_redirect")
        self.assertIsNone(res.raw_bytes)

    async def test_non_html_rejected(self):
        async def resolver(_host, _port):
            return ["93.184.216.34"]

        async def connector(_addr, _port, _host, _tls):
            body = b'{"ok":true}'
            resp = (
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
            ).encode("ascii") + body
            return _FakeReader(resp), _FakeWriter()

        res = await fetch_homelab_public_html("https://example.com/data", resolver=resolver, connector=connector)
        self.assertEqual(res.reason, "unsupported_content_type")
        self.assertIsNone(res.raw_bytes)

    async def test_gzip_deflate_and_close_delimited_responses(self):
        html = _rich_html()
        gz_body = gzip.compress(html)
        zl_body = zlib.compress(html)

        async def resolver(_host, _port):
            return ["93.184.216.34"]

        for label, encoding, wire, omit_length in (
            ("gzip", "gzip", gz_body, False),
            ("deflate", "deflate", zl_body, False),
            ("close_delimited", "identity", html, True),
        ):
            with self.subTest(mode=label):
                async def connector(_addr, _port, _host, _tls, _w=wire, _enc=encoding, _omit=omit_length):
                    cl = "" if _omit else f"Content-Length: {len(_w)}\r\n"
                    resp = (
                        f"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                        f"Content-Encoding: {_enc}\r\n{cl}\r\n"
                    ).encode("ascii") + _w
                    return _FakeReader(resp), _FakeWriter()

                res = await fetch_homelab_public_html("https://example.com/post", resolver=resolver, connector=connector)
                self.assertEqual(res.reason, "fetched")
                self.assertEqual(res.raw_bytes, html)
                self.assertEqual(res.raw_sha256, hashlib.sha256(html).hexdigest())
                self.assertEqual(res.client, HOMELAB_ACQUISITION_CLIENT)

    async def test_zip_bomb_rejected_as_oversize(self):
        bomb_plain = b"A" * 500_000
        bomb_gz = gzip.compress(bomb_plain)

        async def resolver(_host, _port):
            return ["93.184.216.34"]

        async def connector(_addr, _port, _host, _tls):
            resp = (
                f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                f"Content-Encoding: gzip\r\nContent-Length: {len(bomb_gz)}\r\n\r\n"
            ).encode("ascii") + bomb_gz
            return _FakeReader(resp), _FakeWriter()

        res = await fetch_homelab_public_html(
            "https://example.com/bomb",
            resolver=resolver,
            connector=connector,
            max_bytes=100_000,
            max_decompressed_bytes=100_000,
        )
        self.assertEqual(res.reason, "oversize")
        self.assertIsNone(res.raw_bytes)


class HomelabExtractionTests(unittest.TestCase):
    def test_valid_rich_article_extraction_and_validation(self):
        html = _rich_html(published_meta="2026-12-22T01:00:00Z")
        unit, status = extract_homelab_source_unit(
            html,
            "https://blog.example.com/compaction",
            tldr_title="Fallback Title",
            safe_headers={"content-type": "text/html; charset=utf-8"},
            now_utc=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(status, "admitted")
        self.assertIsNotNone(unit)
        validate_source_unit(unit)
        self.assertEqual(unit.acquisition.mode, HOMELAB_ACQUISITION_MODE)
        self.assertEqual(unit.acquisition.client, HOMELAB_ACQUISITION_CLIENT)
        self.assertEqual(unit.acquisition.raw_representation_sha256, hashlib.sha256(html).hexdigest())
        self.assertGreaterEqual(sum(len(b.text) for b in unit.blocks), MIN_HOMELAB_BODY_CHARS)
        self.assertGreaterEqual(len(unit.blocks), 2)

    def test_paywall_and_bot_challenge_rejected(self):
        bot_html = (
            b"<html><head><title>Just a moment...</title></head>"
            b"<body><p>Checking your browser before accessing example.com. Verify you are human.</p></body></html>"
        )
        unit, status = extract_homelab_source_unit(
            bot_html,
            "https://blog.example.com/bot",
            tldr_issue_date="2026-12-22",
            now_utc=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(unit)
        self.assertEqual(status, "bot_challenge_or_paywall")

        paywall_html = (
            b"<html><head><title>Market Report</title></head><body><article>"
            b"<h1>Market Report</h1>"
            b"<p>This article is for subscribers. Please subscribe to continue reading the full analysis.</p>"
            b"</article></body></html>"
        )
        unit2, status2 = extract_homelab_source_unit(
            paywall_html,
            "https://blog.example.com/paywall",
            tldr_issue_date="2026-12-22",
            now_utc=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(unit2)
        self.assertIn(status2, ("bot_challenge_or_paywall", "body_too_short"))

    def test_stub_short_body_rejected(self):
        stub = (
            b"<html><head><title>Short</title>"
            b'<meta property="article:published_time" content="2026-12-22"></head>'
            b"<body><article><h1>Short</h1><p>Too brief to admit.</p></article></body></html>"
        )
        unit, status = extract_homelab_source_unit(
            stub,
            "https://blog.example.com/stub",
            now_utc=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(unit)
        self.assertEqual(status, "body_too_short")

    def test_missing_date_rejected_and_tldr_fallback_used(self):
        html = _rich_html(published_meta=None)
        unit_no_date, status_no_date = extract_homelab_source_unit(
            html,
            "https://blog.example.com/nodate",
            now_utc=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
        )
        self.assertIsNone(unit_no_date)
        self.assertEqual(status_no_date, "missing_publication_date")

        unit_fb, status_fb = extract_homelab_source_unit(
            html,
            "https://blog.example.com/nodate",
            tldr_issue_date="2026-12-22",
            now_utc=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(status_fb, "admitted")
        self.assertIsNotNone(unit_fb)
        event = unit_fb.publication.events[0]
        self.assertEqual(event.event_type, "publisher_publication")
        self.assertEqual(event.status, "known")
        self.assertEqual(event.raw_value, "2026-12-22")
        self.assertEqual(event.source_location, "tldr_issue_index")

    def test_unsafe_unicode_stripped_from_extracted_blocks(self):
        dirty_extra = "Hidden\u202e\u200b control\x07 sequence in article\u2028paragraph."
        html = _rich_html(extra_para=dirty_extra)
        unit, status = extract_homelab_source_unit(
            html,
            "https://blog.example.com/unicode",
            now_utc=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(status, "admitted")
        self.assertIsNotNone(unit)
        joined = "\n".join(b.text for b in unit.blocks)
        for bad in ("\u202e", "\u200b", "\x07", "\u2028"):
            self.assertNotIn(bad, joined)


class EvidenceStoreHomelabTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tp-ev-hl-")
        self.root = Path(self.tmp.name)
        SettingsService(self.root).save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        self.state_root = self.root / "state"
        self.html = _rich_html()
        self.unit, _ = extract_homelab_source_unit(
            self.html,
            "https://blog.example.com/store-test",
            now_utc=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc),
        )
        assert self.unit is not None

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_homelab_unit_gates_and_idempotency(self):
        with StateStore.open(self.state_root) as store:
            ev = EvidenceStore(store)

            # Denied in public mode and kill-switch off
            with self.assertRaisesRegex(ValueError, "homelab_fetch_forbidden_in_public"):
                ev.save_homelab_unit(self.unit, self.html, environ={"TECHPULSE_DEPLOYMENT_PROFILE": "public"})
            with self.assertRaisesRegex(ValueError, "homelab_fetch_forbidden_in_public"):
                ev.save_homelab_unit(self.unit, self.html, environ={HOMELAB_GENERAL_FETCH_ENV_VAR: "0"})

            # Strict save() still denies unregistered hosts!
            with self.assertRaisesRegex(ValueError, "source admission denied"):
                ev.save(self.unit, self.html, ())

            # Digest mismatch rejected
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                ev.save_homelab_unit(self.unit, b"wrong bytes", environ={"TECHPULSE_DEPLOYMENT_PROFILE": "homelab"})

            # Short body rejected
            short_unit, short_raw = _make_unit("hl-short", "Short", "Too short body.")
            with self.assertRaisesRegex(ValueError, "body_too_short"):
                ev.save_homelab_unit(short_unit, short_raw, environ={"TECHPULSE_DEPLOYMENT_PROFILE": "homelab"})

            # Wrong mode rejected
            bad_mode_unit, bad_mode_raw = _make_unit(
                "hl-badmode",
                "Bad Mode",
                RICH_BODY_PARA_1 + " " + RICH_BODY_PARA_2,
                mode="controlled_http",
            )
            with self.assertRaisesRegex(ValueError, "invalid_homelab_recipe"):
                ev.save_homelab_unit(bad_mode_unit, bad_mode_raw, environ={"TECHPULSE_DEPLOYMENT_PROFILE": "homelab"})

            # Valid homelab save + idempotent repeat save
            vid1, created1 = ev.save_homelab_unit(self.unit, self.html, environ={"TECHPULSE_DEPLOYMENT_PROFILE": "homelab"})
            vid2, created2 = ev.save_homelab_unit(self.unit, self.html, environ={"TECHPULSE_DEPLOYMENT_PROFILE": "homelab"})
            self.assertEqual(vid1, self.unit.version_id)
            self.assertTrue(created1)
            self.assertEqual(vid2, self.unit.version_id)
            self.assertFalse(created2)
            self.assertEqual(ev.read(vid1), self.unit)


class CurationAndEndToEndTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tp-e2e-hl-")
        self.root = Path(self.tmp.name)
        (self.root / "episodes").mkdir()
        (self.root / "audio").mkdir()
        SettingsService(self.root).save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        self.state_root = self.root / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def _claim_run(self, run_id: str):
        with StateStore.open(self.state_root) as store:
            sched = store.schedule_revisions()[-1]
            rules = capture_zone_rules(sched["timezone_id"])
            window = frozen_window(datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc), rules)
            context = {
                "trigger": "manual",
                "settings_revision": 1,
                "settings": dict(VALID_SETTINGS),
                "schedule_revision": sched["revision"],
                "timezone_id": sched["timezone_id"],
                "rule_sha256": sched["rule_sha256"],
                "rule_provider": sched["rule_provider"],
                "local_date": window.local_date.isoformat(),
                "lower_date": window.lower_date.isoformat(),
                "lower_utc": window.lower_utc.isoformat(),
                "started_utc": window.upper_utc.isoformat(),
                "slot": None,
                "catch_up_slots": [],
            }
            intent = OperationEvent.build(
                "run", run_id, "intent", {"run_id": run_id, "trigger": "manual"}, component="scheduler"
            )
            self.assertTrue(
                store.claim_run(run_id, f"nonce-{run_id}", "boot-test", 1234, "start-test", context, intent_event=intent)
            )
            from src.publication_pipeline import RunContext
            return RunContext.from_claim(run_id, context)

    async def test_curation_enforces_domain_cap_event_dedup_and_window(self):
        # Three distinct security articles -> capped at 2
        s1, r1 = _make_unit("hl-sec-1", "Critical Kernel Vulnerability Hardening", "Security patch addresses vulnerability exploit hardening in kernel auth. " + RICH_BODY_PARA_1 + " " + RICH_BODY_PARA_2)
        s2, r2 = _make_unit("hl-sec-2", "Zero Trust Identity Threat Mitigation", "Security advisory details threat mitigation and cryptography hardening. " + RICH_BODY_PARA_2 + " " + RICH_BODY_PARA_3)
        s3, r3 = _make_unit("hl-sec-3", "Container Privacy CVE Remediation Guide", "Security remediation for CVE vulnerability and privacy threat controls. " + RICH_BODY_PARA_3 + " " + RICH_BODY_PARA_1)
        # Duplicate event of s1 with reordered heading tokens
        s_dup, r_dup = _make_unit("hl-sec-dup", "Hardening Kernel Critical Vulnerability", "Alternate report covering security patch vulnerability hardening in kernel. " + RICH_BODY_PARA_1 + " " + RICH_BODY_PARA_2)
        # Out-of-window article
        old, r_old = _make_unit("hl-old-1", "Ancient Database Migration Notes", "Database SQL warehouse pipeline compaction guide. " + RICH_BODY_PARA_1 + " " + RICH_BODY_PARA_2, published="2020-01-01T00:00:00Z")

        ctx = self._claim_run("run-curate-1")
        with StateStore.open(self.state_root) as store:
            ev = EvidenceStore(store)
            vids = []
            for u, r in ((s1, r1), (s2, r2), (s3, r3), (s_dup, r_dup), (old, r_old)):
                vid, _ = ev.save_homelab_unit(u, r, environ={"TECHPULSE_DEPLOYMENT_PROFILE": "homelab"})
                vids.append(vid)
            result = await gen_runtime.curate_admitted_sources(ctx, store, tuple(vids))
            self.assertEqual(result.status, "selected")
            self.assertEqual(len(result.selected_version_ids), 2)
            self.assertNotIn(old.version_id, result.selected_version_ids)
            self.assertNotIn(s_dup.version_id, result.selected_version_ids)

    async def test_end_to_end_run_publication_from_discovery_candidates(self):
        html_a = _rich_html(
            title="PineDB Tiered Compaction",
            published_meta="2026-12-22T01:00:00Z",
            site_name="Alder Labs",
        )
        html_b = _rich_html(
            title="OakStore Segment Batching Security Controls",
            published_meta="2026-12-22T02:00:00Z",
            extra_para="Security vulnerability hardening and threat mitigation preserve audit integrity.",
            site_name="Birch Press",
        )
        url_a = "https://alder.example.com/pinedb"
        url_b = "https://birch.example.com/oakstore"

        unit_a_ref, _ = _make_unit(
            "art-pinedb",
            "PineDB",
            "PineDB uses tiered compaction for fast writes.",
            publisher="Alder Labs",
            qual="Benchmark excluded multi-region writes.",
        )
        unit_b_ref, _ = _make_unit(
            "art-oakstore",
            "OakStore",
            "OakStore batches writes into segments.",
            publisher="Birch Press",
        )
        t57 = _build_fixture_t57(unit_a_ref, unit_b_ref)

        async def fake_fetcher(url: str) -> FetchResult:
            if url == url_a:
                return FetchResult(
                    reason="fetched",
                    raw_bytes=html_a,
                    raw_sha256=hashlib.sha256(html_a).hexdigest(),
                    final_url=url_a,
                    status=200,
                    safe_headers={"content-type": "text/html; charset=utf-8"},
                    client=HOMELAB_ACQUISITION_CLIENT,
                    client_revision="homelab-general-v1",
                    profile_revision="homelab-general-v1",
                    decoding="utf-8",
                    connected_address="93.184.216.34",
                )
            if url == url_b:
                return FetchResult(
                    reason="fetched",
                    raw_bytes=html_b,
                    raw_sha256=hashlib.sha256(html_b).hexdigest(),
                    final_url=url_b,
                    status=200,
                    safe_headers={"content-type": "text/html; charset=utf-8"},
                    client=HOMELAB_ACQUISITION_CLIENT,
                    client_revision="homelab-general-v1",
                    profile_revision="homelab-general-v1",
                    decoding="utf-8",
                    connected_address="93.184.216.35",
                )
            return FetchResult("http_status")

        diagnostics = {
            "discovery": {
                "candidates": [
                    {"url": url_a, "title": "PineDB Tiered Compaction", "associations": [{"edition_id": "data", "issue_id": "2026-12-22"}]},
                    {"url": url_b, "title": "OakStore Security", "associations": [{"edition_id": "infosec", "issue_id": "2026-12-22"}]},
                ]
            }
        }
        self._claim_run("run-e2e-hl-1")
        stages = gen_runtime.build_runtime_publication_stages(
            environ={"TECHPULSE_DEPLOYMENT_PROFILE": "homelab"},
            t57_receipt_override=t57,
            homelab_fetcher=fake_fetcher,
        )
        outcome = await execute_coordinated_run(self.root, "run-e2e-hl-1", stages=stages, diagnostics=diagnostics)
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(outcome.episode_id, "ep-143")
        self.assertEqual(diagnostics["homelab_acquisition"]["attempted"], 2)
        self.assertEqual(diagnostics["homelab_acquisition"]["fetched"], 2)
        self.assertEqual(diagnostics["homelab_acquisition"]["admitted"], 2)
        self.assertEqual(diagnostics["homelab_acquisition"]["saved"], 2)
        self.assertEqual(diagnostics["homelab_acquisition"]["save_failed"], 0)

        projected = project_managed_episode(self.state_root, "ep-143")
        self.assertIsNotNone(projected)
        self.assertEqual(len(projected["briefing_jobs"]), 2)


if __name__ == "__main__":
    unittest.main()
