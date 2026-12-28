<div align="center">

# TechPulse OS

A self-hosted broadcast studio that turns curated engineering articles into chaptered audio episodes, grounded Q&A, and study decks for technical teams.

[![CI](https://img.shields.io/github/actions/workflow/status/devttyac/techpulse-os/ci.yml?branch=main&style=flat-square)](.github/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-MIT-blue.svg?style=flat-square)](LICENSE)

[Quick Start](#quick-start) · [Architecture](#architecture) · [FAQ](#faq) · [Security](SECURITY.md) · [Contributing](#contributing)

<br>

<p align="center">
  <img src="assets/techpulse-studio-desktop.png" alt="TechPulse OS desktop studio interface showing the 8-chapter audio player, Tape Shelf archive, All 8 Domains briefing card, and Producer AI sidebar (pre-PR #65 capture in Tokyo Night theme; cyberpunk is now the default)" width="840">
</p>

<sub>Existing captures depict pre-PR #65 Tokyo Night and Nordic views on the legacy sample episode; Cyberpunk is now the default theme.</sub>

</div>

> [!IMPORTANT]
> **Fail-Closed by Default:** Public deployments isolate provider credentials behind a local keygate proxy and lock unapproved chat and generation routes. Homelab acquisition, direct provider chat, and two-host voiceover require explicit opt-in and label unverified outputs.

## Why TechPulse OS?

Engineers track fast-moving changes across AI, cloud, security, and infrastructure across scattered feeds and open tabs. TechPulse OS consolidates curated coverage across eight domains into one local studio console. Listen on your schedule, read saved full articles without ads, check answers against source evidence, and archive editions cleanly.

## Studio Preview

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/techpulse-studio-practice.png" alt="TechPulse OS Practice Deck tab displaying an interview flashcard with Flip Card control (pre-PR #65 capture in Tokyo Night theme)" width="100%">
      <br><sub><strong>Practice Deck</strong> — Flip through interview flashcards tied to each episode (Tokyo Night).</sub>
    </td>
    <td width="50%" valign="top">
      <img src="assets/techpulse-studio-nordic.png" alt="TechPulse OS Synced Briefing tab in the Nordic theme showing Playing Now, Read source, and Up Next Jump controls (pre-PR #65 capture with fallback summary text)" width="100%">
      <br><sub><strong>Synced Briefing · Nordic</strong> — Chapter tracking with source and jump controls.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="assets/techpulse-studio-mobile.png" alt="TechPulse OS mobile layout in Tokyo Night theme showing compact player controls, 2x4 chapter grid, and collapsed Tape Shelf dropdown (pre-PR #65 capture)" width="200">
      <br><sub><strong>Mobile Viewport</strong> — Compact player and chapter grid (Tokyo Night).</sub>
    </td>
    <td width="50%" valign="middle">
      <strong>What's New in the Studio</strong><br><br>
      Default <strong>Cyberpunk</strong> theme (seven dark themes total), unified <strong>All Domains</strong> + richer <strong>Synced Briefing</strong> feed, inline ad-free <strong>Article Reader</strong>, and opt-in homelab <strong>two-host voiceover</strong> (Marcus &amp; Elena).
    </td>
  </tr>
</table>

## Highlights

<table>
  <tr>
    <td width="50%"><strong>Eight Curated Domains</strong><br>AI &amp; Agents, Cloud &amp; Platforms, Data &amp; Lakehouse, Zero Trust, SRE &amp; eBPF, Distributed, FinOps, and AI Governance.</td>
    <td width="50%"><strong>Focused Listening &amp; Reading</strong><br>Chapter seek playback, saved full-article reader modal, and read-only interview flashcards without XP filler.</td>
  </tr>
  <tr>
    <td width="50%"><strong>Two-Host Homelab Voiceover</strong><br>Conversational studio dialogue across 30 selectable voices with deterministic fallbacks and clear paraphrase labels.</td>
    <td width="50%"><strong>Portable Archives &amp; Dark Themes</strong><br>Seven dark-only themes led by Cyberpunk, grounded per-episode Q&amp;A, and prevalidated Markdown ZIP exports.</td>
  </tr>
</table>

## Quick Start

Run TechPulse OS locally with Docker Compose (requires Git, Python 3, and Docker):

1. **Clone the repository:**

   ```bash
   git clone https://github.com/devttyac/techpulse-os.git && cd techpulse-os
   ```

2. **Configure and run preflight validation:**

   ```bash
   cp .env.example .env && set -a && . ./.env && set +a && python3 -m src.settings preflight
   ```

3. **Start the console and verify health:**

   ```bash
   docker compose up -d --build
   curl -s "http://127.0.0.1:${PORT:-8000}/healthz"
   ```

   For public deployments with keygate isolation, launch with the override file:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.keygate.yml up -d --build
   ```

   Expected health response: `{"status":"healthy","service":"techpulse-os","version":"3.5.0",...}`.

Multi-architecture images (`linux/amd64`, `linux/arm64`) publish to `ghcr.io/devttyac/techpulse-os:latest` with a Trivy `CRITICAL`/`HIGH` gate, SBOM/provenance attestations, and Cosign signatures.

## Architecture

TechPulse OS runs as a non-root container (`uid=1000(app)`) built on a pinned `python:3.11-slim` digest with writable state under `/app/data`. It serves zero-CDN Tailwind v3.4.17 assets under a strict Content Security Policy, protects access with Argon2id hashing and TOTP MFA, and streams MP3 audio over HTTP `206` byte ranges.

```mermaid
flowchart LR
  accDescr: TechPulse OS architecture showing a browser talking to the FastAPI uid 1000 container backed by /app/data SQLite, MP3, and staging storage, branching cleanly to Homelab opt-in direct egress with SSRF-safe fetching and two-host voiceover versus Public fail-closed mode through llm-keygate at 127.0.0.1:4195.

  Browser["Browser (Zero-CDN SPA)"] --> App["TechPulse OS (FastAPI, uid 1000)"]
  App <--> Data["/app/data (SQLite, MP3, staging)"]

  subgraph Homelab["Homelab Opt-In (direct egress)"]
    direction TB
    Fetch["SSRF-Safe Fetch + trafilatura"]
    DirectLLM["Gemini / OpenRouter (direct)"]
    TTS["Studio Voiceover (gemini-3.8-flash-tts / edge-tts + ffmpeg)"]
  end

  subgraph Public["Public / Non-Opted-In (fail-closed)"]
    direction TB
    Keygate["llm-keygate (127.0.0.1:4195 + token)"]
    Guards["Blank keys · 503/410 guards"]
  end

  App -->|"homelab + HOMELAB_GENERAL_FETCH=1"| Fetch
  App -->|"direct chat & scripts"| DirectLLM
  App -->|"two-host audio"| TTS
  App -->|"public / default mode"| Keygate
  App -.->|"unapproved / legacy"| Guards
```

All acquisition, model egress, and synthesis paths check deployment profile and receipt state before executing.

<details>
<summary>Homelab Opt-In Modes (PR #62, PR #64, PR #65, PR #66)</summary>

Homelab features stay disabled until explicitly enabled. `docker-compose.yml` forwards `TECHPULSE_DEPLOYMENT_PROFILE`, `TECHPULSE_HOMELAB_GENERAL_FETCH`, and `TECHPULSE_TLDR_DISCOVERY`. It does not yet forward `TECHPULSE_STUDIO_VOICEOVER*`; add those overrides under `environment:` in `docker-compose.yml` when customizing voiceover defaults.

| Release | Key Settings &amp; Routes | Verified Behavior |
|---|---|---|
| **PR #62** Acquisition | `TECHPULSE_TLDR_DISCOVERY` (`pilot` or `all`), `TECHPULSE_HOMELAB_GENERAL_FETCH=1` | HTTPS-only fetch across 2 (`ai`/`infosec`) or 6 TLDR editions with SSRF-safe DNS/IP checks, `www.` apex redirects, and offline `trafilatura` extraction into `homelab-source-unit-v1` / `untrusted_web`. `profiles.json` stays empty. |
| **PR #64** Default Theme | `cyberpunk` default (7 dark themes) | Sets `cyberpunk` as default and forwards homelab profile/acquisition flags in `docker-compose.yml`. |
| **PR #65** Out-of-the-Box UX | `POST /auth/providers/{provider}/test`, `GET /api/episodes/{id}/articles/{article_id}` | Curated Gemini &amp; OpenRouter model selector, Test Connection probe (8s timeout, 2s cooldown), Article Reader modal, All Domains tab, Rich Synced Briefing + `#synced-episode-feed`, collapsible Activity drawer, chapter seek, and homelab direct chat (`saved_evidence` or `legacy_summary_only`, labeled `homelab_unverified`). |
| **PR #66** Studio Voiceover | `TECHPULSE_STUDIO_VOICEOVER=0` escape hatch (invalid fails closed) | Two-host voiceover (no TTS pin receipt) defaulting to Marcus (`Puck`) &amp; Elena (`Kore`) across 30 Gemini voices. LLM conversational scripts (Layer-2 sanitized + deterministic fallback), `gemini-3.8-flash-tts` (`store=false`, WAV to MP3 via `ffmpeg`) with `edge-tts` fallback (`en-US-AndrewNeural` / `en-US-AvaNeural`). Labeled `homelab_unverified_paraphrase`; direct non-keygate egress. |

</details>

<details>
<summary>Public Fail-Closed Locks, Retired Routes, and Request Flow</summary>

Public mode blocks direct provider credentials and unreceipted generation:

- `TECHPULSE_DEPLOYMENT_PROFILE=public` requires `TECHPULSE_LLM_KEYGATE_ENABLED=1` (`127.0.0.1:4195` plus caller token file), blank raw provider keys, and `API_SECRET_KEY`.
- Unapproved `POST /api/chat` requests return HTTP `503`.
- Mutating `/auth/*` routes require `TECHPULSE_AUTH_SECURITY_ACCEPTED=1`.
- Unreceipted generation and audio fail closed (`source_not_admitted`, `t57_receipt_unavailable`, `tts_pin_unready`).
- Retired routes return HTTP `410 Gone`: `/feed.xml`, `/api/export-markdown/{id}`, and `/api/export-vault`.

```mermaid
sequenceDiagram
  accDescr: Sequence diagram contrasting POST /api/chat in Public fail-closed mode (returning HTTP 503 when unapproved, or forwarding through llm-keygate on 127.0.0.1:4195 with a caller token and blank raw provider keys) against Homelab opt-in direct egress grounded in saved_evidence or legacy_summary_only, plus the homelab two-host studio voiceover pipeline.

  participant User as Browser
  participant App as TechPulse OS
  participant Gate as llm-keygate (127.0.0.1:4195)
  participant LLM as Gemini / OpenRouter
  participant TTS as gemini-3.8-flash-tts / edge-tts + ffmpeg

  User->>App: POST /api/chat

  alt Public / non-opted-in (fail-closed)
    alt Unapproved chat request
      App-->>User: HTTP 503 (fail closed)
    else Approved request (blank raw keys)
      App->>Gate: Forward chat (caller token)
      Gate->>LLM: Proxied model call
      LLM-->>Gate: Model response
      Gate-->>App: Proxied response
      App-->>User: Chat reply
    end
  else Homelab opt-in (direct egress)
    Note over App: saved_evidence or legacy_summary_only
    App->>LLM: Direct model call (non-keygate)
    LLM-->>App: Model response
    App-->>User: Grounded Producer AI reply
    opt Two-host studio voiceover (homelab audio)
      App->>LLM: Generate two-host script
      LLM-->>App: Draft script
      Note over App: Layer-2 sanitize
      App->>TTS: Synthesize WAV to MP3
      TTS-->>App: Audio artifact
      Note over App: Labeled homelab_unverified_paraphrase
    end
  end
```

</details>

## FAQ

**Why do the screenshots show Tokyo Night and Nordic instead of Cyberpunk?**
The committed captures in `assets/` are pre-PR #65 snapshots on the legacy `ep-142` sample episode. `cyberpunk` is now the default across seven dark themes, with no light themes.

**Can public deployments call LLM providers directly?**
No. Public mode enforces `llm-keygate` isolation with blank raw provider keys and refuses unapproved chat or unreceipted generation. Direct egress applies only to explicitly enabled homelab opt-in modes.

**Where is the full deployment guide?**
Read [DEPLOYMENT.md](DEPLOYMENT.md) (14 sections) for reverse-proxy setup, bind-mount permissions (`chown -R 1000:1000`), and receipt file rules.

## Contributing

Run the verified CSS, Python, Node, and prompt-injection checks before opening a pull request:

```bash
npm --prefix frontend ci && npm --prefix frontend run build:css && git diff --exit-code static/styles.css
PYTHONPATH=. python -m unittest discover -s tests -p 'test_*.py'
PYTHONPATH=. python tests/test_source_integration_h01_h18.py
node --test tests/test_frontend_*.mjs
node --test tests/test_prompt_injection_frontend.mjs && node tests/test_prompt_injection_frontend.mjs --self-test
PYTHONPATH=. python tests/test_prompt_injection.py --self-test
```

## License

TechPulse OS `v3.5.0` is released under the [MIT License](LICENSE). Report vulnerabilities per [SECURITY.md](SECURITY.md) and review operational setup in [DEPLOYMENT.md](DEPLOYMENT.md).

<!-- readme-craft:style=product-gallery palette=cyberpunk-studio layout=centered-studio-gallery diagram=mermaid-flowchart-and-sequence -->
