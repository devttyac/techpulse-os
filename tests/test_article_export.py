"""TP27 saved full-article Markdown ZIP export; fixtures contain invented text only."""

import asyncio
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from starlette.requests import ClientDisconnect
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.article_export import ArticleExportError, prepare_episode_export
from src.evidence_contracts import (
    AcquisitionRecipe, BlockRelation, CompletionCheck, CompletionEvidence, DateEvidence,
    ListPosition, PublicationProvenance, SourceBlock, SourceLocator, TableCell, TableGrid,
    build_source_unit,
)
from src.evidence_store import EvidenceStore
from src.state_store import StateStore


CHECKS = ("identity", "body_boundary", "continuation", "structure")
SUMMARY = "EPISODE-SUMMARY-MARKER should never be exported"


def html_block(block_id, kind, text, structure=None, relations=()):
    return SourceBlock(block_id, kind, text,
                       SourceLocator("html", {"selector": f"article > #{block_id}"}),
                       structure, relations)


def make_unit(article_id="article-1", blocks=None, events=None, publisher="Alder Labs",
              url="https://alder.example/news/pinedb", raw=b"publisher response one"):
    blocks = blocks or (html_block("h1", "heading", "Alder releases PineDB"),
                        html_block("p1", "paragraph", "Alder released PineDB. Migration is beta."))
    events = events or (DateEvidence("publisher_publication", "known", "2026-10-14",
                                     "schema.datePublished", "day", "", publisher, (), ""),)
    body = "\n".join(block.text for block in blocks)
    recipe = AcquisitionRecipe("controlled_http", "httpx/1", "fetch-v1",
                               hashlib.sha256(raw).hexdigest(), "utf-8", "headers-v1",
                               "extract-v1", ())
    completion = CompletionEvidence(
        "admission-1", "html-v1", True, hashlib.sha256(body.encode()).hexdigest(),
        "whole_article", (), (),
        tuple(CompletionCheck(name, "passed", "fixture-" + name) for name in CHECKS))
    unit = build_source_unit(article_id, "publisher_article", "whole_article",
                             PublicationProvenance(publisher, url, events), recipe,
                             completion, tuple(blocks))
    return unit, raw


def table_block(block_id="t1"):
    cells = (TableCell(0, 0, 1, 1, "Name", "header"), TableCell(0, 1, 1, 2, "Score | raw", "header"),
             TableCell(1, 0, 1, 1, "PineDB", "data"), TableCell(1, 1, 1, 1, "9", "data"),
             TableCell(1, 2, 1, 1, "line\nbreak", "data"))
    text = "Name | Score | raw\nPineDB | 9 | line\nbreak"
    return html_block(block_id, "table", text, TableGrid(2, 3, cells))


class ExportBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="techpulse-export-")
        self.root = Path(self.temp.name) / "state"
        self.staging = self.root / "staging"
        with StateStore.create(self.root):
            pass

    def tearDown(self):
        self.temp.cleanup()

    def save(self, state, unit, raw):
        verdict = SimpleNamespace(admitted=True, version_id=unit.version_id, reason="")
        with patch("src.evidence_store.admit_source_unit", return_value=verdict):
            EvidenceStore(state).save(unit, raw)
        return "source-unit:" + unit.version_id

    def publish(self, episode_id, pairs, extra=()):
        with StateStore.open(self.root) as state:
            ids = [self.save(state, unit, raw) for unit, raw in pairs]
            for name in extra:
                state.put_artifact(name, "episode-summary-v1", SUMMARY.encode(), {"kind": "summary"})
            state.publish_episode(episode_id, ids + list(extra), [f"cov-{episode_id}"],
                                  {"summary": SUMMARY})
        return ids

    def two_articles(self):
        first = make_unit("article-1")
        second = make_unit("article-2", (html_block("h1", "heading", "Birch ships RiverQL"),
                                         html_block("p1", "paragraph", "Birch shipped RiverQL.")),
                           publisher="Birch Co", url="https://birch.example/riverql",
                           events=(DateEvidence("publisher_publication", "known", "2026-11-02",
                                                "meta", "day", "", "Birch Co", (), ""),),
                           raw=b"publisher response two")
        self.publish("ep-1", [first, second])
        return first[0], second[0]

    def prepare(self, episode_id="ep-1", **kwargs):
        return prepare_episode_export(self.root, episode_id, self.staging, **kwargs)

    def read_members(self, prepared):
        with zipfile.ZipFile(prepared.path) as archive:
            return {name: archive.read(name).decode("utf-8") for name in archive.namelist()}

    def lease_count(self):
        with StateStore.open(self.root) as state:
            return state._db.execute("SELECT COUNT(*) FROM lifecycle_leases").fetchone()[0]

    def export_dirs(self):
        return [p.name for p in self.staging.iterdir() if p.name.startswith("export-")]

    def assert_clean(self):
        self.assertEqual(self.lease_count(), 0)
        self.assertEqual(self.export_dirs(), [])

    @staticmethod
    def front(text):
        head = text.split("\n---\n", 1)[0]
        assert head.startswith("---\n")
        return head

    @staticmethod
    def scalar(text, key):
        match = re.search(rf"(?m)^\s*(?:- )?{key}: (.*)$", text)
        return json.loads(match.group(1))


