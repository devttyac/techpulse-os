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
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
