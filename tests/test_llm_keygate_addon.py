"""Offline unit tests for the optional devttyac/llm-keygate deployment add-on."""

import base64
from dataclasses import asdict, replace
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is not in runtime requirements.txt
    yaml = None

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.chat import (  # noqa: E402
    ADAPTER_REVISIONS,
    ChatTurn,
    GroundedChatRequest,
    RetrievedPassage,
    compute_request_digest,
    evaluate_model_admission,
    plan_provider_call,
    run_provider_call,
    snapshot_chat_settings,
)
from src.chat.provider_contracts import (  # noqa: E402
    AdmissionDecision,
    AdmissionEvidence,
    ApprovalEvent,
    GateEvidence,
    ProviderPrice,
    RealArticleEvidence,
)
from src.chat.providers import compute_plan_digest  # noqa: E402
from src.evidence_contracts import (  # noqa: E402
    AcquisitionRecipe,
    CompletionCheck,
    CompletionEvidence,
    DateEvidence,
    PublicationProvenance,
    SourceBlock,
    SourceLocator,
    build_source_unit,
)
from src.provider_keys import (  # noqa: E402
    KEYGATE_CALLER_TOKEN_FILE_ENV_VAR,
    KEYGATE_ENABLED_ENV_VAR,
    KEYGATE_ENV_NAMES,
    KEYGATE_PROVIDER_URL_ENV_VARS,
    ResolvedProviderCredential,
    parse_keygate_enabled,
    read_keygate_caller_token,
    resolve_effective_provider_credential,
    validate_keygate_caller_token,
    validate_keygate_url,
)
from src.settings import (  # noqa: E402
    COMPOSE_ENV_ALLOWLIST,
    DeploymentConfigError,
    SettingsService,
    SettingsValidationError,
    run_listener_serve,
    validate_deployment_config,
    validate_listener_host,
)
import hashlib  # noqa: E402

GEMINI_KEYGATE_URL = "http://127.0.0.1:4195/v1/techpulse/gemini-stream?alt=sse"
OPENROUTER_KEYGATE_URL = "http://127.0.0.1:4195/v1/techpulse/openrouter"
OPENROUTER_MODEL = "acme/chat-model-1"
CALLER_TOKEN_A = "kg_caller_fixture_token_alpha_0123456789abcdef"
CALLER_TOKEN_B = "kg_caller_fixture_token_bravo_fedcba9876543210"
RAW_ENV_GEMINI = "AIzaSyEnvShouldNeverBeSentInKeygateMode"
MFA_KEY_HEX = "11" * 32
PROV_KEY_HEX = "22" * 32

