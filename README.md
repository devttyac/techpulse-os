<div align="center">

# TechPulse OS

Self-hosted intelligence hub that turns technical sources into grounded episode briefings, measured in-app audio, full-article Markdown archives, and read-only interview practice cards.

[![CI](https://img.shields.io/github/actions/workflow/status/devttyac/techpulse-os/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/devttyac/techpulse-os/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB.svg?style=flat-square)](requirements.txt)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED.svg?style=flat-square)](docker-compose.yml)

[Preview](#preview) · [Highlights](#highlights) · [Quick Start](#quick-start) · [Architecture](#architecture) · [Deployment](DEPLOYMENT.md) · [Security](SECURITY.md)

<br>

<!-- VISUAL: hero-desktop — Full-width Warm Charcoal Broadcast Studio desktop UI screenshot -->
<img src="assets/techpulse-studio-desktop.png" alt="TechPulse OS Warm Charcoal Broadcast Studio desktop workspace showing sample episode briefings, measured audio player, and chat panel" width="880">

<sub>Illustrative UI preview of the Warm Charcoal Broadcast Studio redesign using sample episode data. Live ingestion and chat remain fail-closed pending owner admission.</sub>

</div>

> [!IMPORTANT]
> **Pre-enablement safety state:** Shipped source profiles (`src/acquisition/profiles.json`) are empty, so live runs fail closed as `source_not_ready` until owner admission. `POST /api/chat` returns `503` pending model and adapter approval, and mutating `/auth/*` routes return `503` unless `TECHPULSE_AUTH_SECURITY_ACCEPTED` is explicitly set. New episodes follow a one-presenter measured audio contract; podcast RSS (`/feed.xml`) and legacy vault or single-markdown exports return `410 Gone`.

## Why TechPulse OS?

Engineering teams and individual practitioners lose hours triaging primary research, vendor release notes, and architectural write-ups across scattered tabs. TechPulse OS consolidates admitted sources into one local-first workspace with reproducible exports, strict failure modes, and no dependence on remote frontend CDNs or external fonts.

## Preview

<table>
  <tr>
    <td width="38%" align="center" valign="top">
      <!-- VISUAL: preview-mobile — Responsive mobile studio UI screenshot -->
      <img src="assets/techpulse-studio-mobile.png" alt="TechPulse OS responsive mobile studio layout showing stacked episode controls and player" width="260"><br>
      <sub>Illustrative UI preview of the Warm Charcoal Broadcast Studio redesign using sample episode data. Live ingestion and chat remain fail-closed pending owner admission.</sub>
    </td>
    <td width="62%" valign="top">
      <strong>Local-asset Web Studio (v3.5.0)</strong>
      <ul>
        <li><strong>Zero remote CDNs or fonts:</strong> Tailwind CSS compiles locally to <code>static/styles.css</code>, keeping UI rendering self-contained.</li>
        <li><strong>Seven matte dark studio themes:</strong> Warm Charcoal Broadcast Studio ships as the default palette alongside six alternative matte themes.</li>
        <li><strong>Balanced desktop and mobile layout:</strong> Full workspace panels reflow cleanly for tablet and phone screens.</li>
        <li><strong>Built-in inspection modals:</strong> Open the Saved Passage Viewer, review recorded five-stage source health, and manage settings, auth, and MFA without leaving the studio.</li>
      </ul>
    </td>
  </tr>
</table>

## Highlights

<table>
  <tr>
    <td width="50%"><strong>Grounded Episode Briefings</strong><br>Admitted sources persist as structured episodes with recorded five-stage source health separated from historical checks.</td>
    <td width="50%"><strong>In-App Measured Audio</strong><br>New episodes produce one-presenter narration with measured chapter cues played inside the studio over bounded byte-range requests.</td>
  </tr>
  <tr>
    <td width="50%"><strong>Whole-Archive Markdown ZIP</strong><br>Download one structured Markdown file per saved full source article; any missing or incomplete article fails the entire export before transmission.</td>
    <td width="50%"><strong>Read-Only Practice &amp; Scoped Q&amp;A</strong><br>Review read-only interview practice cards derived from briefings alongside episode-scoped chat views gated behind model admission.</td>
  </tr>
</table>

## Quick Start

1. **Clone the repository:**

   ```bash
   git clone https://github.com/devttyac/techpulse-os.git && cd techpulse-os
   ```

2. **Configure environment and validate preflight:**

   ```bash
   cp .env.example .env && python3 -m src.settings preflight > compose.generated.yml
   ```

   Set `HOST_URL` and `API_SECRET_KEY` in `.env`. For local or loopback HTTP, add `TECHPULSE_PRIVATE_HTTP_OPT_IN=1` (public deployments require HTTPS).

3. **Build, launch, and check health:**

   ```bash
   docker compose up -d --build
   curl -s "http://127.0.0.1:${PORT:-8000}/healthz"
   # Expected JSON includes: {"status":"healthy","version":"3.5.0",...}
   ```

   To route modern chat adapters through host-local `devttyac/llm-keygate` instead of placing raw keys in the container, use `docker compose -f docker-compose.yml -f docker-compose.keygate.yml up -d --build` (see [DEPLOYMENT.md](DEPLOYMENT.md)).

## Architecture

<!-- VISUAL: architecture-diagram — Theme-safe Mermaid component flow -->
```mermaid
flowchart LR
  accDescr: Admitted sources move through single-worker ingestion and curation into a SQLite v6 StateStore, serving local-asset web studio views, bounded audio playback, ZIP exports, and optional loopback llm-keygate chat isolation.
  Sources["Admitted Sources (profiles.json)"] --> Pipeline["Single-Worker FastAPI Backend"]
  Pipeline --> Store["SQLite StateStore (schema v6) + Media Volume"]
  Store --> Audio["Measured MP3 (/audio/{filename})"]
  Store --> Export["Full-Article Markdown ZIP"]
  Store --> Studio["Local-Asset Web Studio (static/styles.css)"]
  Pipeline -. "Optional default-off" .-> Keygate["llm-keygate Loopback Proxy (127.0.0.1:4195)"]
  Keygate -. "Scoped Bearer auth" .-> Providers["Gemini / OpenRouter"]
```

<details>
<summary>Configuration, authentication, and optional keygate isolation</summary>

| Variable | Default | Purpose |
|---|---|---|
| `HOST_URL` | `https://techpulse.example.com` | Root deployment URL used for links and origin checks (no subpath). |
| `TECHPULSE_PRIVATE_HTTP_OPT_IN` | `0` | Opt in to private or loopback HTTP mode (omits `Secure` cookie flag and displays a transport warning). |
| `TRUSTED_PROXIES` | *(empty)* | Comma-separated reverse-proxy IP or CIDR allowlist. |
| `PORT` / `TECHPULSE_LISTEN_PORT` | `8000` / `8000` | Host-published port and in-container listener port. |
| `STORAGE_DIR` / `TECHPULSE_DATA_DIR` | `/app/data` / `techpulse_data` | Retained SQLite, episode, and media storage target. |
| `API_SECRET_KEY` | *(blank)* | Protects `/api/*` via `X-API-Key`; blank runs in read-only `GET` mode. |
| `TECHPULSE_BOOTSTRAP_TOKEN` | *(blank)* | One-time bootstrap token for sole-admin initialization. |
| `TECHPULSE_MFA_ENCRYPTION_KEY` | *(blank)* | Distinct 256-bit key encrypting TOTP MFA secrets. |
| `TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY` | *(blank)* | Distinct 256-bit key for AES-256-GCM managed Gemini/OpenRouter key envelopes. |

**Security controls:** Sole-admin session cookies and TOTP MFA are paired with CSRF, origin, and trusted-proxy checks. The optional `devttyac/llm-keygate` override (`docker-compose.keygate.yml`, `deploy/llm-keygate/routes.techpulse.json`) defaults off and isolates chat provider credentials behind a loopback proxy with per-caller Bearer auth. Full setup steps live in [DEPLOYMENT.md](DEPLOYMENT.md).

</details>

<details>
<summary>HTTP surface summary</summary>

| Route | Method | Behavior |
|---|---|---|
| `/healthz` | `GET` | Unauthenticated loopback/Docker healthcheck |
| `/api/episodes`, `/api/episodes/{id}` | `GET` | List and inspect episode metadata and projections |
| `/api/episodes/{id}/chat` | `GET` | Read episode-scoped grounded chat history |
| `/api/chat` | `POST` | Returns `503` pending model and adapter approval |
| `/api/episodes/{id}/export-zip` | `GET` | Whole-archive Markdown ZIP (`404`/`409` on any gap) |
| `/audio/{filename}` | `GET` | Authenticated bounded `Range` MP3 stream (`206`/`416`) |
| `/api/source-health` | `GET` | Recorded five-stage source health snapshot (no live fetch) |
| `/api/refresh` | `POST` | Trigger coordinated pipeline run (plus `/cancel` and `/reset`) |
| `/api/refresh/status` | `GET` | Read cached pipeline status without fetching |
| `/api/settings` | `GET`/`POST` | Read or update versioned retention/schedule settings (plus `POST /api/settings/cleanup`) |
| `/auth/*` | `GET`/`POST` | Sole-admin auth, MFA, and key envelopes (mutations return `503` until `TECHPULSE_AUTH_SECURITY_ACCEPTED` is set) |
| `/feed.xml`, `/api/export-markdown/{id}`, `/api/export-vault` | `GET`/`POST` | Retired routes returning `410 Gone` |

</details>

<details>
<summary>Verification and CI commands</summary>

Representative verification commands from `.github/workflows/ci.yml`:

```bash
npm --prefix frontend ci && npm --prefix frontend run build:css && git diff --exit-code static/styles.css
python -m compileall -q src tests
PYTHONPATH=. python -m unittest discover -s tests -p 'test_*.py'
node --test tests/test_frontend_*.mjs
PYTHONPATH=. python tests/test_source_integration_h01_h18.py
PYTHONPATH=. python tests/test_prompt_injection.py --self-test
node --test tests/test_prompt_injection_frontend.mjs
```

</details>

## Contributing

1. Fork the repository and create a branch from `main`.
2. Run the verification commands above and confirm no secrets or internal URLs are committed.
3. Open a pull request describing the change; see [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

## License & Security

Released under the [MIT License](LICENSE) (Copyright 2026 Aaron Chan). Report vulnerabilities privately per [SECURITY.md](SECURITY.md). Deployment hardening details are documented in [DEPLOYMENT.md](DEPLOYMENT.md).

<!-- readme-craft:style=product-gallery palette=warm-charcoal-ochre layout=centered-product-gallery diagram=mermaid-architecture -->