class ExportTests(ExportBase):
    def test_happy_path_two_articles(self):
        first, second = self.two_articles()
        prepared = self.prepare()
        try:
            self.assertEqual(prepared.filename, "techpulse-ep-1-articles.zip")
            self.assertEqual(len(prepared.members), 2)
            self.assertEqual(prepared.size, prepared.path.stat().st_size)
            self.assertEqual(oct(prepared.path.stat().st_mode & 0o777), "0o600")
            self.assertEqual(self.lease_count(), 2)
            members = self.read_members(prepared)
            self.assertEqual(tuple(members), prepared.members)
            self.assertEqual(prepared.members[0],
                             f"01-alder-releases-pinedb-{first.version_id[:12]}.md")
            self.assertEqual(prepared.members[1],
                             f"02-birch-ships-riverql-{second.version_id[:12]}.md")
            one = members[prepared.members[0]]
            self.assertEqual(self.scalar(one, "title"), "Alder releases PineDB")
            self.assertEqual(self.scalar(one, "publisher"), "Alder Labs")
            self.assertEqual(self.scalar(one, "source_url"), "https://alder.example/news/pinedb")
            self.assertEqual(self.scalar(one, "article_id"), "article-1")
            self.assertEqual(self.scalar(one, "version_id"), first.version_id)
            self.assertEqual(self.scalar(one, "source_kind"), "publisher_article")
            self.assertIn("# Alder releases PineDB", one)
            self.assertIn("Alder released PineDB. Migration is beta.", one)
            self.assertIn("Birch shipped RiverQL.", members[prepared.members[1]])
            for text in members.values():
                self.assertNotIn("EPISODE-SUMMARY", text)
            streamed = b"".join(prepared.iter_chunks(chunk_size=64))
            self.assertEqual(zipfile.ZipFile(io.BytesIO(streamed)).namelist(), list(prepared.members))
        finally:
            prepared.close()
        self.assert_clean()

    def test_summary_artifacts_are_never_substituted_or_included(self):
        self.publish("ep-1", [make_unit()], extra=("summary-1",))
        prepared = self.prepare()
        try:
            self.assertEqual(len(prepared.members), 1)
            self.assertNotIn(SUMMARY, "".join(self.read_members(prepared).values()))
        finally:
            prepared.close()

    def test_all_block_kinds_render_structurally(self):
        blocks = (
            html_block("h1", "heading", "Title"),
            html_block("h2", "heading", "Second heading"),
            html_block("p1", "paragraph", "Plain paragraph."),
            html_block("l1", "list", "First", ListPosition(0, 1, None)),
            html_block("l2", "list", "Nested", ListPosition(1, 1, "l1")),
            html_block("l3", "list", "Second", ListPosition(0, 2, None)),
            html_block("c1", "code", "x = '```'\nprint('<b>')"),
            table_block(),
            html_block("f1", "formula", "E = mc^2"),
            html_block("cap1", "caption", "Figure one", relations=(BlockRelation("caption_of", "t1"),)),
            html_block("q1", "qualification", "Beta only.\nNot GA.",
                       relations=(BlockRelation("qualifies", "p1"),)),
        )
        self.publish("ep-1", [make_unit(blocks=blocks)])
        prepared = self.prepare()
        try:
            text = next(iter(self.read_members(prepared).values()))
        finally:
            prepared.close()
        body = text.split("\n---\n", 1)[1]
        self.assertIn("\n# Title\n", body)
        self.assertIn("\n## Second heading\n", body)
        self.assertIn("\n1. First\n    1. Nested\n2. Second\n", body)
        self.assertIn("````\nx = '```'\nprint('<b>')\n````", body)
        self.assertIn("| Name | Score \\| raw (rowspan 1, colspan 2) |  |", body)
        self.assertIn("| --- | --- | --- |", body)
        self.assertIn("| PineDB | 9 | line break |", body)
        self.assertIn("```math\nE = mc^2\n```", body)
        self.assertIn("_Caption:_ Figure one", body)
        self.assertIn("> **Qualification:**\n>\n> Beta only.\n> Not GA.", body)

    def test_markup_is_neutralized(self):
        hostile = ("<script>alert(1)</script> & ![[secret]] and [[note]] [a](javascript:alert(1)) "
                   "![img](http://evil.example/x.png)\n---\n# fake heading\n- not a list\n"
                   "1. not ordered\n%%hidden%% #tag\x07\u202e end")
        blocks = (html_block("h1", "heading", "Heading [[wiki]] <b>bold</b>"),
                  html_block("p1", "paragraph", hostile),
                  html_block("c1", "code", "```\n---\n<b>literal</b>\n````"),
                  html_block("q1", "qualification", "![[embed]] <i>x</i>",
                             relations=(BlockRelation("qualifies", "p1"),)))
        self.publish("ep-1", [make_unit(blocks=blocks, publisher="Alder <Labs> [[x]]")])
        prepared = self.prepare()
        try:
            text = next(iter(self.read_members(prepared).values()))
        finally:
            prepared.close()
        frontmatter, body = text.split("\n---\n", 1)
        self.assertEqual(text.splitlines().count("---"), 2 + 1)  # 2 frontmatter + 1 inside code
        self.assertNotIn("[[", text)
        self.assertNotIn("![[", text)
        self.assertNotIn("<script", text)
        self.assertNotIn("<b>bold", text)
        self.assertNotIn("<i>", text)
        self.assertIsNone(re.search(r"(?<!\\)\]\(", text))
        self.assertNotIn("%%", text)
        for char in "\x07\u202e":
            self.assertNotIn(char, text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp;", body)
        self.assertIn("\\---", body)
        self.assertIn("\\# fake heading", body)
        self.assertIn("\\- not a list", body)
        self.assertIn("1\\. not ordered", body)
        # code is literal and cannot be closed early by the content's fences
        self.assertIn("`````\n```\n---\n<b>literal</b>\n````\n`````", body)
        self.assertEqual(self.scalar(frontmatter, "title"), "Heading [ [wiki] ] <b>bold</b>")
        self.assertEqual(self.scalar(frontmatter, "publisher"), "Alder <Labs> [ [x] ]")
        # frontmatter is closed by exactly one terminator before the body
        self.assertTrue(frontmatter.startswith("---\ntitle: "))

    def test_unsafe_source_url_is_blanked(self):
        from src.article_export import _safe_url
        for value in ("javascript:alert(1)", "file:///etc/passwd", "ftp://x.example/a",
                      "https://user:pw@x.example/", "https://x.example/a b", "https://x.example\\a", ""):
            self.assertEqual(_safe_url(value), "")
        self.assertEqual(_safe_url("https://x.example/a?b=1"), "https://x.example/a?b=1")

    def test_publication_events_preserved_verbatim(self):
        events = (
            DateEvidence("publisher_publication", "known", "2026-10-14T09:30:00+08:00",
                         "schema.datePublished", "instant", "+08:00", "Alder Labs", (), ""),
            DateEvidence("revision", "unknown", "", "", "unknown", "", "", (), "no revision shown"),
            DateEvidence("modification", "conflict", "", "meta", "unknown", "", "Alder Labs",
                         ("2026-10-15", "2026-10-16T01:00Z"), "page and feed disagree"),
            DateEvidence("retrieval", "known", "2026-12-01", "fetch-log", "day", "", "Alder Labs", (), ""),
        )
        self.publish("ep-1", [make_unit(events=events)])
        prepared = self.prepare()
        try:
            text = next(iter(self.read_members(prepared).values()))
        finally:
            prepared.close()
        self.assertIn('  - event_type: "publisher_publication"\n    status: "known"\n'
                      '    raw_value: "2026-10-14T09:30:00+08:00"\n    precision: "instant"\n'
                      '    offset: "+08:00"\n    owner: "Alder Labs"\n'
                      '    source_location: "schema.datePublished"\n'
                      '    conflicting_values: []\n    explanation: ""\n', text)
        self.assertIn('  - event_type: "revision"\n    status: "unknown"\n    raw_value: ""\n'
                      '    precision: "unknown"', text)
        self.assertIn('    conflicting_values: ["2026-10-15", "2026-10-16T01:00Z"]\n'
                      '    explanation: "page and feed disagree"', text)
        self.assertIn('    raw_value: "2026-12-01"\n    precision: "day"', text)
        self.assertNotIn("T00:00:00", text)

    def test_odd_titles_produce_safe_unique_member_names(self):
        titles = ("../../etc/passwd ../ /abs", "日本語のタイトル", "   ...   ", "A" * 400,
                  "CON: aux/..\\windows")
        pairs = []
        for index, title in enumerate(titles):
            blocks = (html_block("h1", "heading", title), html_block("p1", "paragraph", "Body."))
            pairs.append(make_unit(f"article-{index}", blocks, raw=f"raw-{index}".encode()))
        self.publish("ep-1", pairs)
        prepared = self.prepare()
        try:
            self.assertEqual(len(set(prepared.members)), len(titles))
            for name in prepared.members:
                self.assertRegex(name, r"^[0-9]{2}-[a-z0-9-]{1,48}-[0-9a-f]{12}\.md$")
                self.assertNotIn("..", name)
                self.assertNotIn("/", name)
                self.assertFalse(name.startswith("."))
            self.assertIn("-article-1-", prepared.members[1])  # non-ASCII title -> article id
            self.assertEqual(sorted(zipfile.ZipFile(prepared.path).namelist()),
                             sorted(prepared.members))
        finally:
            prepared.close()

    def test_unknown_or_invalid_episode_is_404_and_never_falls_back(self):
        self.two_articles()
        for episode_id in ("ep-142", "ep-2", "../ep-1", "ep-1/../x", "EP-1", "ep-", "", "ep-1\n"):
            with self.assertRaises(ArticleExportError) as raised:
                self.prepare(episode_id)
            self.assertEqual(raised.exception.status_code, 404, episode_id)
        self.assert_clean()
        source = (Path(__file__).resolve().parents[1] / "src" / "article_export.py").read_text()
        self.assertNotIn("seed_data", source)
        self.assertNotIn("import main", source)
        self.assertNotIn("from src.main", source)

    def test_episode_without_saved_articles_is_409(self):
        with StateStore.open(self.root) as state:
            state.put_artifact("summary-1", "episode-summary-v1", b"s", {"kind": "summary"})
            state.publish_episode("ep-7", ["summary-1"], ["cov-7"], {"summary": SUMMARY})
        with self.assertRaises(ArticleExportError) as raised:
            self.prepare("ep-7")
        self.assertEqual((raised.exception.status_code, raised.exception.code),
                         (409, "no_saved_articles"))
        self.assert_clean()

    def test_missing_article_state_root_is_409(self):
        with self.assertRaises(ArticleExportError) as raised:
            prepare_episode_export(Path(self.temp.name) / "absent", "ep-1", self.staging)
        self.assertEqual(raised.exception.status_code, 409)

    def test_corrupt_unit_blob_fails_whole_export_without_output(self):
        first, second = self.two_articles()
        with StateStore.open(self.root) as state:
            blob = state.artifact_file("source-unit:" + second.version_id)
        blob.write_bytes(b"corrupt")
        with self.assertRaises(ArticleExportError) as raised:
            self.prepare()
        self.assertEqual(raised.exception.status_code, 409)
        self.assert_clean()
        blob.unlink()
        with self.assertRaises(ArticleExportError) as raised:
            self.prepare()
        self.assertEqual(raised.exception.status_code, 409)
        self.assert_clean()

    def test_missing_or_corrupt_raw_representation_fails_after_leasing_and_cleans_up(self):
        first, second = self.two_articles()
        raw_blob = self.root / "objects" / hashlib.sha256(b"publisher response two").hexdigest()
        raw_blob.write_bytes(b"tampered")
        with self.assertRaises(ArticleExportError) as raised:
            self.prepare()
        self.assertEqual((raised.exception.status_code, raised.exception.code),
                         (409, "article_corrupt"))
        self.assert_clean()
        raw_blob.unlink()
        with self.assertRaises(ArticleExportError) as raised:
            self.prepare()
        self.assertEqual(raised.exception.status_code, 409)
        self.assert_clean()

    def test_identity_mismatch_rejects_whole_archive(self):
        self.two_articles()
        with patch("src.article_export._recomputed_normalized_sha256", return_value="0" * 64):
            with self.assertRaises(ArticleExportError) as raised:
                self.prepare()
        self.assertEqual((raised.exception.status_code, raised.exception.code),
                         (409, "article_mismatch"))
        self.assert_clean()

    def test_no_zip_bytes_written_before_all_units_validated(self):
        self.two_articles()
        calls = []
        real = zipfile.ZipFile
        with patch("src.article_export.zipfile.ZipFile",
                   side_effect=lambda *a, **k: calls.append(a) or real(*a, **k)):
            with patch("src.article_export._recomputed_normalized_sha256", return_value="0" * 64):
                with self.assertRaises(ArticleExportError):
                    self.prepare()
        self.assertEqual(calls, [])
        self.assertEqual(self.export_dirs(), [])

    def test_leases_and_staging_released_by_close_exhaustion_and_early_stop(self):
        self.two_articles()
        prepared = self.prepare()
        self.assertEqual(self.lease_count(), 2)
        self.assertEqual(len(self.export_dirs()), 1)
        self.assertTrue(prepared.path.is_file())
        prepared.close()
        prepared.close()  # idempotent
        self.assert_clean()
        self.assertFalse(prepared.path.exists())

        prepared = self.prepare()
        for _ in prepared.iter_chunks(8):
            pass
        self.assert_clean()

        prepared = self.prepare()
        chunks = prepared.iter_chunks(8)
        next(chunks)
        chunks.close()
        self.assert_clean()
        with self.assertRaises(ArticleExportError):
            list(prepared.iter_chunks())

        with self.prepare() as prepared:
            self.assertEqual(self.lease_count(), 2)
        self.assert_clean()

    def test_bounds_exceeded_are_409_export_too_large(self):
        self.two_articles()
        cases = ({"max_articles": 1}, {"max_member_bytes": 50}, {"max_total_bytes": 50})
        for kwargs in cases:
            with self.assertRaises(ArticleExportError) as raised:
                self.prepare(**kwargs)
            self.assertEqual((raised.exception.status_code, raised.exception.code),
                             (409, "export_too_large"), kwargs)
            self.assert_clean()

    def test_oversized_table_grid_is_rejected(self):
        cell = TableCell(0, 0, 200, 200, "Huge", "header")
        block = html_block("t1", "table", "Huge" + "\n" * 199, TableGrid(200, 200, (cell,)))
        self.publish("ep-1", [make_unit(blocks=(block,))])
        with self.assertRaises(ArticleExportError) as raised:
            self.prepare()
        self.assertEqual(raised.exception.code, "export_too_large")
        self.assert_clean()

    def test_testzip_failure_is_409_and_cleans_up(self):
        self.two_articles()
        with patch("zipfile.ZipFile.testzip", return_value="01-bad.md"):
            with self.assertRaises(ArticleExportError) as raised:
                self.prepare()
        self.assertEqual((raised.exception.status_code, raised.exception.code),
                         (409, "export_invalid"))
        self.assert_clean()

    def test_namelist_mismatch_is_409_and_cleans_up(self):
        self.two_articles()
        with patch("zipfile.ZipFile.namelist", return_value=["other.md"]):
            with self.assertRaises(ArticleExportError) as raised:
                self.prepare()
        self.assertEqual(raised.exception.status_code, 409)
        self.assert_clean()

    def test_staging_symlink_is_refused(self):
        self.two_articles()
        link = Path(self.temp.name) / "link"
        link.symlink_to(self.staging, target_is_directory=True)
        with self.assertRaises(ArticleExportError) as raised:
            prepare_episode_export(self.root, "ep-1", link)
        self.assertEqual(raised.exception.status_code, 409)
        self.assert_clean()

    def test_errors_carry_no_paths(self):
        self.two_articles()
        with StateStore.open(self.root) as state:
            blob = state.artifact_file("source-unit:" + make_unit("article-1")[0].version_id)
        blob.write_bytes(b"x")
        with self.assertRaises(ArticleExportError) as raised:
            self.prepare()
        self.assertNotIn(self.temp.name, raised.exception.detail)
        self.assertNotIn(self.temp.name, str(raised.exception))

    def test_export_makes_no_network_calls(self):
        self.two_articles()

        def deny(*_args, **_kwargs):
            raise AssertionError("network used")

        with patch.object(socket.socket, "connect", deny), \
                patch("socket.create_connection", deny), patch("socket.getaddrinfo", deny):
            prepared = self.prepare()
            try:
                self.assertEqual(len(prepared.members), 2)
            finally:
                prepared.close()


class ExportRouteCleanupTests(ExportBase):
    """The HTTP route must release leases and staging however the ASGI send ends."""

    SCOPE = {"type": "http", "asgi": {"spec_version": "2.4"}, "method": "GET", "headers": []}

    def main_module(self):
        with patch.dict(os.environ, {"STORAGE_DIR": self.temp.name, "PYTHON_DOTENV_DISABLED": "1"}), \
                patch("dotenv.load_dotenv"):
            from src import main
        return main

    def drive(self, fail_on):
        main = self.main_module()
        self.two_articles()
        sent = []

        async def receive():
            await asyncio.sleep(3600)

        async def send(message):
            sent.append(message["type"])
            if message["type"] == fail_on:
                raise OSError("client gone")

        async def go():
            with patch.object(main, "STORAGE_DIR", self.temp.name):
                response = await main.export_episode_zip("ep-1")
            self.assertEqual(self.lease_count(), 2, "leases are held until the response ends")
            self.assertEqual(len(self.export_dirs()), 1)
            await response(self.SCOPE, receive, send)

        return go, sent

    def test_failed_first_send_before_any_body_chunk_releases_leases_and_staging(self):
        go, sent = self.drive("http.response.start")
        with self.assertRaises(ClientDisconnect):
            asyncio.run(go())
        self.assertEqual(sent, ["http.response.start"])
        self.assert_clean()

    def test_failure_mid_body_and_successful_completion_also_clean_up(self):
        go, sent = self.drive("http.response.body")
        with self.assertRaises(ClientDisconnect):
            asyncio.run(go())
        self.assertIn("http.response.start", sent)
        self.assert_clean()

    def test_successful_stream_is_a_valid_zip_and_cleans_up(self):
        main = self.main_module()
        self.two_articles()
        body, status = [], []

        async def receive():
            await asyncio.sleep(3600)

        async def send(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])
            elif message["type"] == "http.response.body":
                body.append(message.get("body", b""))

        async def go():
            with patch.object(main, "STORAGE_DIR", self.temp.name):
                response = await main.export_episode_zip("ep-1")
            await response(self.SCOPE, receive, send)

        asyncio.run(go())
        self.assertEqual(status, [200])
        with zipfile.ZipFile(io.BytesIO(b"".join(body))) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(len(archive.namelist()), 2)
        self.assert_clean()

    def test_response_construction_failure_closes_the_prepared_export(self):
        main = self.main_module()
        self.two_articles()

        async def go():
            with patch.object(main, "STORAGE_DIR", self.temp.name), patch.object(
                    main._ClosingStreamingResponse, "__init__", side_effect=RuntimeError("boom")):
                await main.export_episode_zip("ep-1")

        with self.assertRaises(RuntimeError):
            asyncio.run(go())
        self.assert_clean()

    def test_cross_thread_close_while_prepare_thread_still_alive_releases_leases(self):
        self.two_articles()
        ready = threading.Event()
        release_worker = threading.Event()
        holder = {}

        def worker():
            holder["prepared"] = self.prepare()
            ready.set()
            release_worker.wait(timeout=5)

        t = threading.Thread(target=worker)
        t.start()
        try:
            self.assertTrue(ready.wait(timeout=5))
            self.assertEqual(self.lease_count(), 2)
            holder["prepared"].close()
            self.assert_clean()
        finally:
            release_worker.set()
            t.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
