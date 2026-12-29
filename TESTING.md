# Testing Guide — TechPulse OS

TechPulse OS ships deterministic, offline-capable Python (`unittest`) and Node.js (`node --test`) suites covering sole-admin authentication, zero-secret `llm-keygate` routing, TLDR discovery and homelab article acquisition, grounded briefings and Practice Cards, Studio Voiceover and background re-voicing, SQLite state integrity, and Editorial Workbench UI contracts.

## Test Pyramid Overview

- **Python Unit & Integration Suites (`tests/test_*.py`):** FastAPI ASGI contract tests (`httpx.ASGITransport`), `StateStore` and `AdminAuthService` SQLite transactional invariants, `llm-keygate` SSRF/token/custody checks (`tests/fixtures/lane_a_keygate/*.json`), TLDR-to-fetcher candidate handoff, Studio Voiceover script/TTS routing, background `v1 -> v2` atomic audio swap, and prompt-injection regression self-tests.
- **Frontend & UI Contract Suites (`tests/test_*.mjs`):** Zero-dependency Node.js test runner (`node --test`) suites validating Editorial Broadcast Workbench layout/accessibility/token contracts, keygate-managed Settings UX, Dockge-style first-user claim modal behavior, `[DEMO]` seed shelf controls, background re-voicing hot-swap, and XSS/prompt-injection DOM sanitization.

## Quick Run

```json quick-run
[
  {
    "id": "python-unittest-suite",
    "label": "Python unit and integration test suite",
    "argv": ["python3", "-m", "unittest", "discover", "tests"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-workbench-ui-contracts",
    "label": "Editorial Broadcast Workbench UI contract tests",
    "argv": ["node", "--test", "tests/test_frontend_workbench_ui_contracts.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-auth-settings",
    "label": "Frontend auth and Settings contract tests",
    "argv": ["node", "--test", "tests/test_frontend_auth_settings.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-pr2-homelab-ux",
    "label": "Frontend homelab UX contract tests",
    "argv": ["node", "--test", "tests/test_frontend_pr2_homelab_ux.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-chat",
    "label": "Frontend Producer AI chat contract tests",
    "argv": ["node", "--test", "tests/test_frontend_chat.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-health",
    "label": "Frontend pipeline health and funnel telemetry tests",
    "argv": ["node", "--test", "tests/test_frontend_health.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-evidence-export",
    "label": "Frontend passage evidence and ZIP export tests",
    "argv": ["node", "--test", "tests/test_frontend_evidence_export.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-empty-domains",
    "label": "Frontend domain availability tests",
    "argv": ["node", "--test", "tests/test_frontend_empty_domains.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-local-assets",
    "label": "Frontend self-hosted local asset hygiene tests",
    "argv": ["node", "--test", "tests/test_frontend_local_assets.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-provenance",
    "label": "Frontend generation provenance tests",
    "argv": ["node", "--test", "tests/test_frontend_provenance.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-settings",
    "label": "Frontend Settings revision and timezone tests",
    "argv": ["node", "--test", "tests/test_frontend_settings.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  },
  {
    "id": "node-frontend-pi",
    "label": "Frontend prompt-injection and XSS containment tests",
    "argv": ["node", "--test", "tests/test_prompt_injection_frontend.mjs"],
    "scope": "unit",
    "applicable": true,
    "requires_repo_code": true
  }
]
```