VALID_SETTINGS = {
    "max_episodes_retained": 14,
    "cron_schedule": "0 7 * * *",
    "timezone_id": "Asia/Singapore",
    "chat_provider": "gemini",
    "chat_model": "gemini-3.6-flash",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_html_unit():
    blocks = (SourceBlock("b1", "paragraph", "PineDB uses tiered compaction.",
                          SourceLocator("html", {"selector": "p:nth-of-type(1)"})),)
    body = "PineDB uses tiered compaction."
    raw = f"<html><body>{body}</body></html>".encode("utf-8")
    date = DateEvidence("publisher_publication", "known", "2026-10-06", "meta:date", "day", "",
                        "Alder Labs", (), "")
    checks = tuple(CompletionCheck(cid, "passed", f"ref:{cid}:ok")
                   for cid in ("identity", "body_boundary", "continuation", "structure"))
    return build_source_unit(
        article_id="art-pinedb", source_kind="publisher_article", unit_scope="single_html_article",
        publication=PublicationProvenance("Alder Labs", "https://alder.example.com/pinedb", (date,)),
        acquisition=AcquisitionRecipe(
            mode="controlled_http", client="controlled-http-fixture", configuration_revision="cfg-v1",
            raw_representation_sha256=hashlib.sha256(raw).hexdigest(), decoding="utf-8",
            safe_header_evidence="content-type=text/html", extraction_policy_revision="extract-v1",
            members=()),
        completion=CompletionEvidence(
            decision_id="dec-art-pinedb", profile_revision="profile-v1", confirmed_complete=True,
            represented_body_sha256=_sha(body), declared_scope="single_html_article",
            required_member_ids=(), observed_member_ids=(), checks=checks),
        blocks=blocks,
    )


SAVED_UNIT = _make_html_unit()


def _passage() -> RetrievedPassage:
    locator = SourceLocator("html", {"selector": "p:nth-of-type(1)"})
    caveat = SourceBlock("b2", "qualification", "Benchmark excluded multi-region writes.", locator)
    return RetrievedPassage(
        passage_id="p1", article_id="art-pinedb", version_id="v1", source_kind="html",
        unit_scope="article", publisher="Alder Labs", source_url="https://alder.example.com/pinedb",
        block_id="b1", block_kind="paragraph", text="PineDB uses tiered compaction.",
        source_locator=locator, locator_summary="paragraph 1", score=1.0,
        adjacent_blocks=(), qualifying_blocks=(caveat,), whole_article_caveats=(caveat,),
    )


def _settings_payload(provider="gemini", model="gemini-3.6-flash", cred_rev="cred-kg-1",
                      source="keygate", status="configured"):
    return {
        "revision": 3,
        "registry_revision": 2,
        "config": {
            "max_episodes_retained": 14,
            "cron_schedule": "0 7 * * *",
            "timezone_id": "Asia/Singapore",
            "chat_provider": provider,
            "chat_model": model,
        },
        "selected_model_status": "approved",
        "approved_chat_available": True,
        "model_registry": [{
            "provider": provider,
            "model": model,
            "approval_status": "approved",
            "status": "approved",
            "reason": "current_reviewed_evidence",
            "current_bindings": {"price_revision": "price-rev-1"},
            "budget": {"max_calls": 1, "max_input_tokens": 20000,
                       "max_output_and_thinking_tokens": 2048, "max_usd": 0.05},
        }],
        "provider_credentials": {
            provider: {"source": source, "status": status, "credential_revision": cred_rev},
        },
    }


def _request(provider="gemini", model="gemini-3.6-flash", cred_rev="cred-kg-1") -> GroundedChatRequest:
    snapshot = snapshot_chat_settings(_settings_payload(provider, model, cred_rev))
    req = GroundedChatRequest(
        schema_version=1, request_id="req-kg-1", attempt_id="req-kg-1:attempt-1", attempt_number=1,
        client_idempotency_key="idem-kg-1", episode_id="ep-200",
        question="How does PineDB compact?", resolved_query="How does PineDB compact?",
        completed_history=(ChatTurn("t1", "ep-200", "Earlier?", "Earlier answer.", True),),
        settings_snapshot=snapshot, bound_unit_versions=(("art-pinedb", "v1"),),
        passages=(_passage(),), estimated_input_tokens=500, max_input_tokens=20000,
        max_output_and_thinking_tokens=2048, max_calls=1, max_usd=0.05, status="ready",
        dispatch_allowed=True, blocking_reason="", preserved_question="How does PineDB compact?",
    )
    return replace(req, request_digest=compute_request_digest(req))


def _approved_openrouter_decision() -> AdmissionDecision:
    bindings = {
        "api_endpoint": "api/v1/chat/completions",
        "model_version": "chat-model-1-2026-12",
        "price_revision": "price-rev-1",
        "capability_revision": "capability-rev-1",
        "adapter_revision": ADAPTER_REVISIONS["openrouter"],
        "budget_revision": "openrouter-usd-0.05-20000-2048-one-call",
        "grounding_revision": "grounding-rev-1",
        "citation_revision": "citation-rev-1",
        "pi_revision": "pi-rev-1",
        "real_article_revision": "real-article-rev-1",
    }
    def gate(name: str) -> GateEvidence:
        return GateEvidence("PASS", _sha(name), f"tp44:{name}:2026-12-22")
    evidence = AdmissionEvidence(
        provider="openrouter", model=OPENROUTER_MODEL, model_version=bindings["model_version"],
        api_endpoint=bindings["api_endpoint"], approval_ref="tp44-approval-openrouter",
        approval_event=ApprovalEvent("TP44", "PASS", 3, "tp44-approval-openrouter", _sha("report")),
        reviewed_settings_revision=3, reviewed_bindings=dict(bindings),
        real_article=RealArticleEvidence(
            evidence_kind="real_saved_complete_article", article_id=SAVED_UNIT.article_id,
            version_id=SAVED_UNIT.version_id, source_kind=SAVED_UNIT.source_kind,
            unit_scope=SAVED_UNIT.unit_scope, content_sha256=SAVED_UNIT.normalized_sha256,
            coverage_manifest_sha256=SAVED_UNIT.completion.represented_body_sha256,
            complete_body=True, verdict="PASS",
            artifact_sha256=_sha("real-article"), reference="tp44:real-article:2026-12-22",
        ),
        price=gate("price"), capability=gate("capability"), adapter=gate("adapter"),
        budget=gate("budget"), grounding=gate("grounding"), citation=gate("citation"),
        pi=gate("pi"), insufficiency=gate("insufficiency"),
        evaluation_reference="tp44:evaluation:2026-12-22",
    )
    decision = evaluate_model_admission(evidence, bindings, saved_unit=SAVED_UNIT)
    assert decision.approved, decision.reasons
    return decision


def _sse(*chunks, done=False) -> bytes:
    body = "".join(f"data: {json.dumps(c)}\r\n\r\n" for c in chunks)
    if done:
        body += "data: [DONE]\r\n\r\n"
    return body.encode("utf-8")


def _gemini_sse() -> bytes:
    return _sse(
        {"candidates": [{"content": {"role": "model", "parts": [{"text": "PineDB compacts [p1]."}]},
                         "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 20, "thoughtsTokenCount": 10},
         "modelVersion": "gemini-3.6-flash"},
    )


def _openrouter_sse() -> bytes:
    return _sse(
        {"id": "g1", "model": OPENROUTER_MODEL, "choices": [{"delta": {"content": "PineDB compacts [p1]."}}]},
        {"id": "g1", "model": OPENROUTER_MODEL, "choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"id": "g1", "model": OPENROUTER_MODEL, "choices": [],
         "usage": {"prompt_tokens": 500, "completion_tokens": 30,
                   "completion_tokens_details": {"reasoning_tokens": 10}}},
        done=True,
    )


class KeygateValidationTests(unittest.TestCase):
    def test_parse_keygate_enabled_strict(self):
        for off in ("", "0", "false", "FALSE", " false "):
            self.assertFalse(parse_keygate_enabled({KEYGATE_ENABLED_ENV_VAR: off}))
        for on in ("1", "true", "TRUE", " true "):
            self.assertTrue(parse_keygate_enabled({KEYGATE_ENABLED_ENV_VAR: on}))
        self.assertFalse(parse_keygate_enabled({}))
        for bad in ("yes", "no", "maybe", "2", "1;id", 1):
            with self.assertRaises(ValueError, msg=f"accepted {bad!r}"):
                parse_keygate_enabled({KEYGATE_ENABLED_ENV_VAR: bad})

    def test_validate_keygate_url_loopback_only_and_ssrf_guards(self):
        for good_g in (
            "http://127.0.0.1:4195/v1/techpulse/gemini-stream?alt=sse",
            "http://127.0.0.1:4195/v1/gemini",
            "http://127.0.0.1:4195/v1/techpulse/gemini-3.6-flash",
            "http://127.0.0.1:4195/v1/techpulse/gemini-2.5-flash",
            "http://127.0.0.1:4195/v1/techpulse/gemini-interactions",
            "http://127.0.0.1:1024/v1/gemini?alt=sse",
            "http://127.0.0.1:65535/v1/models/gemini-3.6-flash:streamGenerateContent?alt=sse",
        ):
            self.assertEqual(validate_keygate_url(good_g, provider="gemini"), good_g)

        for good_or in (
            "http://127.0.0.1:4195/v1/techpulse/openrouter",
            "http://127.0.0.1:8088/v1/openrouter",
        ):
            self.assertEqual(validate_keygate_url(good_or, provider="openrouter"), good_or)

        bad_urls = (
            "",
            "   ",
            "https://127.0.0.1:4195/v1/gemini?alt=sse",
            "HTTP://127.0.0.1:4195/v1/gemini?alt=sse",
            "http://localhost:4195/v1/techpulse/gemini-stream?alt=sse",
            "http://LOCALHOST:4195/v1/gemini?alt=sse",
            "http://evil.example.com:4195/v1/gemini?alt=sse",
            "http://10.0.0.1:4195/v1/gemini?alt=sse",
            "http://172.17.0.1:4195/v1/gemini?alt=sse",
            "http://192.168.1.1:4195/v1/gemini?alt=sse",
            "http://127.0.0.1.evil.com:4195/v1/gemini?alt=sse",
            "http://[::1]:4195/v1/gemini?alt=sse",
            "http://[::1/",
            "http://127.0.0.1/v1/gemini?alt=sse",
            "http://127.0.0.1:80/v1/gemini?alt=sse",
            "http://127.0.0.1:1023/v1/gemini?alt=sse",
            "http://127.0.0.1:65536/v1/gemini?alt=sse",
            "http://127.0.0.1:04195/v1/gemini?alt=sse",
            "http://user:pass@127.0.0.1:4195/v1/gemini?alt=sse",
            "http://127.0.0.1:4195/v1/gemini?alt=sse#frag",
            "http://127.0.0.1:4195/health",
            "http://127.0.0.1:4195/v1/?alt=sse",
            "http://127.0.0.1:4195/v1/../health?alt=sse",
            "http://127.0.0.1:4195/v1/./gemini?alt=sse",
            "http://127.0.0.1:4195/v1/%2e%2e/health?alt=sse",
            "http://127.0.0.1:4195/v1//gemini?alt=sse",
            "http://127.0.0.1:4195/v1/gemini\\path?alt=sse",
            "http://127.0.0.1:4195/v1/gemini?alt=sse\n",
            " http://127.0.0.1:4195/v1/gemini?alt=sse",
            "http://127.0.0.1:4195/v1/gemini?key=leak",
            "http://127.0.0.1:4195/v1/gemini?alt=json",
            "http://127.0.0.1:4195/v1/gemini?alt=sse&extra=1",
        )
        for bad in bad_urls:
            with self.assertRaises(ValueError, msg=f"gemini accepted {bad!r}") as ctx:
                validate_keygate_url(bad, provider="gemini")
            self.assertEqual(str(ctx.exception), "invalid_keygate_url")
        with self.assertRaises(ValueError):
            validate_keygate_url("http://localhost:8088/v1/openrouter", provider="openrouter")
        with self.assertRaises(ValueError):
            validate_keygate_url(GEMINI_KEYGATE_URL, provider="openrouter")
        with self.assertRaises(ValueError):
            validate_keygate_url(OPENROUTER_KEYGATE_URL, provider="unknown")

    def test_read_keygate_caller_token_safety_checks(self):
        with tempfile.TemporaryDirectory(prefix="tp-kg-tok-") as tmp:
            root = Path(tmp)
            tok_file = root / "techpulse.token"
            tok_file.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
            os.chmod(tok_file, 0o400)
            self.assertEqual(read_keygate_caller_token(str(tok_file)), CALLER_TOKEN_A)

            tok_crlf = root / "crlf.token"
            tok_crlf.write_bytes((CALLER_TOKEN_A + "\r\n").encode("ascii"))
            os.chmod(tok_crlf, 0o440)
            self.assertEqual(read_keygate_caller_token(str(tok_crlf)), CALLER_TOKEN_A)

            # Double trailing newline must be rejected (strip at most one LF/CRLF).
            tok_double_nl = root / "double_nl.token"
            tok_double_nl.write_text(CALLER_TOKEN_A + "\n\n", encoding="ascii")
            os.chmod(tok_double_nl, 0o400)
            with self.assertRaises(ValueError):
                read_keygate_caller_token(str(tok_double_nl))

            # Insecure permissions (world-readable / group-writable) rejected.
            tok_world = root / "world.token"
            tok_world.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
            os.chmod(tok_world, 0o644)
            with self.assertRaises(ValueError) as ctx_w:
                read_keygate_caller_token(str(tok_world))
            self.assertEqual(str(ctx_w.exception), "keygate_caller_token_insecure_perms")

            tok_gwrite = root / "gwrite.token"
            tok_gwrite.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
            os.chmod(tok_gwrite, 0o660)
            with self.assertRaises(ValueError) as ctx_g:
                read_keygate_caller_token(str(tok_gwrite))
            self.assertEqual(str(ctx_g.exception), "keygate_caller_token_insecure_perms")

            # Symlinked file and symlinked parent directory rejected.
            symlink = root / "link.token"
            symlink.symlink_to(tok_file)
            with self.assertRaises(ValueError):
                read_keygate_caller_token(str(symlink))

            real_dir = root / "real_dir"
            real_dir.mkdir()
            nested_tok = real_dir / "nested.token"
            nested_tok.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
            os.chmod(nested_tok, 0o400)
            dir_link = root / "dir_link"
            dir_link.symlink_to(real_dir)
            with self.assertRaises(ValueError):
                read_keygate_caller_token(str(dir_link / "nested.token"))

            short_file = root / "short.token"
            short_file.write_text("too-short", encoding="ascii")
            os.chmod(short_file, 0o400)
            with self.assertRaises(ValueError):
                read_keygate_caller_token(str(short_file))

            space_file = root / "space.token"
            space_file.write_text(CALLER_TOKEN_A + " extra", encoding="ascii")
            os.chmod(space_file, 0o400)
            with self.assertRaises(ValueError):
                read_keygate_caller_token(str(space_file))

            non_ascii = root / "nonascii.token"
            non_ascii.write_bytes((CALLER_TOKEN_A + "\x80").encode("latin-1"))
            os.chmod(non_ascii, 0o400)
            with self.assertRaises(ValueError):
                read_keygate_caller_token(str(non_ascii))

            oversized = root / "big.token"
            oversized.write_text("a" * 4097, encoding="ascii")
            os.chmod(oversized, 0o400)
            with self.assertRaises(ValueError):
                read_keygate_caller_token(str(oversized))

            for bad_path in ("", "relative.token", "//abs/path", str(root / ".." / "x"), str(root), str(root / "missing.token")):
                with self.assertRaises(ValueError, msg=f"accepted {bad_path!r}"):
                    read_keygate_caller_token(bad_path)

            with self.assertRaises(ValueError):
                validate_keygate_caller_token("short")


class KeygateResolutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tp-kg-res-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.svc = SettingsService(self.root)
        self.svc.save(VALID_SETTINGS, expected_revision=0, initialization="fresh")
        self.base_keys = {
            "TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY": PROV_KEY_HEX,
            "TECHPULSE_MFA_ENCRYPTION_KEY": MFA_KEY_HEX,
        }

    def test_disabled_keeps_existing_behavior_unchanged(self):
        env = {**self.base_keys, "GEMINI_API_KEY": RAW_ENV_GEMINI}
        cred = resolve_effective_provider_credential(self.root, "gemini", environ=env)
        self.assertEqual(cred.source, "environment")
        self.assertEqual(cred.api_key, RAW_ENV_GEMINI)
        self.assertIsNone(cred.endpoint_override)
        self.assertIsNone(cred.caller_token)

    def test_keygate_enabled_resolves_keyless_and_redacts_caller_token(self):
        tok_a = self.root / "tok_a.token"
        tok_b = self.root / "tok_b.token"
        tok_a.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
        tok_b.write_text(CALLER_TOKEN_B + "\n", encoding="ascii")
        os.chmod(tok_a, 0o400)
        os.chmod(tok_b, 0o400)

        env_a = {
            **self.base_keys,
            KEYGATE_ENABLED_ENV_VAR: "1",
            KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
            KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok_a),
        }
        cred_a = resolve_effective_provider_credential(self.root, "gemini", environ=env_a)
        self.assertTrue(cred_a.available)
        self.assertEqual(cred_a.source, "keygate")
        self.assertEqual(cred_a.status, "configured")
        self.assertIsNone(cred_a.api_key)
        self.assertEqual(cred_a.endpoint_override, GEMINI_KEYGATE_URL)
        self.assertEqual(cred_a.caller_token, CALLER_TOKEN_A)
        self.assertNotIn(CALLER_TOKEN_A, repr(cred_a))
        self.assertNotIn(CALLER_TOKEN_A, cred_a.credential_revision)

        # Rotating caller token updates credential_revision deterministically.
        env_b = {**env_a, KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok_b)}
        cred_b = resolve_effective_provider_credential(self.root, "gemini", environ=env_b)
        self.assertNotEqual(cred_a.credential_revision, cred_b.credential_revision)

        # Settings presentation exposes non-secret status only and snapshots cleanly.
        settings_view = self.svc.read(environ=env_a)
        g_view = settings_view["provider_credentials"]["gemini"]
        self.assertEqual(g_view["source"], "keygate")
        self.assertEqual(g_view["status"], "configured")
        self.assertNotIn(CALLER_TOKEN_A, json.dumps(settings_view))
        self.assertNotIn("caller_token", g_view)
        snap = snapshot_chat_settings(settings_view)
        self.assertEqual(snap.credential_source, "keygate")
        self.assertEqual(snap.credential_status, "configured")

        # OpenRouter URL unset falls through to unconfigured.
        or_cred = resolve_effective_provider_credential(self.root, "openrouter", environ=env_a)
        self.assertEqual(or_cred.source, "unconfigured")
        self.assertFalse(or_cred.available)

    def test_invalid_flag_url_or_token_fails_closed_without_env_fallback(self):
        tok = self.root / "valid.token"
        tok.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
        os.chmod(tok, 0o400)
        cases = (
            ("invalid_keygate_flag", {
                KEYGATE_ENABLED_ENV_VAR: "yes",
                KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
                KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok),
            }),
            ("invalid_keygate_url", {
                KEYGATE_ENABLED_ENV_VAR: "1",
                KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: "https://evil.example.com/v1/gemini",
                KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok),
            }),
            ("invalid_keygate_url", {
                KEYGATE_ENABLED_ENV_VAR: "1",
                KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: "   ",
                KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok),
            }),
            ("keygate_url_missing", {
                KEYGATE_ENABLED_ENV_VAR: "1",
                KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok),
            }),
            ("keygate_caller_token_required", {
                KEYGATE_ENABLED_ENV_VAR: "1",
                KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
            }),
            ("keygate_caller_token_required", {
                KEYGATE_ENABLED_ENV_VAR: "1",
                KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
                KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: "   ",
            }),
            ("keygate_caller_token_unreadable", {
                KEYGATE_ENABLED_ENV_VAR: "1",
                KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
                KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(self.root / "missing.token"),
            }),
            ("raw_key_forbidden_in_keygate_mode", {
                KEYGATE_ENABLED_ENV_VAR: "1",
                KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
                KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok),
            }),
        )
        for expected_reason, extra in cases:
            with self.subTest(expected_reason=expected_reason, extra=extra):
                env = {**self.base_keys, "GEMINI_API_KEY": RAW_ENV_GEMINI, **extra}
                cred = resolve_effective_provider_credential(self.root, "gemini", environ=env)
                self.assertFalse(cred.available)
                self.assertEqual(cred.source, "keygate")
                self.assertEqual(cred.status, "unreadable")
                self.assertEqual(cred.reason, expected_reason)
                self.assertIsNone(cred.api_key)
                self.assertIsNone(cred.caller_token)
                presented = self.svc.read(environ=env)["provider_credentials"]["gemini"]
                self.assertEqual(presented["source"], "keygate")
                self.assertEqual(presented["status"], "unreadable")

    def test_never_overrides_disabled_or_managed_rows_but_overrides_environment_row(self):
        tok = self.root / "override.token"
        tok.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
        os.chmod(tok, 0o400)
        kg_env = {
            **self.base_keys,
            KEYGATE_ENABLED_ENV_VAR: "1",
            KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
            KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok),
        }
        # 1. managed row takes precedence.
        self.svc.set_managed_provider_key("gemini", "managed-secret-wins", environ=kg_env)
        cred_m = resolve_effective_provider_credential(self.root, "gemini", environ=kg_env)
        self.assertEqual(cred_m.source, "managed")
        self.assertEqual(cred_m.api_key, "managed-secret-wins")

        # 2. disabled tombstone takes precedence.
        self.svc.remove_provider_key("gemini", environ=kg_env)
        cred_d = resolve_effective_provider_credential(self.root, "gemini", environ=kg_env)
        self.assertEqual(cred_d.source, "disabled")
        self.assertFalse(cred_d.available)

        # 3. explicit environment row allows keygate override when enabled.
        self.svc.select_environment_provider_source("gemini", environ=kg_env)
        cred_kg = resolve_effective_provider_credential(self.root, "gemini", environ=kg_env)
        self.assertEqual(cred_kg.source, "keygate")
        self.assertTrue(cred_kg.available)
        self.assertIsNone(cred_kg.api_key)
        self.assertEqual(cred_kg.endpoint_override, GEMINI_KEYGATE_URL)

    def test_cr001_switch_back_to_keygate_with_blank_raw_api_key(self):
        tok = self.root / "switchback.token"
        tok.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
        os.chmod(tok, 0o400)
        kg_blank_env = {
            **self.base_keys,
            "GEMINI_API_KEY": "",
            KEYGATE_ENABLED_ENV_VAR: "1",
            KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
            KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok),
        }
        self.svc.remove_provider_key("gemini", environ=kg_blank_env)
        res = self.svc.select_environment_provider_source("gemini", environ=kg_blank_env)
        self.assertEqual(res["credential"]["source"], "keygate")
        self.assertEqual(res["credential"]["status"], "configured")
        cred = resolve_effective_provider_credential(self.root, "gemini", environ=kg_blank_env)
        self.assertTrue(cred.available)
        self.assertEqual(cred.source, "keygate")
        self.assertIsNone(cred.api_key)

        # Unreadable keygate config still rejects switching back.
        bad_kg_env = {
            **kg_blank_env,
            KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: "https://evil.example.com/v1/gemini?alt=sse",
        }
        with self.assertRaises(SettingsValidationError):
            self.svc.select_environment_provider_source("gemini", environ=bad_kg_env)

        # Missing caller token file also rejects switching back.
        no_tok_env = {**kg_blank_env}
        no_tok_env.pop(KEYGATE_CALLER_TOKEN_FILE_ENV_VAR)
        with self.assertRaises(SettingsValidationError):
            self.svc.select_environment_provider_source("gemini", environ=no_tok_env)


class KeygateAdapterTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for target in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo"):
            guard = patch(target, side_effect=AssertionError(f"Unexpected network access: {target}"))
            guard.start()
            self.addCleanup(guard.stop)
        self.requests: list[httpx.Request] = []
        self.log_lines: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: self.log_lines.append(record.getMessage())
        logging.getLogger("techpulse").addHandler(handler)
        self.addCleanup(logging.getLogger("techpulse").removeHandler, handler)

    def _transport(self, content: bytes):
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)
        return httpx.MockTransport(handler)

    def _kg_cred(self, provider="gemini", endpoint=GEMINI_KEYGATE_URL, caller_token=None, rev="cred-kg-1",
                 api_key=None):
        return ResolvedProviderCredential(
            provider=provider, source="keygate", status="configured", available=True,
            credential_revision=rev, key_version=None, reason=None, api_key=api_key,
            endpoint_override=endpoint, caller_token=caller_token,
        )

    async def test_gemini_keygate_requires_caller_token_and_sends_bearer(self):
        price = ProviderPrice("price-rev-1", "0.30", "2.50", True)
        # Missing caller token fails closed (never sends unauthenticated keygate requests).
        cred_no_tok = self._kg_cred(caller_token=None)
        plan_no_tok = plan_provider_call(_request(), cred_no_tok, price)
        self.assertFalse(plan_no_tok.allowed)
        self.assertEqual(plan_no_tok.refusal_reason, "credential_caller_token_required")

        # With caller Bearer token
        cred_tok = self._kg_cred(caller_token=CALLER_TOKEN_A)
        plan_tok = plan_provider_call(_request(), cred_tok, price)
        self.assertTrue(plan_tok.allowed, plan_tok.refusal_reason)
        self.assertEqual(plan_tok.endpoint, GEMINI_KEYGATE_URL)
        res_tok = await run_provider_call(plan_tok, cred_tok, transport=self._transport(_gemini_sse()))
        self.assertEqual(res_tok.outcome, "complete")
        req_tok = self.requests[-1]
        self.assertEqual(str(req_tok.url), GEMINI_KEYGATE_URL)
        self.assertNotIn("x-goog-api-key", req_tok.headers)
        self.assertEqual(req_tok.headers["authorization"], f"Bearer {CALLER_TOKEN_A}")
        blob = "\n".join([repr(plan_tok), json.dumps(asdict(plan_tok)), repr(res_tok), *self.log_lines])
        self.assertNotIn(CALLER_TOKEN_A, blob)

    async def test_openrouter_keygate_requires_caller_token_and_sends_bearer(self):
        price = ProviderPrice("price-rev-1", "0.30", "2.50", True)
        admission = _approved_openrouter_decision()

        cred_no_tok = self._kg_cred(provider="openrouter", endpoint=OPENROUTER_KEYGATE_URL, caller_token=None)
        plan_no_tok = plan_provider_call(_request("openrouter", OPENROUTER_MODEL), cred_no_tok, price, admission=admission)
        self.assertFalse(plan_no_tok.allowed)
        self.assertEqual(plan_no_tok.refusal_reason, "credential_caller_token_required")

        cred_tok = self._kg_cred(provider="openrouter", endpoint=OPENROUTER_KEYGATE_URL, caller_token=CALLER_TOKEN_B)
        plan_tok = plan_provider_call(_request("openrouter", OPENROUTER_MODEL), cred_tok, price, admission=admission)
        self.assertTrue(plan_tok.allowed, plan_tok.refusal_reason)
        self.assertEqual(plan_tok.endpoint, OPENROUTER_KEYGATE_URL)
        res_tok = await run_provider_call(plan_tok, cred_tok, transport=self._transport(_openrouter_sse()))
        self.assertEqual(res_tok.outcome, "complete")
        self.assertEqual(str(self.requests[-1].url), OPENROUTER_KEYGATE_URL)
        self.assertEqual(self.requests[-1].headers["authorization"], f"Bearer {CALLER_TOKEN_B}")

    async def test_keygate_ssrf_tamper_and_credential_refusals(self):
        price = ProviderPrice("price-rev-1", "0.30", "2.50", True)
        req = _request()

        # Keygate with raw api_key set refused at preflight.
        self.assertEqual(
            plan_provider_call(req, self._kg_cred(api_key=RAW_ENV_GEMINI, caller_token=CALLER_TOKEN_A), price).refusal_reason,
            "credential_key_forbidden_for_keygate",
        )
        # Keygate with non-loopback endpoint refused at preflight.
        self.assertEqual(
            plan_provider_call(req, self._kg_cred(endpoint="https://evil.example.com/v1/steal", caller_token=CALLER_TOKEN_A), price).refusal_reason,
            "credential_endpoint_invalid",
        )
        # Keygate with missing caller_token refused at preflight.
        self.assertEqual(
            plan_provider_call(req, self._kg_cred(caller_token=None), price).refusal_reason,
            "credential_caller_token_required",
        )
        # Keygate with malformed caller_token refused at preflight.
        self.assertEqual(
            plan_provider_call(req, self._kg_cred(caller_token="too-short"), price).refusal_reason,
            "credential_caller_token_invalid",
        )

        # Tampered plan endpoint (even with recomputed digest) refused at dispatch.
        good_cred = self._kg_cred(caller_token=CALLER_TOKEN_A)
        plan = plan_provider_call(req, good_cred, price)
        forged = replace(plan, endpoint="http://127.0.0.1:4195/v1/other")
        forged = replace(forged, plan_digest=compute_plan_digest(forged))
        refused = await run_provider_call(forged, good_cred, transport=self._transport(_gemini_sse()))
        self.assertEqual((refused.outcome, refused.http_calls), ("preflight_refused", 0))

        # Credential revision mismatch refused at dispatch.
        stale_cred = self._kg_cred(rev="cred-kg-2", caller_token=CALLER_TOKEN_A)
        refused_rev = await run_provider_call(plan, stale_cred, transport=self._transport(_gemini_sse()))
        self.assertEqual((refused_rev.outcome, refused_rev.http_calls), ("preflight_refused", 0))

        # Caller token dropped between plan and dispatch refused at dispatch.
        dropped_tok = self._kg_cred(caller_token=None)
        refused_tok = await run_provider_call(plan, dropped_tok, transport=self._transport(_gemini_sse()))
        self.assertEqual((refused_tok.outcome, refused_tok.http_calls), ("preflight_refused", 0))
        self.assertEqual(self.requests, [])


