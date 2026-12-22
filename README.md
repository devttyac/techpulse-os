<div align="center">

# TechPulse OS

A self-hosted broadcast studio that turns technical briefings across eight domains into chaptered audio episodes, interview flashcards, and verified Markdown archives.

[![CI](https://img.shields.io/github/actions/workflow/status/devttyac/techpulse-os/ci.yml?branch=main&style=flat-square)](.github/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-MIT-blue.svg?style=flat-square)](LICENSE)

[Quick Start](#quick-start) · [Architecture](#architecture) · [Security](SECURITY.md) · [Deployment](DEPLOYMENT.md) · [License](#license)

<br>

<img alt="TechPulse OS Broadcast Console Studio in the Tokyo Night dark theme showing all eight engineering domains and four seeded episodes (legacy seeded episode shown)" src="assets/techpulse-studio-desktop.png" width="840">

</div>

## Why TechPulse OS?

Engineers and technical leads spend too much time sorting scattered feeds into usable study material. TechPulse OS consolidates briefings into a single self-hosted console built for focused listening, interview preparation, and portable record keeping.

<table>
  <tr>
    <td width="50%" align="center">
      <img alt="Practice Deck tab showing read-only interview flashcards" src="assets/techpulse-studio-practice.png" width="100%">
      <br><strong>Practice Deck</strong><br>
      Read-only interview flashcards per episode, with no XP or mastery scoring.
    </td>
    <td width="50%" align="center">
      <img alt="Synced Briefing tab rendered in the Nordic dark theme" src="assets/techpulse-studio-nordic.png" width="100%">
      <br><strong>Seven Dark Themes (Nordic shown)</strong><br>
      <code>tokyo-night</code> (default), <code>cyberpunk</code>, <code>midnight</code>, <code>oled</code>, <code>cobalt</code>, <code>nordic</code>, and <code>amber</code>. No light themes ship (legacy seeded episode shown).
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img alt="Mobile responsive view of TechPulse OS in Tokyo Night at 390 by 844 resolution" src="assets/techpulse-studio-mobile.png" width="220">
      <br><strong>Responsive Mobile Layout</strong><br>
      Clean playback and navigation on 390×844 viewports.
    </td>
    <td width="50%" valign="middle">
      <strong>Studio Capabilities</strong><br><br>
      <strong>8 Domains:</strong> AI &amp; Agents, Cloud &amp; Platforms, Data &amp; Lakehouse, Zero Trust, SRE &amp; eBPF, Distributed, FinOps, and AI Governance.<br><br>
      <strong>Chaptered Audio:</strong> Single-presenter MP3 briefings at 1.0x, 1.25x, or 1.5x speed with measured chapter cues (no sleep timer).<br><br>
      <strong>Portable Archives:</strong> Prevalidated saved full-article Markdown ZIP exports inside a zero-CDN console.
    </td>
  </tr>
</table>

> [!IMPORTANT]
> **Fail-Closed Defaults:** Live ingestion, AI chat, and mutating authentication routes ship disabled pending explicit configuration and approval. Public deployments using modern `httpx` chat adapters must route provider keys through [`devttyac/llm-keygate`](https://github.com/devttyac/llm-keygate) rather than storing raw API keys in the web container. See the safeguards table under [Architecture](#architecture) before enabling live features.

## Quick Start

1. **Clone the repository:**

   ```bash
   git clone https://github.com/devttyac/techpulse-os.git && cd techpulse-os
   ```

2. **Configure environment and verify preflight checks:**

   Set `HOST_URL` to an `https://` origin for public deployments (private or loopback `http://` requires `TECHPULSE_PRIVATE_HTTP_OPT_IN=1`) and optionally set `API_SECRET_KEY`. For public deployments using modern `httpx` chat adapters, prepare `/etc/llm-keygate/callers/techpulse.token` and leave raw `GEMINI_API_KEY` and `OPENROUTER_API_KEY` blank. Because `src/settings.py` reads `os.environ` directly without `load_dotenv()`, export `.env` before running preflight:

   ```bash
   cp .env.example .env
   set -a && . ./.env && set +a && python3 -m src.settings preflight
   ```

3. **Run and verify health:**

   ```bash
   docker compose up -d
   # Public keygate mode:
   # docker compose -f docker-compose.yml -f docker-compose.keygate.yml up -d
   curl -s "http://127.0.0.1:${PORT:-8000}/healthz"
   ```

   Expected response: `{"status":"healthy",...}`.

Prefer pulling the prebuilt multi-arch GHCR image (`ghcr.io/devttyac/techpulse-os:latest`, `linux/amd64` and `linux/arm64`) instead of building from source? Use the Compose snippet below.

<details>
<summary>GHCR Docker Compose snippet and upgrade note</summary>

Pull `ghcr.io/devttyac/techpulse-os:latest` (default branch) or pin an immutable `:sha-<commit>` tag, then run it with a Compose file:

```yaml
services:
  techpulse-os:
    image: ghcr.io/devttyac/techpulse-os:latest
    restart: always
    env_file:
      - .env
    ports:
      - "${PORT:-8000}:${TECHPULSE_LISTEN_PORT:-8000}"
    environment:
      - STORAGE_DIR=/app/data
    volumes:
      - ${TECHPULSE_DATA_DIR:-techpulse_data}:/app/data

volumes:
  techpulse_data:
    driver: local
```

When upgrading an existing host bind-mount data directory, run `chown -R 1000:1000 <host-data-dir>` so the non-root container user (`uid=1000`) retains write access to `/app/data`.

</details>

## Architecture

```mermaid
flowchart LR
  accDescr: Browser connects to the non-root TechPulse OS FastAPI container, which reads and writes local data and optionally routes AI calls through the llm-keygate loopback proxy to external providers.
  Browser["Browser (Zero-CDN Studio UI)"] -->|"HTTP / Range 206"| App["TechPulse OS (FastAPI, uid 1000)"]
  App --> Store["/app/data (SQLite, MP3, staging)"]
  App -.->|"Loopback (127.0.0.1:4195)"| Gate["llm-keygate Proxy"]
  Gate --> Providers["AI Providers"]
```

**Runtime Hardening:** The `Dockerfile` pins a `python:3.11-slim` multi-arch SHA-256 digest and runs as non-root `uid=1000(app)`. Code directories (`/app/src`, `/app/static`) remain root-owned and read-only to the process, while runtime state writes exclusively to `/app/data`. The Studio UI ships zero-CDN Tailwind v3.4.17 styling under a strict Content Security Policy and streams MP3 episodes via HTTP 206 Range requests. Authentication uses sole-admin Argon2id hashing with TOTP MFA. Saved full-article Markdown archives export through `GET /api/episodes/{episode_id}/export-zip` after prevalidation; ZIP archives are temporarily staged under `/app/data` and removed after streaming.

**Release & Supply Chain:** `.github/workflows/publish-ghcr.yml` gates publishing on `.github/workflows/ci.yml`. It builds and pushes per-arch images by immutable digest with `sbom: true` and `provenance: mode=max`, scans the exact pushed digests with Trivy (failing on fixable CRITICAL or HIGH findings), merges both verified digests into a multi-arch manifest list without rebuilding, and signs the final manifest with keyless Cosign (`id-token: write` scoped strictly to the final job).

<details>
<summary>Configuration, pre-enablement locks, and keygate request flow</summary>

### Pre-Enablement Locks & Retired Routes

| Surface | Default State | Behavior |
|---|---|---|
| `src/acquisition/profiles.json` | `{"schema_version": 1, "profiles": []}` | Live TLDR ingestion stays disabled until profiles are admitted. |
| `POST /api/chat` | HTTP `503` | Backend returns HTTP `503` (`"Chat model and adapter are not approved"`); UI displays `"AI chat disabled pending model & adapter approval"`. |
| `TECHPULSE_AUTH_SECURITY_ACCEPTED` | `false` | Mutating `/auth/*` routes fail closed until explicitly accepted. |
| `devttyac/llm-keygate` | `127.0.0.1:4195` | Mandatory caller token file with blank raw `GEMINI_API_KEY` and `OPENROUTER_API_KEY` for public `httpx` chat adapters. Legacy `src/synthesizer.py` still reads `GEMINI_API_KEY` directly. |
| `/feed.xml`, `/api/export-markdown/{id}`, `/api/export-vault` | `410 Gone` | Retired endpoints. |

### Keygate Request Flow (Chat Adapter Path)

```mermaid
sequenceDiagram
  accDescr: Request flows from the browser to TechPulse OS, fails closed with HTTP 503 if unapproved, or forwards via the llm-keygate loopback proxy with a caller token to AI providers.
  Browser->>TechPulse OS: POST /api/chat
  alt Model or adapter unapproved
    TechPulse OS-->>Browser: 503 Service Unavailable
  else Approved with llm-keygate
    TechPulse OS->>llm-keygate: Forward with caller token (127.0.0.1:4195)
    llm-keygate->>Provider: Authenticated upstream call
    Provider-->>llm-keygate: Upstream response
    llm-keygate-->>TechPulse OS: Response
    TechPulse OS-->>Browser: Studio response
  end
```

</details>

## Contributing

Run the CSS build, Python test suite, frontend tests, and prompt-injection self-test before opening a pull request:

```bash
npm --prefix frontend ci && npm --prefix frontend run build:css && git diff --exit-code static/styles.css
PYTHONPATH=. python -m unittest discover -s tests -p 'test_*.py'
node --test tests/test_frontend_*.mjs
PYTHONPATH=. python tests/test_prompt_injection.py --self-test
```

## FAQ

**Are there light themes or a sleep timer?**
No. TechPulse OS ships seven dark themes only and has no sleep timer. Practice Deck flashcards are read-only without XP or mastery scoring.

**Why does `POST /api/chat` return `503`?**
The endpoint fails closed until model and adapter approval completes.

**Why do I see permission errors after upgrading with a bind-mounted directory?**
The container runs as `uid=1000(app)`. Run `chown -R 1000:1000 <host-data-dir>` so `/app/data` stays writable.

**Can I pass raw API keys directly on a public server?**
No for modern `httpx` chat adapters — use `llm-keygate` on `127.0.0.1:4195` with a caller token file and blank raw provider keys. Only legacy `src/synthesizer.py` still reads `GEMINI_API_KEY` directly.

## License

TechPulse OS `v3.5.0` is released under the [MIT License](LICENSE). See [Security](SECURITY.md) for vulnerability reporting and the [Deployment Guide](DEPLOYMENT.md) for operational setup.

<!-- readme-craft:style=product-gallery palette=tokyo-night-studio layout=centered-studio-gallery diagram=mermaid-flowchart-and-sequence -->
