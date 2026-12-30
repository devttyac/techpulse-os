# Testing Guide — TechPulse OS

TechPulse OS runs deterministic, offline-capable Python (`unittest`) and Node.js (`node --test`) suites covering sole-admin auth/MFA, zero-secret `llm-keygate` routing, TLDR discovery and SSRF-safe acquisition, NotebookLM-style full-source Q&A grounding, Studio Voiceover stitching and atomic re-voicing, SQLite state integrity, Tailwind CSS drift, and DOM-only XSS/prompt-injection containment.

Current verified totals on `main`: **`883` Python tests** and **`136` Node.js tests** (130 in CI `tests/*.mjs` + 6 in `frontend/test/chat_notebooklm_grounding.test.js`).

## Test Environment

CI (`.github/workflows/ci.yml`) runs every Python test with dotenv disabled and keys blanked:

```bash
PYTHON_DOTENV_DISABLED=1
GEMINI_API_KEY=''
API_SECRET_KEY=''
```

Runtime targets: Python `3.11`, Node.js `24`, and `docker build`.

## Quick Run

```json quick-run
[
  {
    "id": "css-build-drift-gate",
    "label": "Tailwind CSS build and zero-drift check",
    "argv": ["sh", "-c", "npm --prefix frontend ci && npm --prefix frontend run build:css && git diff --exit-code static/styles.css"],
    "scope": "build",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "python-compileall",
    "label": "Python bytecode compilation check",
    "argv": ["python", "-m", "compileall", "-q", "src", "tests"],
    "scope": "static",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "python-unittest-discovery",
    "label": "Full Python unittest discovery suite (883 tests)",
    "argv": ["env", "PYTHON_DOTENV_DISABLED=1", "GEMINI_API_KEY=", "API_SECRET_KEY=", "PYTHONPATH=.", "python", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "python-source-integration-h01-h18",
    "label": "Cross-component source integration replay (H01-H18)",
    "argv": ["env", "PYTHON_DOTENV_DISABLED=1", "GEMINI_API_KEY=", "API_SECRET_KEY=", "PYTHONPATH=.", "python", "tests/test_source_integration_h01_h18.py"],
    "scope": "integration",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "python-prompt-injection-selftest",
    "label": "Prompt-injection runner self-test",
    "argv": ["env", "PYTHON_DOTENV_DISABLED=1", "GEMINI_API_KEY=", "API_SECRET_KEY=", "PYTHONPATH=.", "python", "tests/test_prompt_injection.py", "--self-test"],
    "scope": "security",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-suites",
    "label": "Node.js frontend contract suites (tests/test_frontend_*.mjs)",
    "argv": ["node", "--test", "tests/test_frontend_*.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-pi",
    "label": "Frontend prompt-injection and XSS containment suite",
    "argv": ["node", "--test", "tests/test_prompt_injection_frontend.mjs"],
    "scope": "security",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-pi-selftest",
    "label": "Frontend prompt-injection bridge self-test",
    "argv": ["node", "tests/test_prompt_injection_frontend.mjs", "--self-test"],
    "scope": "security",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-chat-notebooklm-grounding",
    "label": "NotebookLM full-source chat grounding tests (6 tests)",
    "argv": ["node", "--test", "frontend/test/chat_notebooklm_grounding.test.js"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "docker-build",
    "label": "Container image build check",
    "argv": ["docker", "build", "--tag", "techpulse-ci:local", "."],
    "scope": "build",
    "applicable": true,
    "requires_repo_code": true
  }
]
```

## CI Stage Breakdown

`.github/workflows/ci.yml` executes these steps in order:

1. **Frontend CSS Build & Drift Check:** `npm --prefix frontend ci`, `npm --prefix frontend run build:css`, `git diff --exit-code static/styles.css`.
2. **Python Syntax & `compileall`:** Explicit `python -m py_compile` across core modules, `src/auth/`, `src/acquisition/`, `src/curation/`, `src/generation/`, and `src/chat/`, followed by `python -m compileall -q src tests`.
3. **Unittest Discovery:** `PYTHONPATH=. python -m unittest discover -s tests -p 'test_*.py'` (`883` passing tests).
4. **45 Explicit Python Suite Runners:** Invokes standalone module checks directly across:
   - Evidence & Acquisition (`test_evidence_contracts.py`, `test_evidence_store.py`, `test_source_readiness.py`, `test_acquisition_http.py`, `test_html_extraction.py`, `test_publication.py`, `test_acquisition_types.py`, `test_pdf_acquisition.py`, `test_repository_discussion_acquisition.py`, `test_transcript_acquisition.py`, `test_tldr_discovery.py`)
   - Curation, Generation & Audio (`test_curation_eligibility.py`, `test_curation_semantic_history.py`, `test_curation_ranking_pilot.py`, `test_generation_support_validator.py`, `test_generation_briefing.py`, `test_generation_narration.py`, `test_tts_measured_audio.py`, `test_story_alignment.py`, `test_synthesizer.py`, `test_in_app_audio.py`)
   - Chat (`test_chat_retrieval_requests.py`, `test_chat_provider_adapters.py`, `test_chat_events.py`)
   - State, Auth, Security & Ops (`test_legacy_reader.py`, `test_retained_cohorts.py`, `test_state_store.py`, `test_lifecycle.py`, `test_settings.py`, `test_run_coordinator.py`, `test_operations.py`, `test_escaping.py`, `test_auth.py`, `test_auth_session_mfa.py`, `test_provider_key_envelope.py`, `test_deployment_config.py`, `test_url_provenance.py`, `test_managed_episodes.py`, `test_endpoints.py`, `test_run_provenance.py`, `test_pipeline_audit.py`, `test_publication_coordinator.py`, `test_article_export.py`, `test_empty_domains.py`, `test_source_health.py`)
5. **Frontend Node Suites:**
   - `node --test tests/test_frontend_*.mjs` (10 files: `auth_settings`, `chat`, `empty_domains`, `evidence_export`, `health`, `local_assets`, `pr2_homelab_ux`, `provenance`, `settings`, `workbench_ui_contracts`)
   - Local extra check: `node --test frontend/test/chat_notebooklm_grounding.test.js` (6 NotebookLM grounding, citation pill, modal, and live-sending UX tests)
6. **Integration Replay & Prompt-Injection Gates:**
   - `PYTHONPATH=. python tests/test_source_integration_h01_h18.py`
   - `PYTHONPATH=. python tests/test_prompt_injection.py --self-test`
   - `node --test tests/test_prompt_injection_frontend.mjs`
   - `node tests/test_prompt_injection_frontend.mjs --self-test`
7. **Container Build:** `docker build --tag techpulse-ci:<sha> .`.

## Notes on Offline vs Live Testing

- All CI checks run fully offline against deterministic fixtures and synthetic test vectors.
- `publish-ghcr.yml` reuses `ci.yml` as a blocking dependency before building multi-arch images, scanning with Trivy (`CRITICAL`/`HIGH`, `ignore-unfixed: true`), and signing with Cosign.
- Live upstream LLM, TTS, and publisher fetch checks require explicit self-hosted credentials or `llm-keygate` provisioning on a target host.