class KeygateDeploymentArtifactsTests(unittest.TestCase):
    def _load_compose_yaml(self, text: str):
        if yaml is not None:
            class _ComposeLoader(yaml.SafeLoader):
                pass
            _ComposeLoader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node))
            return yaml.load(text, Loader=_ComposeLoader)
        # Pure-stdlib parser fallback for docker-compose.keygate.yml when PyYAML is absent.
        env_list: list[str] = []
        vol_list: list[str] = []
        net_mode = ""
        ports_val: list[str] = []
        section = ""
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("network_mode:"):
                net_mode = line.split(":", 1)[1].strip()
            elif line.startswith("ports:"):
                ports_val = []
            elif line == "environment:":
                section = "env"
            elif line == "volumes:":
                section = "vol"
            elif line.startswith("- ") and section == "env":
                env_list.append(line[2:].strip())
            elif line.startswith("- ") and section == "vol":
                vol_list.append(line[2:].strip())
        return {
            "services": {
                "techpulse-os": {
                    "network_mode": net_mode,
                    "ports": ports_val,
                    "environment": env_list,
                    "volumes": vol_list,
                }
            }
        }

    def test_listen_host_and_preflight_keygate_validation(self):
        self.assertEqual(validate_listener_host(None), "0.0.0.0")
        self.assertEqual(validate_listener_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(validate_listener_host("0.0.0.0"), "0.0.0.0")
        for bad_host in ("localhost", "192.168.1.1", "0.0.0.0;id", " 127.0.0.1"):
            with self.assertRaises(DeploymentConfigError, msg=f"accepted {bad_host!r}"):
                validate_listener_host(bad_host)

        captured = []
        run_listener_serve(
            {"TECHPULSE_LISTEN_HOST": "127.0.0.1", "TECHPULSE_LISTEN_PORT": "8123"},
            runner=lambda target, **kw: captured.append((target, kw)),
        )
        self.assertEqual(captured, [("src.main:app", {"host": "127.0.0.1", "port": 8123, "workers": 1})])

        with tempfile.TemporaryDirectory(prefix="tp-kg-pf-") as tmp:
            tok = Path(tmp) / "techpulse.token"
            tok.write_text(CALLER_TOKEN_A + "\n", encoding="ascii")
            os.chmod(tok, 0o400)
            base_env = {
                "HOST_URL": "https://app.example.test",
                "PORT": "8000",
                "TECHPULSE_LISTEN_PORT": "8000",
                "TECHPULSE_LISTEN_HOST": "127.0.0.1",
                "API_SECRET_KEY": "distinct-api-secret-fixture-value-001",
                KEYGATE_ENABLED_ENV_VAR: "1",
                KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: GEMINI_KEYGATE_URL,
                KEYGATE_PROVIDER_URL_ENV_VARS["openrouter"]: OPENROUTER_KEYGATE_URL,
                KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(tok),
            }
            cfg = validate_deployment_config(base_env)
            self.assertIn("TECHPULSE_LISTEN_HOST", cfg.env_allowlist)

            for bad_patch in (
                {"TECHPULSE_LISTEN_HOST": "localhost"},
                {KEYGATE_ENABLED_ENV_VAR: "maybe"},
                {KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: "http://localhost:4195/v1/gemini?alt=sse"},
                {KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: ""},
                {KEYGATE_CALLER_TOKEN_FILE_ENV_VAR: str(Path(tmp) / "missing.token")},
                {"API_SECRET_KEY": CALLER_TOKEN_A},
                {"GEMINI_API_KEY": CALLER_TOKEN_A},
                {"OPENROUTER_API_KEY": CALLER_TOKEN_A},
                {KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]: "", "GEMINI_API_KEY": RAW_ENV_GEMINI},
            ):
                with self.assertRaises(DeploymentConfigError, msg=f"accepted {bad_patch!r}") as ctx:
                    validate_deployment_config({**base_env, **bad_patch})
                if bad_patch.get("GEMINI_API_KEY") == CALLER_TOKEN_A or bad_patch.get("OPENROUTER_API_KEY") == CALLER_TOKEN_A:
                    self.assertEqual(ctx.exception.reason, "key_separation_violation")
                elif bad_patch.get(KEYGATE_PROVIDER_URL_ENV_VARS["gemini"]) == "":
                    self.assertEqual(ctx.exception.reason, "keygate_url_missing")
                elif bad_patch.get(KEYGATE_CALLER_TOKEN_FILE_ENV_VAR) == "":
                    self.assertEqual(ctx.exception.reason, "keygate_caller_token_required")

            for raw_env_name, raw_env_val in (
                ("GEMINI_API_KEY", RAW_ENV_GEMINI),
                ("OPENROUTER_API_KEY", "sk-or-v1-should-be-blocked-in-keygate-mode"),
            ):
                with self.assertRaises(DeploymentConfigError, msg=f"accepted raw {raw_env_name}") as raw_ctx:
                    validate_deployment_config({**base_env, raw_env_name: raw_env_val})
                self.assertEqual(raw_ctx.exception.reason, "raw_key_forbidden_in_keygate_mode")

    def test_compose_allowlist_and_static_artifacts(self):
        for name in (
            "TECHPULSE_LISTEN_HOST",
            "TECHPULSE_LISTEN_PORT",
            "TECHPULSE_STUDIO_VOICEOVER",
            "TECHPULSE_MFA_ENCRYPTION_KEY_FILE",
            "TECHPULSE_BOOTSTRAP_TOKEN_FILE",
            "TECHPULSE_AUTH_SECURITY_ACCEPTED",
            *KEYGATE_ENV_NAMES,
        ):
            self.assertIn(name, COMPOSE_ENV_ALLOWLIST)

        preset = json.loads((REPO_ROOT / "deploy" / "llm-keygate" / "routes.techpulse.json").read_text(encoding="utf-8"))
        self.assertEqual(preset["port"], 4195)
        self.assertEqual(
            set(preset["routes"].keys()),
            {
                "techpulse-gemini-stream",
                "techpulse-gemini-3-6-flash",
                "techpulse-gemini-2-5-flash",
                "techpulse-gemini-2-5-pro",
                "techpulse-gemini-interactions",
                "techpulse-openrouter",
                "techpulse-openrouter-generate",
            },
        )
        for route_id, route_cfg in preset["routes"].items():
            self.assertEqual(route_cfg["caller_token_file"], "techpulse.token", route_id)
        self.assertEqual(preset["routes"]["techpulse-gemini-stream"]["key_id"], "gemini")
        self.assertTrue(preset["routes"]["techpulse-gemini-stream"]["stream"])
        self.assertEqual(preset["routes"]["techpulse-gemini-stream"]["allowed_query_params"], {"alt": ["sse"]})
        self.assertFalse(preset["routes"]["techpulse-gemini-2-5-flash"]["stream"])
        self.assertFalse(preset["routes"]["techpulse-gemini-interactions"]["stream"])
        self.assertEqual(preset["routes"]["techpulse-gemini-interactions"]["upstream_path"], "/v1beta/interactions")
        self.assertEqual(preset["routes"]["techpulse-openrouter"]["key_id"], "openrouter")
        self.assertTrue(preset["routes"]["techpulse-openrouter"]["stream"])
        self.assertFalse(preset["routes"]["techpulse-openrouter-generate"]["stream"])
        self.assertEqual(preset["routes"]["techpulse-openrouter"]["allowed_query_params"], {})

        override_text = (REPO_ROOT / "docker-compose.keygate.yml").read_text(encoding="utf-8")
        self.assertIn("ports: !reset []", override_text)
        override = self._load_compose_yaml(override_text)
        svc = override["services"]["techpulse-os"]
        self.assertEqual(svc["network_mode"], "host")
        self.assertEqual(svc["ports"], [])
        self.assertIn("TECHPULSE_LISTEN_HOST=${TECHPULSE_LISTEN_HOST:-127.0.0.1}", svc["environment"])
        self.assertIn("TECHPULSE_LISTEN_PORT=${TECHPULSE_LISTEN_PORT:-8088}", svc["environment"])
        self.assertIn(
            "TECHPULSE_KEYGATE_CALLER_TOKEN_FILE=${TECHPULSE_KEYGATE_CALLER_TOKEN_FILE-/run/secrets/techpulse.token}",
            svc["environment"],
        )
        self.assertEqual(
            svc["volumes"],
            ["${TECHPULSE_KEYGATE_CALLER_TOKEN_HOST_PATH:-/etc/llm-keygate/callers/techpulse.token}:/run/secrets/techpulse.token:ro"],
        )
        self.assertIn("GEMINI_API_KEY=", svc["environment"])
        self.assertIn("OPENROUTER_API_KEY=", svc["environment"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
