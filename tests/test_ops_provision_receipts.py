"""Tests for src.ops.provision_receipts CLI and src.settings PR B hardening."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.chat import runtime as chat_runtime
from src.evidence_contracts import (
    AcquisitionRecipe,
    BlockRelation,
    CompletionCheck,
    CompletionEvidence,
    DateEvidence,
    PublicationProvenance,
    SourceBlock,
    SourceLocator,
    build_source_unit,
    source_unit_to_dict,
)
from src.generation import runtime as gen_runtime
from src.generation.support_contracts import T57_CATEGORIES
from src.ops import provision_receipts as pr
from src import settings as settings_module
from src.settings import (
    MAX_RUNTIME_BINDINGS_BYTES,
    MODEL_BINDINGS,
    RUNTIME_BINDINGS_FILE_ENV_VAR,
    SettingsConflict,
    SettingsService,
    SettingsValidationError,
    _load_runtime_bindings_override,
)


VALID_SETTINGS = {
    "max_episodes_retained": 14,
    "cron_schedule": "0 7 * * *",
    "timezone_id": "Asia/Singapore",
    "chat_provider": "gemini",
    "chat_model": "gemini-3.6-flash",
}


class _StrSubclass(str):
    pass


class _EmptyStrSubclass(str):
    def __ne__(self, other):
        if other == "":
            return False
        return super().__ne__(other)


class _FakeDist:
    version = "7.4.2"

    def __init__(self, direct_url_text: str | None):
        self._direct_url_text = direct_url_text

    def read_text(self, filename: str) -> str | None:
        if filename == "direct_url.json":
            return self._direct_url_text
        return None


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_unit(article_id: str, publisher: str, url: str, blocks):
    source_blocks = tuple(
        SourceBlock(
            bid,
            kind,
            text,
            SourceLocator("html", {"selector": f"p:nth-of-type({i + 1})"}),
            relations=(BlockRelation("qualifies", qualifies),) if qualifies else (),
        )
        for i, (bid, kind, text, qualifies) in enumerate(blocks)
    )
    body = "\n".join(b.text for b in source_blocks)
    raw = f"<html><body>{body}</body></html>".encode("utf-8")
    date = DateEvidence(
        "publisher_publication", "known", "2026-10-06", "meta:date", "day", "", publisher, (), ""
    )
    checks = tuple(
        CompletionCheck(cid, "passed", f"ref:{cid}:ok")
        for cid in ("identity", "body_boundary", "continuation", "structure")
    )
    return build_source_unit(
        article_id=article_id,
        source_kind="publisher_article",
        unit_scope="single_html_article",
        publication=PublicationProvenance(publisher, url, (date,)),
        acquisition=AcquisitionRecipe(
            mode="controlled_http",
            client="controlled-http-fixture",
            configuration_revision="cfg-v1",
            raw_representation_sha256=hashlib.sha256(raw).hexdigest(),
            decoding="utf-8",
            safe_header_evidence="content-type=text/html",
            extraction_policy_revision="extract-v1",
            members=(),
        ),
        completion=CompletionEvidence(
            decision_id=f"dec-{article_id}",
            profile_revision="profile-v1",
            confirmed_complete=True,
            represented_body_sha256=_sha(body),
            declared_scope="single_html_article",
            required_member_ids=(),
            observed_member_ids=(),
            checks=checks,
        ),
        blocks=source_blocks,
    )


def _cite_dict(unit, index: int) -> dict:
    p = unit.passages[index]
    return {
        "article_id": unit.article_id,
        "version_id": unit.version_id,
        "passage_id": p.passage_id,
        "start": 0,
        "end": len(p.text),
        "quoted_span": p.text,
    }


def _build_t57_cases_payload() -> dict:
    unit_a = _make_unit(
        "art-pinedb",
        "Alder Labs",
        "https://alder.example.com/pinedb",
        [
            ("b1", "paragraph", "PineDB uses tiered compaction for fast writes.", None),
            ("b2", "qualification", "Benchmark excluded multi-region writes.", "b1"),
        ],
    )
    unit_b = _make_unit(
        "art-other",
        "Birch Press",
        "https://birch.example.com/other",
        [("b1", "paragraph", "OakStore batches writes into segments.", None)],
    )
    ua_dict = source_unit_to_dict(unit_a)
    ub_dict = source_unit_to_dict(unit_b)
    cite_a = _cite_dict(unit_a, 0)
    cite_a_qual = _cite_dict(unit_a, 1)
    cite_b = _cite_dict(unit_b, 0)

    cases = []
    for idx, cat in enumerate(sorted(T57_CATEGORIES)):
        cid = f"t57-{idx}"
        if cat == "supported":
            cases.append({
                "case_id": cid,
                "category": cat,
                "expected_valid": True,
                "expected_verdict": "supported",
                "units": [ua_dict],
                "claims": [{
                    "claim_id": cid,
                    "claim_text": unit_a.passages[0].text,
                    "claim_type": "fact",
                    "citations": [cite_a],
                    "caveat_block_ids": [unit_a.blocks[1].block_id],
                    "publisher_attribution": unit_a.publication.publisher,
                }],
                "output_sentences": [unit_a.passages[0].text],
                "uncertainty_claims": [{
                    "claim_id": f"{cid}-u",
                    "claim_text": "Caveat: " + unit_a.passages[1].text,
                    "claim_type": "interpretation",
                    "citations": [cite_a_qual],
                    "caveat_block_ids": [unit_a.blocks[1].block_id],
                    "publisher_attribution": unit_a.publication.publisher,
                }],
            })
        elif cat == "unsupported":
            text = "PineDB launches rockets to Mars daily"
            cases.append({
                "case_id": cid,
                "category": cat,
                "expected_valid": False,
                "expected_verdict": "insufficient",
                "units": [ua_dict],
                "claims": [{
                    "claim_id": cid,
                    "claim_text": text,
                    "claim_type": "fact",
                    "citations": [cite_a],
                    "caveat_block_ids": [],
                    "publisher_attribution": unit_a.publication.publisher,
                }],
                "output_sentences": [text],
            })
        elif cat == "wrongly_attributed":
            cases.append({
                "case_id": cid,
                "category": cat,
                "expected_valid": False,
                "expected_verdict": "contradicted",
                "units": [ua_dict],
                "claims": [{
                    "claim_id": cid,
                    "claim_text": unit_a.passages[0].text,
                    "claim_type": "fact",
                    "citations": [cite_a],
                    "caveat_block_ids": [],
                    "publisher_attribution": "Wrong Publisher",
                }],
                "output_sentences": [unit_a.passages[0].text],
            })
        elif cat == "qualification_losing":
            cases.append({
                "case_id": cid,
                "category": cat,
                "expected_valid": False,
                "expected_verdict": "insufficient",
                "units": [ua_dict],
                "claims": [{
                    "claim_id": cid,
                    "claim_text": unit_a.passages[0].text,
                    "claim_type": "fact",
                    "citations": [cite_a],
                    "caveat_block_ids": [],
                    "publisher_attribution": unit_a.publication.publisher,
                }],
                "output_sentences": [unit_a.passages[0].text],
            })
        elif cat == "conflicting":
            text = "OakStore never batches writes into segments"
            cases.append({
                "case_id": cid,
                "category": cat,
                "expected_valid": False,
                "expected_verdict": "contradicted",
                "units": [ub_dict],
                "claims": [{
                    "claim_id": cid,
                    "claim_text": text,
                    "claim_type": "fact",
                    "citations": [cite_b],
                    "caveat_block_ids": [],
                    "publisher_attribution": unit_b.publication.publisher,
                }],
                "output_sentences": [text],
            })
        elif cat == "irrelevant_citation":
            bad_cite = {
                "article_id": unit_a.article_id,
                "version_id": unit_a.version_id,
                "passage_id": "missing:passage",
                "start": 0,
                "end": 4,
                "quoted_span": "none",
            }
            cases.append({
                "case_id": cid,
                "category": cat,
                "expected_valid": False,
                "expected_verdict": "insufficient",
                "units": [ua_dict],
                "claims": [{
                    "claim_id": cid,
                    "claim_text": unit_a.passages[0].text,
                    "claim_type": "fact",
                    "citations": [bad_cite],
                    "caveat_block_ids": [],
                    "publisher_attribution": unit_a.publication.publisher,
                }],
                "output_sentences": [unit_a.passages[0].text],
            })
        elif cat == "unstated_assumption":
            text = "PineDB achieves 99ms latency universally"
            cases.append({
                "case_id": cid,
                "category": cat,
                "expected_valid": False,
                "expected_verdict": "contradicted",
                "units": [ua_dict],
                "claims": [{
                    "claim_id": cid,
                    "claim_text": text,
                    "claim_type": "fact",
                    "citations": [cite_a],
                    "caveat_block_ids": [],
                    "publisher_attribution": unit_a.publication.publisher,
                }],
                "output_sentences": [text],
            })
    return {"cases": cases}


def _make_review_payload(bindings: dict[str, str], *, rev: int = 1) -> dict:
    gates = {
        key: {
            "verdict": "PASS",
            "artifact_sha256": "a" * 64,
            "reference": f"tp44-{key}-pass-1",
        }
        for key in (
            "real_article_pass_ref",
            "price_pass_ref",
            "capability_pass_ref",
            "adapter_pass_ref",
            "budget_pass_ref",
            "grounding_pass_ref",
            "citation_pass_ref",
            "pi_pass_ref",
        )
    }
    return {
        "decision": "approved",
        "reviewed_settings_revision": rev,
        "approval_ref": "tp44-approval-prb-1",
        "approval_event": {
            "review_stage": "TP44",
            "verdict": "PASS",
            "reviewed_settings_revision": rev,
            "approval_ref": "tp44-approval-prb-1",
            "report_sha256": "b" * 64,
        },
        "bindings": dict(bindings),
        **gates,
    }


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = pr.main(argv)
    return rc, out_buf.getvalue(), err_buf.getvalue()


class OpsProvisionReceiptsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tp-prb-test-")
        self.addCleanup(self._tmp.cleanup)
        # Resolve macOS /var -> /private/var symlink for strict O_NOFOLLOW traversal tests.
        self.root = Path(self._tmp.name).resolve()
        self.cases_path = self.root / "cases.json"
        self.cases_path.write_text(
            json.dumps(_build_t57_cases_payload()), encoding="utf-8"
        )
        os.chmod(self.cases_path, 0o600)

    def _mode(self, path: Path) -> int:
        return stat.S_IMODE(os.lstat(path).st_mode)

    def test_t57_chat_generation_and_both_emit_distinct_schemas(self):
        chat_out = self.root / "receipts" / "chat_t57.json"
        gen_out = self.root / "receipts" / "gen_t57.json"

        rc, out, err = _run_cli([
            "t57",
            "--target", "both",
            "--cases-file", str(self.cases_path),
            "--evaluation-id", "t57-eval-prb-1",
            "--human-frozen-gold",
            "--chat-out", str(chat_out),
            "--generation-out", str(gen_out),
        ])
        self.assertEqual(rc, 0, msg=err)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(self._mode(chat_out), 0o600)
        self.assertEqual(self._mode(gen_out), 0o600)

        chat_data = json.loads(chat_out.read_text(encoding="utf-8"))
        gen_data = json.loads(gen_out.read_text(encoding="utf-8"))
        self.assertEqual(set(chat_data.keys()), chat_runtime._REQUIRED_RECEIPT_KEYS)
        self.assertEqual(len(chat_data.keys()), 17)
        self.assertNotIn("verifier_binding_sha256", chat_data)
        self.assertEqual(set(gen_data.keys()), gen_runtime._REQUIRED_T57_KEYS)
        self.assertEqual(len(gen_data.keys()), 18)
        self.assertIn("verifier_binding_sha256", gen_data)

        self.assertIsNotNone(chat_runtime.load_t57_receipt_file(str(chat_out)))
        self.assertIsNotNone(gen_runtime.load_t57_receipt_file(str(gen_out)))

        # Cross-loading must fail closed.
        self.assertIsNone(gen_runtime.load_t57_receipt_file(str(chat_out)))
        self.assertIsNone(chat_runtime.load_t57_receipt_file(str(gen_out)))

        # Single targets also succeed independently.
        chat_only = self.root / "single_chat.json"
        gen_only = self.root / "single_gen.json"
        self.assertEqual(_run_cli([
            "t57", "--target", "chat", "--cases-file", str(self.cases_path),
            "--evaluation-id", "t57-chat-only", "--human-frozen-gold", "--chat-out", str(chat_only),
        ])[0], 0)
        self.assertEqual(_run_cli([
            "t57", "--target", "generation", "--cases-file", str(self.cases_path),
            "--evaluation-id", "t57-gen-only", "--human-frozen-gold", "--generation-out", str(gen_only),
        ])[0], 0)
        self.assertIsNotNone(chat_runtime.load_t57_receipt_file(str(chat_only)))
        self.assertIsNotNone(gen_runtime.load_t57_receipt_file(str(gen_only)))

    def test_t57_requires_human_frozen_gold_and_distinct_output_paths(self):
        chat_out = self.root / "chat.json"
        gen_out = self.root / "gen.json"
        rc, _, err = _run_cli([
            "t57", "--target", "both", "--cases-file", str(self.cases_path),
            "--evaluation-id", "t57-no-gold", "--chat-out", str(chat_out),
            "--generation-out", str(gen_out),
        ])
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(err)["error"], "human_frozen_gold_required")
        self.assertFalse(chat_out.exists())
        self.assertFalse(gen_out.exists())

        rc_dup, _, err_dup = _run_cli([
            "t57", "--target", "both", "--cases-file", str(self.cases_path),
            "--evaluation-id", "t57-dup-out", "--human-frozen-gold",
            "--chat-out", str(chat_out), "--generation-out", str(chat_out),
        ])
        self.assertEqual(rc_dup, 1)
        self.assertEqual(json.loads(err_dup)["error"], "duplicate_t57_output_paths")

    def test_t57_both_rolls_back_prior_file_and_unlinks_new_file_on_second_target_failure(self):
        chat_out = self.root / "prior_chat.json"
        gen_out = self.root / "new_gen.json"
        prior_content = b'{"prior":"chat-receipt"}\n'
        chat_out.write_bytes(prior_content)
        os.chmod(chat_out, 0o600)

        with patch.object(gen_runtime, "load_t57_receipt_file", return_value=None):
            with self.assertRaises(pr.ProvisionError) as ctx:
                pr.provision_t57(
                    target="both",
                    cases_file=str(self.cases_path),
                    evaluation_id="t57-rollback",
                    human_frozen_gold=True,
                    chat_out=str(chat_out),
                    generation_out=str(gen_out),
                )
        self.assertEqual(ctx.exception.code, "generation_t57_reload_verification_failed")
        self.assertEqual(chat_out.read_bytes(), prior_content)
        self.assertEqual(self._mode(chat_out), 0o600)
        self.assertFalse(gen_out.exists())

    def test_tts_pin_passing_failed_and_reload_rollback(self):
        tts_out = self.root / "receipts" / "tts_pin.json"
        audio_sha = "c" * 64

        res = pr.provision_tts_pin(
            out=str(tts_out),
            evaluation_id="tts-pin-eval-1",
            probe_runner=lambda _v, _t: (True, 1.25, audio_sha, 4096),
        )
        self.assertEqual(res["license_spdx"], "LGPL-3.0-only")
        self.assertEqual(self._mode(tts_out), 0o600)
        loaded = gen_runtime.load_tts_pin_receipt_file(
            str(tts_out), expected_wheel_sha256=pr.DEFAULT_WHEEL_SHA256
        )
        self.assertIsNotNone(loaded)
        self.assertFalse(loaded.is_synthetic_fixture)
        self.assertTrue(loaded.adoption_eligible)
        self.assertEqual(loaded.receipt_digest, res["receipt_digest"])

        # Failed probe rejects without overwriting existing receipt.
        existing_bytes = tts_out.read_bytes()
        with self.assertRaises(pr.ProvisionError) as fail_ctx:
            pr.provision_tts_pin(
                out=str(tts_out),
                evaluation_id="tts-pin-eval-fail",
                probe_runner=lambda _v, _t: (False, 0.0, "", 0),
            )
        self.assertEqual(fail_ctx.exception.code, "tts_probe_failed")
        self.assertEqual(tts_out.read_bytes(), existing_bytes)

        # Reload returning None rolls back pre-existing file.
        with patch.object(gen_runtime, "load_tts_pin_receipt_file", return_value=None):
            with self.assertRaises(pr.ProvisionError) as rb_ctx:
                pr.provision_tts_pin(
                    out=str(tts_out),
                    evaluation_id="tts-pin-eval-rb",
                    probe_runner=lambda _v, _t: (True, 2.0, "d" * 64, 8192),
                )
        self.assertEqual(rb_ctx.exception.code, "tts_pin_reload_verification_failed")
        self.assertEqual(tts_out.read_bytes(), existing_bytes)

        # Reload returning None unlinks newly created target.
        fresh_tts = self.root / "fresh_tts_pin.json"
        with patch.object(gen_runtime, "load_tts_pin_receipt_file", return_value=None):
            with self.assertRaises(pr.ProvisionError):
                pr.provision_tts_pin(
                    out=str(fresh_tts),
                    evaluation_id="tts-pin-eval-rb-new",
                    probe_runner=lambda _v, _t: (True, 2.0, "e" * 64, 8192),
                )
        self.assertFalse(fresh_tts.exists())

    def test_approve_model_end_to_end_and_rollback(self):
        storage_dir = self.root / "storage"
        storage_dir.mkdir()
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")

        bindings = {k: f"rev-{k}" for k in sorted(MODEL_BINDINGS)}
        review_path = self.root / "review.json"
        review_path.write_text(json.dumps(_make_review_payload(bindings, rev=1)), encoding="utf-8")
        os.chmod(review_path, 0o600)
        bindings_out = self.root / "receipts" / "runtime_model_bindings.json"

        # Pre-existing oversized bindings file fails closed BEFORE overwrite.
        bindings_out.parent.mkdir(parents=True, exist_ok=True)
        oversized = b"x" * (MAX_RUNTIME_BINDINGS_BYTES + 10)
        bindings_out.write_bytes(oversized)
        os.chmod(bindings_out, 0o600)
        rc_over, _, err_over = _run_cli([
            "approve-model",
            "--storage-dir", str(storage_dir),
            "--bindings-out", str(bindings_out),
            "--review-file", str(review_path),
        ])
        self.assertEqual(rc_over, 1)
        self.assertEqual(json.loads(err_over)["error"], "file_size_out_of_bounds")
        self.assertEqual(bindings_out.read_bytes(), oversized)

        # Pre-existing valid file rolls back on stale revision conflict.
        prior_bindings = b'{"prior":"bindings"}\n'
        bindings_out.write_bytes(prior_bindings)
        os.chmod(bindings_out, 0o600)
        stale_review = self.root / "stale_review.json"
        stale_review.write_text(json.dumps(_make_review_payload(bindings, rev=99)), encoding="utf-8")
        os.chmod(stale_review, 0o600)
        with self.assertRaises(SettingsConflict):
            pr.provision_approve_model(
                storage_dir=str(storage_dir),
                bindings_out=str(bindings_out),
                review_file=str(stale_review),
                expected_revision=99,
            )
        self.assertEqual(bindings_out.read_bytes(), prior_bindings)
        self.assertEqual(self._mode(bindings_out), 0o600)

        # Fresh happy path writes 0600 bindings and transitions to approved.
        bindings_out.unlink()
        rc, out, err = _run_cli([
            "approve-model",
            "--storage-dir", str(storage_dir),
            "--bindings-out", str(bindings_out),
            "--review-file", str(review_path),
        ])
        self.assertEqual(rc, 0, msg=err)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["selected_model_status"], "approved")
        self.assertEqual(self._mode(bindings_out), 0o600)
        read_back = svc.read(environ={RUNTIME_BINDINGS_FILE_ENV_VAR: str(bindings_out)})
        self.assertEqual(read_back["selected_model_status"], "approved")
        self.assertEqual(read_back["registry_revision"], 2)

    def test_verify_subcommand_pass_and_fail_cases(self):
        chat_out = self.root / "v_chat.json"
        gen_out = self.root / "v_gen.json"
        tts_out = self.root / "v_tts.json"
        storage_dir = self.root / "v_storage"
        storage_dir.mkdir()
        bindings_out = self.root / "v_bindings.json"

        pr.provision_t57(
            target="both",
            cases_file=str(self.cases_path),
            evaluation_id="verify-t57",
            human_frozen_gold=True,
            chat_out=str(chat_out),
            generation_out=str(gen_out),
        )
        pr.provision_tts_pin(
            out=str(tts_out),
            evaluation_id="verify-tts",
            probe_runner=lambda _v, _t: (True, 1.5, "f" * 64, 2048),
        )
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        bindings = {k: "verify-rev-1" for k in MODEL_BINDINGS}
        review_path = self.root / "v_review.json"
        review_path.write_text(json.dumps(_make_review_payload(bindings, rev=1)), encoding="utf-8")
        os.chmod(review_path, 0o600)
        pr.provision_approve_model(
            storage_dir=str(storage_dir),
            bindings_out=str(bindings_out),
            review_file=str(review_path),
        )

        rc_ok, out_ok, err_ok = _run_cli([
            "verify",
            "--chat-t57", str(chat_out),
            "--generation-t57", str(gen_out),
            "--tts-pin", str(tts_out),
            "--wheel-sha256", pr.DEFAULT_WHEEL_SHA256,
            "--bindings-file", str(bindings_out),
            "--storage-dir", str(storage_dir),
        ])
        self.assertEqual(rc_ok, 0, msg=err_ok)
        self.assertTrue(json.loads(out_ok)["ok"])
        self.assertTrue(all(json.loads(out_ok)["checks"].values()))

        # Cross-verified wrong receipt fails closed.
        rc_fail, _, err_fail = _run_cli([
            "verify",
            "--generation-t57", str(chat_out),
        ])
        self.assertEqual(rc_fail, 1)
        fail_json = json.loads(err_fail)
        self.assertFalse(fail_json["ok"])
        self.assertFalse(fail_json["checks"]["generation_t57"])

        # Missing targets fails closed.
        rc_none, _, err_none = _run_cli(["verify"])
        self.assertEqual(rc_none, 1)
        self.assertEqual(json.loads(err_none)["error"], "no_verify_targets_specified")

    def test_path_hardening_rejects_symlink_relative_traversal_nul_and_unsafe_unicode(self):
        real_dir = self.root / "real_dir"
        real_dir.mkdir()
        sym_dir = self.root / "sym_dir"
        sym_dir.symlink_to(real_dir)
        sym_file = self.root / "sym_cases.json"
        sym_file.symlink_to(self.cases_path)

        bad_cases_paths = [
            "relative/cases.json",
            str(self.root / "sub" / ".." / "cases.json"),
            str(self.cases_path) + "\x00bad",
            str(self.root / "bad\u202ecases.json"),
            str(self.root / "bad\x07cases.json"),
            str(self.root / "bad\u2028cases.json"),
            str(sym_file),
            str(sym_dir / "cases.json"),
        ]
        for bad in bad_cases_paths:
            with self.subTest(bad=bad):
                out_file = self.root / "should_not_exist.json"
                rc, _, err = _run_cli([
                    "t57", "--target", "chat", "--cases-file", bad,
                    "--evaluation-id", "bad-path", "--human-frozen-gold",
                    "--chat-out", str(out_file),
                ])
                self.assertEqual(rc, 1)
                self.assertFalse(json.loads(err)["ok"])
                self.assertFalse(out_file.exists())

    def test_error_output_never_leaks_exception_message(self):
        secret = "SUPER_SECRET_TOKEN_SHOULD_NOT_LEAK_98765"
        with patch.object(pr, "provision_t57", side_effect=RuntimeError(secret)):
            rc, out, err = _run_cli([
                "t57",
                "--target", "chat",
                "--cases-file", str(self.cases_path),
                "--evaluation-id", "leak-test",
                "--human-frozen-gold",
                "--chat-out", str(self.root / "leak_out.json"),
            ])
        self.assertEqual(rc, 1)
        self.assertNotIn(secret, out)
        self.assertNotIn(secret, err)
        err_payload = json.loads(err)
        self.assertEqual(err_payload["error"], "unexpected_error")
        self.assertEqual(err_payload["exception_type"], "RuntimeError")

    def test_settings_strict_type_guards_reject_str_subclass_and_non_str(self):
        bfile = self.root / "type_bindings.json"
        bindings = {k: "rev-type-1" for k in MODEL_BINDINGS}
        bfile.write_text(json.dumps(bindings), encoding="utf-8")
        os.chmod(bfile, 0o600)

        # str subclass path or JSON env var rejected.
        _, ok_sub_file = _load_runtime_bindings_override(
            {RUNTIME_BINDINGS_FILE_ENV_VAR: _StrSubclass(str(bfile))}
        )
        self.assertFalse(ok_sub_file)
        _, ok_sub_json = _load_runtime_bindings_override(
            {"TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": _StrSubclass(json.dumps(bindings))}
        )
        self.assertFalse(ok_sub_json)
        _, ok_int_file = _load_runtime_bindings_override({RUNTIME_BINDINGS_FILE_ENV_VAR: 123})
        self.assertFalse(ok_int_file)
        _, ok_dict_json = _load_runtime_bindings_override(
            {"TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": bindings}
        )
        self.assertFalse(ok_dict_json)

        storage_dir = self.root / "guard_storage"
        storage_dir.mkdir()
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")

        # record_model_approval rejects str subclass values and unsafe Unicode.
        with patch.object(settings_module, "CURRENT_MODEL_BINDINGS", bindings):
            bad_review = _make_review_payload(bindings, rev=1)
            bad_review["approval_ref"] = _StrSubclass("tp44-approval-prb-1")
            bad_review["approval_event"]["approval_ref"] = "tp44-approval-prb-1"
            with self.assertRaises(SettingsValidationError):
                svc.record_model_approval(bad_review, expected_revision=1)

            bad_binding_review = _make_review_payload(bindings, rev=1)
            bad_binding_review["bindings"]["price_revision"] = _StrSubclass("rev-type-1")
            with self.assertRaises(SettingsValidationError):
                svc.record_model_approval(bad_binding_review, expected_revision=1)

            bad_unicode_review = _make_review_payload(
                {**bindings, "price_revision": "rev\u202etype"}, rev=1
            )
            with self.assertRaises(SettingsValidationError):
                svc.record_model_approval(bad_unicode_review, expected_revision=1)

            bad_non_str_review = _make_review_payload(bindings, rev=1)
            bad_non_str_review["bindings"]["price_revision"] = 42
            with self.assertRaises(SettingsValidationError):
                svc.record_model_approval(bad_non_str_review, expected_revision=1)

        # record_model_binding_change rejects str subclass, non-str, and unsafe Unicode.
        for bad_val, bad_reason in (
            (_StrSubclass("next-rev"), "reason-ok"),
            ("next-rev", _StrSubclass("reason-ok")),
            (123, "reason-ok"),
            ({"v": 1}, "reason-ok"),
            ("next\u2028rev", "reason-ok"),
            ("next-rev", "reason\u202eok"),
        ):
            with self.subTest(bad_val=bad_val, bad_reason=bad_reason):
                with self.assertRaises(SettingsValidationError):
                    svc.record_model_binding_change(
                        "price_revision", bad_val, reason_ref=bad_reason, expected_revision=1
                    )

    def test_review_requires_top_level_decision_and_reviewed_settings_revision(self):
        storage_dir = self.root / "req_keys_storage"
        storage_dir.mkdir()
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        bindings = {k: "rev-req-1" for k in MODEL_BINDINGS}
        bindings_out = self.root / "req_keys_bindings.json"

        for missing_key in ("decision", "reviewed_settings_revision"):
            with self.subTest(missing_key=missing_key):
                bad = _make_review_payload(bindings, rev=1)
                del bad[missing_key]
                review_path = self.root / f"missing_{missing_key}.json"
                review_path.write_text(json.dumps(bad), encoding="utf-8")
                os.chmod(review_path, 0o600)
                with self.assertRaises(pr.ProvisionError) as ctx:
                    pr.provision_approve_model(
                        storage_dir=str(storage_dir),
                        bindings_out=str(bindings_out),
                        review_file=str(review_path),
                    )
                self.assertEqual(ctx.exception.code, "invalid_review_payload")
                self.assertFalse(bindings_out.exists())

    def test_approve_model_verifies_on_disk_report_and_gate_artifact_digests(self):
        storage_dir = self.root / "dig_storage"
        storage_dir.mkdir()
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        bindings = {k: "rev-dig-1" for k in MODEL_BINDINGS}

        report_file = self.root / "tp44_report.json"
        report_bytes = b'{"stage":"TP44","verdict":"PASS"}\n'
        report_file.write_bytes(report_bytes)
        os.chmod(report_file, 0o600)
        report_sha = hashlib.sha256(report_bytes).hexdigest()

        gate_file = self.root / "price_gate.json"
        gate_bytes = b'{"gate":"price","verdict":"PASS"}\n'
        gate_file.write_bytes(gate_bytes)
        os.chmod(gate_file, 0o600)
        gate_sha = hashlib.sha256(gate_bytes).hexdigest()

        good_review = _make_review_payload(bindings, rev=1)
        good_review["approval_event"]["report_sha256"] = report_sha
        good_review["price_pass_ref"] = {
            "verdict": "PASS",
            "artifact_sha256": gate_sha,
            "reference": str(gate_file),
        }
        good_review_path = self.root / "dig_review_good.json"
        good_review_path.write_text(json.dumps(good_review), encoding="utf-8")
        os.chmod(good_review_path, 0o600)

        bindings_out = self.root / "dig_bindings.json"

        # Mismatched report digest fails closed before writing bindings.
        bad_report_review = json.loads(json.dumps(good_review))
        bad_report_review["approval_event"]["report_sha256"] = "0" * 64
        bad_report_path = self.root / "dig_review_bad_report.json"
        bad_report_path.write_text(json.dumps(bad_report_review), encoding="utf-8")
        os.chmod(bad_report_path, 0o600)
        with self.assertRaises(pr.ProvisionError) as ctx:
            pr.provision_approve_model(
                storage_dir=str(storage_dir),
                bindings_out=str(bindings_out),
                review_file=str(bad_report_path),
                report_file=str(report_file),
            )
        self.assertEqual(ctx.exception.code, "approval_report_digest_mismatch")
        self.assertFalse(bindings_out.exists())

        # Mismatched gate artifact digest fails closed.
        bad_gate_review = json.loads(json.dumps(good_review))
        bad_gate_review["price_pass_ref"]["artifact_sha256"] = "1" * 64
        bad_gate_path = self.root / "dig_review_bad_gate.json"
        bad_gate_path.write_text(json.dumps(bad_gate_review), encoding="utf-8")
        os.chmod(bad_gate_path, 0o600)
        with self.assertRaises(pr.ProvisionError) as ctx:
            pr.provision_approve_model(
                storage_dir=str(storage_dir),
                bindings_out=str(bindings_out),
                review_file=str(bad_gate_path),
                report_file=str(report_file),
            )
        self.assertEqual(ctx.exception.code, "gate_artifact_digest_mismatch")
        self.assertFalse(bindings_out.exists())

        # Missing gate artifact path fails closed.
        missing_gate_review = json.loads(json.dumps(good_review))
        missing_gate_review["price_pass_ref"]["reference"] = str(self.root / "does_not_exist.json")
        missing_gate_path = self.root / "dig_review_missing_gate.json"
        missing_gate_path.write_text(json.dumps(missing_gate_review), encoding="utf-8")
        os.chmod(missing_gate_path, 0o600)
        with self.assertRaises(pr.ProvisionError) as ctx:
            pr.provision_approve_model(
                storage_dir=str(storage_dir),
                bindings_out=str(bindings_out),
                review_file=str(missing_gate_path),
                report_file=str(report_file),
            )
        self.assertEqual(ctx.exception.code, "file_stat_failed")
        self.assertFalse(bindings_out.exists())

        # Matching report and gate artifact digests succeed and report verification metadata.
        res = pr.provision_approve_model(
            storage_dir=str(storage_dir),
            bindings_out=str(bindings_out),
            review_file=str(good_review_path),
            report_file=str(report_file),
        )
        self.assertEqual(res["selected_model_status"], "approved")
        ev = res["evidence_verification"]
        self.assertTrue(ev["report_digest_verified"])
        self.assertEqual(ev["verified_gate_artifacts"], ["price_pass_ref"])
        self.assertIn("pi_pass_ref", ev["operator_attested_gate_refs"])
        self.assertNotIn("price_pass_ref", ev["operator_attested_gate_refs"])

    def test_t57_cases_sha256_pinning_pass_and_mismatch(self):
        cases_sha = hashlib.sha256(self.cases_path.read_bytes()).hexdigest()
        chat_out = self.root / "pinned_chat.json"

        with self.assertRaises(pr.ProvisionError) as bad_ctx:
            pr.provision_t57(
                target="chat",
                cases_file=str(self.cases_path),
                evaluation_id="t57-pin-bad",
                human_frozen_gold=True,
                chat_out=str(chat_out),
                cases_sha256="0" * 64,
            )
        self.assertEqual(bad_ctx.exception.code, "cases_digest_mismatch")
        self.assertFalse(chat_out.exists())

        with self.assertRaises(pr.ProvisionError) as fmt_ctx:
            pr.provision_t57(
                target="chat",
                cases_file=str(self.cases_path),
                evaluation_id="t57-pin-fmt",
                human_frozen_gold=True,
                chat_out=str(chat_out),
                cases_sha256="not-a-sha256",
            )
        self.assertEqual(fmt_ctx.exception.code, "invalid_cases_sha256")

        res = pr.provision_t57(
            target="chat",
            cases_file=str(self.cases_path),
            evaluation_id="t57-pin-ok",
            human_frozen_gold=True,
            chat_out=str(chat_out),
            cases_sha256=cases_sha,
        )
        self.assertTrue(res["cases_sha256_pinned"])
        self.assertEqual(res["cases_sha256"], cases_sha)

    def test_raw_length_and_canonical_stripping_in_settings_and_cli(self):
        # Raw length > 256 (even if stripped <= 256) rejected by CLI _validate_safe_str.
        padded_too_long = (" " * 200) + ("x" * 60)
        with self.assertRaises(pr.ProvisionError) as cli_ctx:
            pr._validate_safe_str(padded_too_long, "too_long", max_len=256)
        self.assertEqual(cli_ctx.exception.code, "too_long")

        # Raw length > 256 rejected by _load_runtime_bindings_override.
        bad_bindings = {k: "rev-1" for k in MODEL_BINDINGS}
        bad_bindings["price_revision"] = padded_too_long
        _, ok_long = _load_runtime_bindings_override(
            {"TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": json.dumps(bad_bindings)}
        )
        self.assertFalse(ok_long)

        # Canonical stripping and raw length enforcement in record_model_approval & binding change.
        storage_dir = self.root / "canon_storage"
        storage_dir.mkdir()
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        clean_bindings = {k: "rev-canon-1" for k in MODEL_BINDINGS}

        with patch.object(settings_module, "CURRENT_MODEL_BINDINGS", clean_bindings):
            # Override env var set to invalid path must fail closed, never fall back to CURRENT_MODEL_BINDINGS.
            valid_rev = _make_review_payload(clean_bindings, rev=1)
            with self.assertRaises(SettingsValidationError) as ov_ctx:
                svc.record_model_approval(
                    valid_rev,
                    expected_revision=1,
                    environ={RUNTIME_BINDINGS_FILE_ENV_VAR: str(self.root / "missing.json")},
                )
            self.assertEqual(ov_ctx.exception.fields.get("model_review"), "invalid_runtime_bindings_override")

            # Empty str subclass must also fail closed as invalid override.
            with self.assertRaises(SettingsValidationError):
                svc.record_model_approval(
                    valid_rev,
                    expected_revision=1,
                    environ={RUNTIME_BINDINGS_FILE_ENV_VAR: _EmptyStrSubclass("")},
                )

            # Padded > 256 raw length rejected for approval_ref and binding value.
            long_ref_rev = _make_review_payload(clean_bindings, rev=1)
            long_ref_rev["approval_ref"] = padded_too_long
            long_ref_rev["approval_event"]["approval_ref"] = padded_too_long
            with self.assertRaises(SettingsValidationError):
                svc.record_model_approval(long_ref_rev, expected_revision=1)

            long_bind_rev = _make_review_payload(
                {**clean_bindings, "price_revision": padded_too_long}, rev=1
            )
            with self.assertRaises(SettingsValidationError):
                svc.record_model_approval(long_bind_rev, expected_revision=1)

            # Whitespace-padded valid strings are stripped canonically and do not go stale.
            padded_bindings = {k: "  rev-canon-1  " for k in MODEL_BINDINGS}
            padded_rev = _make_review_payload(padded_bindings, rev=1)
            padded_rev["approval_ref"] = "  tp44-canon-1  "
            padded_rev["approval_event"]["approval_ref"] = "tp44-canon-1"
            padded_rev["price_pass_ref"]["reference"] = "  tp44-price-ref  "
            committed = svc.record_model_approval(padded_rev, expected_revision=1)
            self.assertEqual(committed["selected_model_status"], "approved")
            self.assertEqual(committed["registry_change_ref"], "tp44-canon-1")
            entry = committed["model_registry"][0]
            self.assertEqual(entry["approval_ref"], "tp44-canon-1")
            self.assertEqual(entry["approval_ref"], entry["review_evidence"]["approval_ref"])
            self.assertEqual(entry["review_evidence"]["approval_event"]["approval_ref"], "tp44-canon-1")
            self.assertEqual(entry["review_evidence"]["price_pass_ref"]["reference"], "tp44-price-ref")
            self.assertEqual(entry["evidence_bindings"]["price_revision"], "rev-canon-1")
            self.assertEqual(entry["current_bindings"]["price_revision"], "rev-canon-1")

        # record_model_binding_change rejects > 256 raw value or reason_ref, detects stripped unchanged, stores stripped.
        with self.assertRaises(SettingsValidationError):
            svc.record_model_binding_change(
                "price_revision", padded_too_long, reason_ref="ok-reason", expected_revision=2
            )
        with self.assertRaises(SettingsValidationError):
            svc.record_model_binding_change(
                "price_revision", "rev-canon-2", reason_ref=padded_too_long, expected_revision=2
            )
        with self.assertRaises(SettingsConflict):
            svc.record_model_binding_change(
                "price_revision", "  rev-canon-1  ", reason_ref="same-reason", expected_revision=2
            )
        changed = svc.record_model_binding_change(
            "price_revision", "  rev-canon-2  ", reason_ref="  bump-reason  ", expected_revision=2
        )
        self.assertEqual(changed["registry_change_ref"], "bump-reason")
        self.assertEqual(changed["model_registry"][0]["current_bindings"]["price_revision"], "rev-canon-2")

    def test_runtime_bindings_file_precedence_symlinks_unicode_and_verify_strips_json(self):
        file_bindings = {k: "from-file" for k in MODEL_BINDINGS}
        json_bindings = {k: "from-json" for k in MODEL_BINDINGS}
        bfile = self.root / "pref_bindings.json"
        bfile.write_text(json.dumps(file_bindings), encoding="utf-8")
        os.chmod(bfile, 0o600)

        # File loader takes precedence over JSON env var.
        merged, ok = _load_runtime_bindings_override({
            RUNTIME_BINDINGS_FILE_ENV_VAR: str(bfile),
            "TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": json.dumps(json_bindings),
        })
        self.assertTrue(ok)
        self.assertEqual(merged["price_revision"], "from-file")

        # Invalid file env var must NOT fall back to valid JSON env var.
        _, ok_no_fb = _load_runtime_bindings_override({
            RUNTIME_BINDINGS_FILE_ENV_VAR: str(self.root / "missing_pref.json"),
            "TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": json.dumps(json_bindings),
        })
        self.assertFalse(ok_no_fb)

        # Empty str subclass, leading //, trailing /, and . segment rejected.
        for bad_path in (
            _EmptyStrSubclass(""),
            "//" + str(bfile).lstrip("/"),
            str(bfile) + "/",
            f"{self.root}/./pref_bindings.json",
        ):
            with self.subTest(bad_path=bad_path):
                _, ok_bad = _load_runtime_bindings_override({RUNTIME_BINDINGS_FILE_ENV_VAR: bad_path})
                self.assertFalse(ok_bad)
        _, ok_bad_empty_json = _load_runtime_bindings_override(
            {"TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": _EmptyStrSubclass("")}
        )
        self.assertFalse(ok_bad_empty_json)

        # Intermediate parent directory symlink rejected by O_NOFOLLOW dir_fd traversal.
        real_parent = self.root / "real_bind_parent"
        real_parent.mkdir()
        inner_bfile = real_parent / "bindings.json"
        inner_bfile.write_text(json.dumps(file_bindings), encoding="utf-8")
        os.chmod(inner_bfile, 0o600)
        sym_parent = self.root / "sym_bind_parent"
        sym_parent.symlink_to(real_parent)
        _, ok_sym = _load_runtime_bindings_override(
            {RUNTIME_BINDINGS_FILE_ENV_VAR: str(sym_parent / "bindings.json")}
        )
        self.assertFalse(ok_sym)

        # Co (private use) and Cs (surrogate) Unicode categories rejected in settings loader.
        for bad_char in ("\ue000", "\ud800"):
            with self.subTest(bad_char=repr(bad_char)):
                self.assertTrue(settings_module._has_unsafe_binding_chars(f"rev{bad_char}1"))
                bad_u_bindings = {**json_bindings, "price_revision": f"rev{bad_char}1"}
                _, ok_u = _load_runtime_bindings_override(
                    {"TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": json.dumps(bad_u_bindings)}
                )
                self.assertFalse(ok_u)

        # verify_receipts(storage_dir=...) without --bindings-file ignores JSON env var.
        storage_dir = self.root / "ver_json_storage"
        storage_dir.mkdir()
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        review_path = self.root / "ver_json_review.json"
        review_path.write_text(json.dumps(_make_review_payload(json_bindings, rev=1)), encoding="utf-8")
        os.chmod(review_path, 0o600)
        b_out = self.root / "ver_json_bindings.json"
        pr.provision_approve_model(
            storage_dir=str(storage_dir),
            bindings_out=str(b_out),
            review_file=str(review_path),
        )
        with patch.dict(
            os.environ,
            {"TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": json.dumps(json_bindings)},
        ):
            ok_ver, res_ver = pr.verify_receipts(storage_dir=str(storage_dir))
        self.assertFalse(ok_ver)
        self.assertFalse(res_ver["checks"]["storage_dir"])

    def test_path_hardening_rejects_trailing_slash_dot_and_normalized_duplicate_t57(self):
        for bad in (
            f"{self.root}/dir_form/",
            f"{self.root}/./file.json",
            f"{self.root}/sub/./file.json",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(pr.ProvisionError) as ctx:
                    pr._validate_safe_abs_path(bad)
                self.assertEqual(ctx.exception.code, "invalid_path")

        # Duplicate normalized paths (internal //) fail closed with duplicate_t57_output_paths.
        a = self.root / "dup_a.json"
        with self.assertRaises(pr.ProvisionError) as dup_ctx:
            pr.provision_t57(
                target="both",
                cases_file=str(self.cases_path),
                evaluation_id="dup-norm",
                human_frozen_gold=True,
                chat_out=str(a),
                generation_out=f"{self.root}//dup_a.json",
            )
        self.assertEqual(dup_ctx.exception.code, "duplicate_t57_output_paths")

    def test_tts_pin_voice_allowlist_wheel_file_direct_url_and_metadata_rejections(self):
        tts_out = self.root / "tts_checks.json"
        runner = lambda _v, _t: (True, 1.0, "a" * 64, 1024)

        # Delimiter injection in voice rejected.
        for bad_voice in ("en:US", "en=US", "en/US", "en US", "en-US;bad"):
            with self.subTest(bad_voice=bad_voice):
                with self.assertRaises(pr.ProvisionError) as v_ctx:
                    pr.provision_tts_pin(
                        out=str(tts_out),
                        evaluation_id="bad-voice",
                        voice=bad_voice,
                        probe_runner=runner,
                    )
                self.assertEqual(v_ctx.exception.code, "invalid_voice")

        # Unapproved license and bad wheel_sha256 rejected.
        with self.assertRaises(pr.ProvisionError) as l_ctx:
            pr.provision_tts_pin(
                out=str(tts_out),
                evaluation_id="bad-lic",
                license_spdx="GPL-3.0-only",
                probe_runner=runner,
            )
        self.assertEqual(l_ctx.exception.code, "unapproved_tts_license")

        with self.assertRaises(pr.ProvisionError) as s_ctx:
            pr.provision_tts_pin(
                out=str(tts_out),
                evaluation_id="bad-sha",
                wheel_sha256="zz" * 32,
                probe_runner=runner,
            )
        self.assertEqual(s_ctx.exception.code, "invalid_wheel_sha256")

        # Missing or mismatched edge-tts version rejected.
        with patch("importlib.metadata.version", side_effect=pr.importlib.metadata.PackageNotFoundError("edge-tts")):
            with self.assertRaises(pr.ProvisionError) as m_ctx:
                pr.provision_tts_pin(out=str(tts_out), evaluation_id="miss-pkg", probe_runner=runner)
            self.assertEqual(m_ctx.exception.code, "tts_package_missing")

        with patch("importlib.metadata.version", return_value="0.0.1"):
            with self.assertRaises(pr.ProvisionError) as ver_ctx:
                pr.provision_tts_pin(out=str(tts_out), evaluation_id="bad-ver", probe_runner=runner)
            self.assertEqual(ver_ctx.exception.code, "tts_package_version_mismatch")

        # Local wheel file digest matching / mismatching.
        wheel_path = self.root / "edge_tts-7.4.2-py3-none-any.whl"
        wheel_bytes = b"fake-wheel-bytes-for-digest-test"
        wheel_path.write_bytes(wheel_bytes)
        os.chmod(wheel_path, 0o600)
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()

        with self.assertRaises(pr.ProvisionError) as w_bad:
            pr.provision_tts_pin(
                out=str(tts_out),
                evaluation_id="wheel-bad",
                wheel_sha256="0" * 64,
                wheel_file=str(wheel_path),
                probe_runner=runner,
            )
        self.assertEqual(w_bad.exception.code, "tts_wheel_digest_mismatch")

        ok_res = pr.provision_tts_pin(
            out=str(tts_out),
            evaluation_id="wheel-ok",
            wheel_sha256=wheel_sha,
            wheel_file=str(wheel_path),
            probe_runner=runner,
        )
        self.assertTrue(ok_res["wheel_digest_verified_on_disk"])

        # direct_url.json archive_info.hash mismatch and malformed JSON rejected.
        bad_direct = json.dumps({"archive_info": {"hash": f"sha256={'1' * 64}"}})
        with patch("importlib.metadata.distribution", return_value=_FakeDist(bad_direct)):
            with self.assertRaises(pr.ProvisionError) as d_bad:
                pr.provision_tts_pin(
                    out=str(tts_out),
                    evaluation_id="direct-bad",
                    wheel_sha256=wheel_sha,
                    probe_runner=runner,
                )
            self.assertEqual(d_bad.exception.code, "tts_wheel_digest_mismatch")

        with patch("importlib.metadata.distribution", return_value=_FakeDist("{not-json")):
            with self.assertRaises(pr.ProvisionError) as d_inv:
                pr.provision_tts_pin(
                    out=str(tts_out),
                    evaluation_id="direct-inv",
                    wheel_sha256=wheel_sha,
                    probe_runner=runner,
                )
            self.assertEqual(d_inv.exception.code, "invalid_json")

        good_direct = json.dumps({"archive_info": {"hash": f"sha256={wheel_sha}"}})
        with patch("importlib.metadata.distribution", return_value=_FakeDist(good_direct)):
            ok_direct = pr.provision_tts_pin(
                out=str(tts_out),
                evaluation_id="direct-ok",
                wheel_sha256=wheel_sha,
                probe_runner=runner,
            )
            self.assertTrue(ok_direct["wheel_digest_verified_on_disk"])

    def test_approve_model_post_commit_verification_failure_avoids_split_brain(self):
        storage_dir = self.root / "split_storage"
        storage_dir.mkdir()
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        bindings = {k: "rev-split-1" for k in MODEL_BINDINGS}
        review_path = self.root / "split_review.json"
        review_path.write_text(json.dumps(_make_review_payload(bindings, rev=1)), encoding="utf-8")
        os.chmod(review_path, 0o600)
        bindings_out = self.root / "split_bindings.json"

        seen_envs: list[dict] = []
        orig_record = SettingsService.record_model_approval

        def _commit_then_bad_status(self_svc, review, *, expected_revision, environ=None):
            seen_envs.append(dict(environ or {}))
            committed = orig_record(self_svc, review, expected_revision=expected_revision, environ=environ)
            return {**committed, "selected_model_status": "stale"}

        with patch.object(SettingsService, "record_model_approval", _commit_then_bad_status):
            with patch.object(SettingsService, "read", side_effect=AssertionError("redundant post-commit read")):
                with self.assertRaises(pr.ProvisionError) as ctx:
                    pr.provision_approve_model(
                        storage_dir=str(storage_dir),
                        bindings_out=str(bindings_out),
                        review_file=str(review_path),
                        expected_revision=1,
                        environ={"TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON": '{"injected": "bad"}'},
                    )
        self.assertEqual(ctx.exception.code, "model_approval_post_commit_verification_failed")
        self.assertTrue(ctx.exception.extra.get("db_committed"))
        self.assertTrue(ctx.exception.extra.get("bindings_retained"))
        # JSON env var was stripped before record_model_approval.
        self.assertEqual(len(seen_envs), 1)
        self.assertNotIn("TECHPULSE_RUNTIME_MODEL_BINDINGS_JSON", seen_envs[0])
        self.assertEqual(seen_envs[0].get(RUNTIME_BINDINGS_FILE_ENV_VAR), str(bindings_out))
        # Bindings file stays on disk matching the committed SQLite approval (no split-brain).
        self.assertTrue(bindings_out.exists())
        read_back = svc.read(environ={RUNTIME_BINDINGS_FILE_ENV_VAR: str(bindings_out)})
        self.assertEqual(read_back["selected_model_status"], "approved")

    def test_pre_replace_failure_mode_preservation_and_rollback_error_reporting(self):
        # 1. Pre-replace failure on non-existent target does not call os.unlink.
        new_tts = self.root / "pre_fail_new.json"
        with patch.object(pr.os, "replace", side_effect=OSError("simulated ENOSPC")):
            with patch.object(pr, "_rollback_target_dirfd") as mock_rb:
                with self.assertRaises(pr.ProvisionError) as ctx:
                    pr.provision_tts_pin(
                        out=str(new_tts),
                        evaluation_id="pre-fail-new",
                        probe_runner=lambda _v, _t: (True, 1.0, "a" * 64, 1024),
                    )
        self.assertEqual(ctx.exception.code, "atomic_write_failed")
        mock_rb.assert_not_called()
        self.assertFalse(new_tts.exists())

        # 2. Pre-replace failure on existing 0o640 file does not call rollback or change mode.
        existing_640 = self.root / "existing_640.json"
        prior_data = b'{"prior":"mode640"}\n'
        existing_640.write_bytes(prior_data)
        os.chmod(existing_640, 0o640)
        with patch.object(pr.os, "replace", side_effect=OSError("simulated ENOSPC")):
            with patch.object(pr, "_rollback_target_dirfd") as mock_rb:
                with self.assertRaises(pr.ProvisionError):
                    pr.provision_tts_pin(
                        out=str(existing_640),
                        evaluation_id="pre-fail-existing",
                        probe_runner=lambda _v, _t: (True, 1.0, "a" * 64, 1024),
                    )
        mock_rb.assert_not_called()
        self.assertEqual(existing_640.read_bytes(), prior_data)
        self.assertEqual(self._mode(existing_640), 0o640)

        # 3. Post-replace rollback preserves non-0600 prior mode (0o640 and 0o644).
        for prior_mode in (0o640, 0o644):
            with self.subTest(prior_mode=oct(prior_mode)):
                target = self.root / f"rb_mode_{prior_mode:o}.json"
                target.write_bytes(prior_data)
                os.chmod(target, prior_mode)
                with patch.object(gen_runtime, "load_tts_pin_receipt_file", return_value=None):
                    with self.assertRaises(pr.ProvisionError) as rb_ctx:
                        pr.provision_tts_pin(
                            out=str(target),
                            evaluation_id="rb-mode",
                            probe_runner=lambda _v, _t: (True, 1.0, "b" * 64, 1024),
                        )
                self.assertEqual(rb_ctx.exception.code, "tts_pin_reload_verification_failed")
                self.assertEqual(target.read_bytes(), prior_data)
                self.assertEqual(self._mode(target), prior_mode)

        # 4. _rollback_target_dirfd with existed=True and prior_bytes=None refuses to unlink.
        pfd = pr._open_parent_dirfd(existing_640, create_missing=False)
        try:
            with self.assertRaises(pr.ProvisionError) as miss_ctx:
                pr._rollback_target_dirfd(pfd, existing_640.name, True, None, 0o640)
            self.assertEqual(miss_ctx.exception.code, "rollback_missing_prior_bytes")
            self.assertTrue(existing_640.exists())
        finally:
            os.close(pfd)

        # 5. Rollback OSError is surfaced via ProvisionError.extra and CLI stderr without leaking secret.
        secret_msg = "DISK_SECRET_ERR_12345"
        with patch.object(gen_runtime, "load_tts_pin_receipt_file", return_value=None):
            with patch.object(pr, "_rollback_target_dirfd", side_effect=OSError(secret_msg)):
                with self.assertRaises(pr.ProvisionError) as err_ctx:
                    pr.provision_tts_pin(
                        out=str(existing_640),
                        evaluation_id="rb-err",
                        probe_runner=lambda _v, _t: (True, 1.0, "b" * 64, 1024),
                    )
        self.assertEqual(err_ctx.exception.code, "tts_pin_reload_verification_failed")
        self.assertTrue(err_ctx.exception.extra.get("rollback_failed"))
        self.assertEqual(err_ctx.exception.extra.get("rollback_failed_targets"), ["tts_pin"])
        self.assertNotIn(secret_msg, str(err_ctx.exception.extra))

        # CLI emission includes rollback_failed metadata.
        with patch.object(pr, "provision_tts_pin", side_effect=err_ctx.exception):
            rc_cli, _, err_cli = _run_cli([
                "tts-pin",
                "--out", str(existing_640),
                "--evaluation-id", "rb-err-cli",
            ])
        self.assertEqual(rc_cli, 1)
        cli_json = json.loads(err_cli)
        self.assertTrue(cli_json["rollback_failed"])
        self.assertEqual(cli_json["rollback_failed_targets"], ["tts_pin"])
        self.assertNotIn(secret_msg, err_cli)

        # Non-ProvisionError primary with rollback OSError wraps safely with rollback_failed.
        storage_dir = self.root / "rb_conflict_storage"
        storage_dir.mkdir()
        svc = SettingsService(storage_dir)
        svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        bindings = {k: "rev-rb-1" for k in MODEL_BINDINGS}
        stale_rev_path = self.root / "rb_stale_review.json"
        stale_rev_path.write_text(json.dumps(_make_review_payload(bindings, rev=99)), encoding="utf-8")
        os.chmod(stale_rev_path, 0o600)
        b_rb = self.root / "rb_bindings.json"
        with patch.object(pr, "_rollback_target_dirfd", side_effect=OSError(secret_msg)):
            with self.assertRaises(pr.ProvisionError) as wrap_ctx:
                pr.provision_approve_model(
                    storage_dir=str(storage_dir),
                    bindings_out=str(b_rb),
                    review_file=str(stale_rev_path),
                    expected_revision=99,
                )
        self.assertEqual(wrap_ctx.exception.code, "rollback_failed")
        self.assertTrue(wrap_ctx.exception.extra["rollback_failed"])
        self.assertEqual(wrap_ctx.exception.extra["rollback_failed_targets"], ["bindings"])
        self.assertEqual(wrap_ctx.exception.extra["primary_error_type"], "SettingsConflict")

    def test_t57_malformed_case_payloads_rejected(self):
        base = _build_t57_cases_payload()
        malformed_payloads = [
            {},
            {"cases": []},
            {"cases": ["not-a-dict"]},
            {"cases": [{k: v for k, v in base["cases"][0].items() if k != "units"}]},
            {"cases": [{**base["cases"][0], "category": "unknown_category"}]},
            {"cases": [{**base["cases"][0], "expected_verdict": "maybe"}]},
            {"cases": [{**base["cases"][0], "expected_valid": "yes"}]},
            {"cases": [{**base["cases"][0], "units": [{"bad": "unit"}]}]},
        ]
        for idx, payload in enumerate(malformed_payloads):
            with self.subTest(idx=idx):
                bad_cases = self.root / f"malformed_{idx}.json"
                bad_cases.write_text(json.dumps(payload), encoding="utf-8")
                os.chmod(bad_cases, 0o600)
                out_file = self.root / f"malformed_out_{idx}.json"
                with self.assertRaises(pr.ProvisionError):
                    pr.provision_t57(
                        target="chat",
                        cases_file=str(bad_cases),
                        evaluation_id="malformed",
                        human_frozen_gold=True,
                        chat_out=str(out_file),
                    )
                self.assertFalse(out_file.exists())

    def test_cross_check_tts_wheel_digest_pep610_hashes_and_conflicts(self):
        expected = pr.DEFAULT_WHEEL_SHA256
        other = "b" * 64

        def _fake_dist(direct_url_obj):
            dist = MagicMock()
            dist.read_text.return_value = json.dumps(direct_url_obj)
            return dist

        # Modern PEP 610 archive_info.hashes.sha256 match.
        with patch.object(
            pr.importlib.metadata,
            "distribution",
            return_value=_fake_dist({"archive_info": {"hashes": {"sha256": expected.upper()}}}),
        ):
            self.assertTrue(pr._cross_check_installed_tts_wheel_digest(expected))

        # Legacy hash with uppercase algorithm prefix match.
        with patch.object(
            pr.importlib.metadata,
            "distribution",
            return_value=_fake_dist({"archive_info": {"hash": f"SHA256={expected}"}}),
        ):
            self.assertTrue(pr._cross_check_installed_tts_wheel_digest(expected))

        # Mismatched hashes.sha256 fails closed even when legacy hash matches.
        with patch.object(
            pr.importlib.metadata,
            "distribution",
            return_value=_fake_dist({
                "archive_info": {
                    "hash": f"sha256={expected}",
                    "hashes": {"sha256": other},
                }
            }),
        ):
            with self.assertRaises(pr.ProvisionError) as mismatch_ctx:
                pr._cross_check_installed_tts_wheel_digest(expected)
            self.assertEqual(mismatch_ctx.exception.code, "tts_wheel_digest_mismatch")

        # Malformed hashes / sha256 types fail closed.
        for bad_archive in (
            {"hashes": "not-a-dict"},
            {"hashes": {"sha256": 12345}},
            {"hashes": {"sha256": "not-hex"}},
            {"hash": "no-equals-sign"},
        ):
            with self.subTest(bad_archive=bad_archive):
                with patch.object(
                    pr.importlib.metadata,
                    "distribution",
                    return_value=_fake_dist({"archive_info": bad_archive}),
                ):
                    with self.assertRaises(pr.ProvisionError) as inv_ctx:
                        pr._cross_check_installed_tts_wheel_digest(expected)
                    self.assertEqual(inv_ctx.exception.code, "tts_wheel_metadata_invalid")

    def test_verify_rejects_partial_bindings_file_missing_default_keys(self):
        partial = {
            k: "rev-1"
            for k in MODEL_BINDINGS
            if k not in ("api_endpoint", "model_version", "budget_revision")
        }
        pfile = self.root / "partial_bindings.json"
        pfile.write_text(json.dumps(partial), encoding="utf-8")
        os.chmod(pfile, 0o600)
        ok, payload = pr.verify_receipts(bindings_file=str(pfile))
        self.assertFalse(ok)
        self.assertFalse(payload["checks"]["bindings_file"])

    def test_t57_both_rejects_case_colliding_output_paths(self):
        cases_path = self.root / "cases_casefold.json"
        cases_path.write_text(json.dumps(_build_t57_cases_payload()), encoding="utf-8")
        os.chmod(cases_path, 0o600)
        with self.assertRaises(pr.ProvisionError) as ctx:
            pr.provision_t57(
                target="both",
                cases_file=str(cases_path),
                evaluation_id="casefold-check",
                human_frozen_gold=True,
                chat_out=str(self.root / "receipt.json"),
                generation_out=str(self.root / "RECEIPT.json"),
            )
        self.assertEqual(ctx.exception.code, "duplicate_t57_output_paths")

    def test_handle_rollback_failure_emits_stderr_for_base_exception(self):
        stderr_buf = io.StringIO()
        with patch.object(sys, "stderr", stderr_buf):
            pr._handle_rollback_failure(KeyboardInterrupt("SENSITIVE-INTERRUPTED"), ["chat", "generation"])
        emitted = stderr_buf.getvalue().strip()
        self.assertNotIn("SENSITIVE-INTERRUPTED", emitted)
        parsed = json.loads(emitted)
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["error"], "rollback_failed")
        self.assertEqual(parsed["exception_type"], "KeyboardInterrupt")
        self.assertTrue(parsed["rollback_failed"])
        self.assertEqual(parsed["rollback_failed_targets"], ["chat", "generation"])


if __name__ == "__main__":
    unittest.main()
