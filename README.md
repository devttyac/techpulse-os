<div align="center">

<h1>TechPulse OS</h1>

A self-hosted audio briefing studio that turns curated engineering feeds into cited two-host podcasts, structured briefings, and source-grounded Q&A.

[![CI](https://github.com/devttyac/techpulse-os/actions/workflows/ci.yml/badge.svg?style=flat-square)](https://github.com/devttyac/techpulse-os/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-7c3aed.svg?style=flat-square)](LICENSE)

[Quick Start](#quick-start) · [Architecture](#architecture) · [Deployment](DEPLOYMENT.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md)

<br />

<img src="assets/techpulse-studio-desktop.png" alt="TechPulse Studio desktop workspace showing the Cinematic Dark featured episode hero, visual chapter cards, and bottom transport bar" width="840" />

<br />
<sub><strong>Try the audio output:</strong> <a href="examples/sample-episode/sample-episode-148.mp3">Listen to a 45-second two-host sample briefing (MP3)</a> · <a href="examples/sample-episode/">Browse the full Episode 148 sample bundle</a></sub>

</div>

> [!IMPORTANT]
> **Fail-closed by default:** TechPulse OS ships with an empty public source allowlist (`src/acquisition/profiles.json`) and blocks general article fetching unless you explicitly opt into `homelab` mode. For production and self-hosted deployments, route all LLM and TTS traffic through loopback [`llm-keygate`](DEPLOYMENT.md#zero-secret-self-hosted-deployment-recommended) so upstream API keys never enter container env files or SQLite.

## Why TechPulse OS?

Engineering updates scatter across newsletters, advisories, and release notes. TechPulse OS consolidates 8 curated technical domains into one daily audio episode, full-source reading view, active-recall practice deck, and citation-locked Q&A panel. Every claim stays anchored to saved primary source passages stored locally on your server.

## Studio Preview

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="assets/techpulse-studio-producer-ai.png" alt="Expanded Producer AI Q&A modal showing inline citation pills, structured headings, and cited-only saved evidence" width="100%" /><br />
      <sub><strong>Producer AI Q&amp;A</strong> — Inline <code>[N]</code> citations, structured headings, and cited-only saved evidence inside the 960px modal.</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="assets/techpulse-studio-passage-modal.png" alt="Saved Passage Viewer modal showing verbatim excerpt text and publisher attribution" width="100%" /><br />
      <sub><strong>Passage Viewer</strong> — Inspect the exact saved source excerpt behind every inline citation pill.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="assets/techpulse-studio-reading.png" alt="Reading view showing curated briefing cards, domain labels, and source links" width="100%" /><br />
      <sub><strong>Reading &amp; Sources</strong> — Browse structured briefings across 8 domains or export saved articles as a ZIP archive.</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="assets/techpulse-studio-stats.png" alt="Status and Stats full-page two-column view displaying run funnel metrics, pipeline stage health, and episode provenance" width="100%" /><br />
      <sub><strong>Status &amp; Stats</strong> — Monitor run funnel metrics, pipeline stage health, and episode provenance.</sub>
    </td>
  </tr>
  <tr>
    <td colspan="2" align="center" valign="top">
      <img src="assets/techpulse-studio-mobile.png" alt="TechPulse Studio mobile layout with compact hero play controls, theme switcher, and navigation tabs" width="200" /><br />
      <sub><strong>Responsive Mobile Studio</strong> — Compact hero play controls, theme switching, and chapter browsing on narrow viewports.</sub>
    </td>
  </tr>
</table>

## Highlights

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>Two-Host Studio Voiceover</strong><br />
      Generates Marcus and Elena dialogues across 30 selectable Gemini prebuilt voices with clean <code>libmp3lame</code> stitching and Edge TTS fallback.
    </td>
    <td width="50%" valign="top">
      <strong>NotebookLM-Style Grounding</strong><br />
      Packs full saved sources under a 120,000-character Gemini budget, renumbers inline <code>[N]</code> citations server-side, and drops unsupported references.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>Zero-Secret Keygate Routing</strong><br />
      Keeps Gemini and OpenRouter credentials on the host behind a read-only <code>0440</code> caller token; provider mutation routes return <code>409</code> when managed.
    </td>
    <td width="50%" valign="top">
      <strong>Six Self-Hosted Themes</strong><br />
      Ships Cinematic Dark by default plus 3 dark and 2 light themes with local <code>woff2</code> fonts and zero external CDN requests.
    </td>
  </tr>
</table>

## Quick Start

Deploy on Linux with Docker Compose and host-local `llm-keygate` (zero API keys in `.env`):

1. **Provision `llm-keygate` on the host (once as root):**

   ```bash
   sudo ./deploy/llm-keygate/provision-linux-host.sh
   ```

2. **Configure `.env` and start the stack:**

   ```bash
   cp .env.example .env
   # Set HOST_URL, TECHPULSE_DEPLOYMENT_PROFILE=homelab, TECHPULSE_HOMELAB_GENERAL_FETCH=1,
   # TECHPULSE_TLDR_DISCOVERY=all, TECHPULSE_PRIVATE_HTTP_OPT_IN=1 (if loopback HTTP), and TECHPULSE_AUTH_SECURITY_ACCEPTED=1
   docker compose -f docker-compose.yml -f docker-compose.keygate.yml up -d --build
   ```

3. **Verify health on the loopback listener:**

   ```bash
   curl -s http://127.0.0.1:8088/healthz
   ```

   Expected response includes `"status":"ok"` and `"version":"3.5.0"`. Open `HOST_URL` in your browser to claim the sole-admin account and enroll optional TOTP MFA.

## Architecture

```mermaid
flowchart LR
  accTitle: TechPulse OS data and trust-boundary flow
  accDescr: Six TLDR editions feed SSRF-safe HTTPS extraction into SQLite StateStore, which supplies two-host script and TTS synthesis through loopback llm-keygate and serves the FastAPI Studio UI backed by 0600 local chat memory.
  subgraph Sources["1. Acquisition"]
    TLDR["TLDR Editions (6)"]
    FETCH["SSRF-Safe HTTPS Fetch"]
  end

  subgraph Core["2. Evidence & State"]
    STORE["SQLite StateStore & Saved Articles"]
    CHATMEM["Local Chat Memory (0600 JSON)"]
  end

  subgraph AI["3. Synthesis & Audio"]
    SCRIPT["Two-Host Script & Grounded Q&A"]
    TTS["Gemini 3.8 Flash TTS / Edge Fallback"]
    KEYGATE["llm-keygate (127.0.0.1:4195)"]
  end

  subgraph UI["4. TechPulse Studio"]
    WEB["FastAPI + 12 DOM-Only JS Modules"]
  end

  TLDR --> FETCH --> STORE
  STORE --> SCRIPT
  CHATMEM --> SCRIPT
  SCRIPT --> KEYGATE
  TTS --> KEYGATE
  SCRIPT --> TTS --> STORE
  STORE --> WEB
  WEB --> CHATMEM
```

<details>
<summary><strong>Key Environment Variables</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST_URL` | — | Root app URL (HTTPS required for public origins; no subpath) |
| `TECHPULSE_DEPLOYMENT_PROFILE` | `homelab` | `homelab` or fail-closed `public` mode |
| `TECHPULSE_HOMELAB_GENERAL_FETCH` | `0` | Opt-in SSRF-safe HTTPS fetch (`1` or `true` in `homelab`) |
| `TECHPULSE_TLDR_DISCOVERY` | `pilot` | `pilot` (`ai`, `infosec`), `all` (6 editions), or `disabled` |
| `TECHPULSE_HOMELAB_WINDOW_DAYS` | `14` | Candidate window clamped `7..30` (`7` outside self-hosted mode) |
| `TECHPULSE_LLM_KEYGATE_ENABLED` | `0` | Route all LLM/TTS calls through loopback `llm-keygate` |
| `TECHPULSE_PRIVATE_HTTP_OPT_IN` | `0` | Allow loopback/private HTTP with transport warning |
| `TECHPULSE_AUTH_SECURITY_ACCEPTED` | `false` | Enable mutating sole-admin `/auth/*` routes after review |

See [DEPLOYMENT.md](DEPLOYMENT.md#environment-variables) for the complete reference.

</details>

## Documentation

- [Sample Episode](examples/sample-episode/) — Sanitized synthetic Episode 148 bundle (`episode-148.json`, `reading-notes.md`, `producer-ai-qa-sample.json`).
- [DEPLOYMENT.md](DEPLOYMENT.md) — Zero-secret `llm-keygate`, Dockge, GHCR images, backups, and troubleshooting.
- [DESIGN.md](DESIGN.md) — Direction C design system, 6 OKLCH themes, self-hosted fonts, and UI layout specs.
- [TESTING.md](TESTING.md) — CI parity suite (`883` Python tests, `136` Node tests), CSS drift gate, and Docker build.
- [SECURITY.md](SECURITY.md) — Threat boundaries, auth/crypto model, known implementation notes, and vulnerability reporting.
- [CONTRIBUTING.md](CONTRIBUTING.md) — Local setup, coding rules, and pull request checklist.

## FAQ

**Why does a fresh `public` deployment create no episodes?**
`src/acquisition/profiles.json` ships empty (`"profiles": []`) so public mode fails closed until an operator approves source profiles and T57 receipts.

**Can I change API keys in Studio Settings when using `llm-keygate`?**
No. Keygate mode manages credentials on the host and returns `HTTP 409 keygate_managed` on provider mutation routes.

**Are Podcast RSS and Markdown vault exports still active?**
No. `/feed.xml`, `/api/export-markdown/{id}`, and `/api/export-vault` return `410 Gone`. Use in-app playback and `GET /api/episodes/{id}/export-zip` instead.

## Contributing

Fork the repository, follow the local verification steps in [CONTRIBUTING.md](CONTRIBUTING.md), and confirm all CI checks in [TESTING.md](TESTING.md) pass before opening a pull request.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 Aaron Chan.

<!-- readme-craft:style=product-gallery palette=violet-slate layout=bento-gallery diagram=mermaid-flow -->
