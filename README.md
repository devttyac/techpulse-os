# ⚡ TechPulse OS

> **Self-Hosted AI Technical Intelligence, Autonomous Neural Podcast Generation & Grounded Architectural Sparring Platform**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python: 3.11+](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688.svg)](https://fastapi.tiangolo.com/)
[![Docker Ready](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](https://www.docker.com/)
[![Audio: Edge--TTS](https://img.shields.io/badge/Neural%20Audio-Edge--TTS%20(Zero%20Cost)-5D3FD3.svg)](https://github.com/rany2/edge-tts)
[![LLM: Gemini 3.6](https://img.shields.io/badge/LLM-Gemini%203.6%20Flash-4285F4.svg)](https://ai.google.dev/)
[![Feed: RSS 2.0](https://img.shields.io/badge/Podcast%20RSS-Apple%20%7C%20Pocket%20Casts-FFA500.svg)](#-mobile-podcast-app-sync)

---

## 🌟 Why TechPulse OS?

Staying ahead in modern software architecture is overwhelming. Hundreds of whitepapers, RFCs, and engineering blogs are published daily across AI, Cloud, Distributed Systems, SRE, and Security. 

**TechPulse OS turns the firehose of technical documentation into an automated, bite-sized daily briefing platform.**

Every morning, TechPulse OS autonomously scrapes vendor engineering blogs and primary research papers across **8 technology domains**, synthesizes deep technical insights with Google Gemini, produces a neural-voice briefing you play **inside the app**, lets you export the saved full articles as a Markdown ZIP, and provides an interactive **NotebookLM-style grounded AI sparring partner** to prep you for system design interviews and architectural debates.

```
 ┌────────────────────────────────────────────────────────────────────────────────────────┐
 │                               TECHPULSE OS ARCHITECTURE                                │
 ├────────────────────────────────────────────────────────────────────────────────────────┤
 │                                                                                        │
 │   [ 8-Domain RSS Feeds ] ──► [ Async Ingestion & Content Deduplicator ]                │
 │   (Anthropic, AWS, Azure,    │                                                         │
 │    Fabric, SPIFFE, CNCF)     ▼                                                         │
 │   [ Gemini 3.6 Flash ]   ──► [ 8-Domain Deep Takeaways + Dialogue Script + Citations ] │
 │                              │                                                         │
 │                              ▼                                                         │
 │   [ Edge-TTS Engine ]    ──► [ Dual-Host Neural MP3 Audio + Timecoded Chapter Offsets] │
 │                              │                                                         │
 │                              ▼                                                         │
 │   [ FastAPI Backend ]    ──► 1. Responsive SPA Frontend (7 Glassmorphic Themes)        │
 │                              2. In-app audio player (/audio/{file}, Range)             │
 │                              3. Grounded Socratic AI Chat (Zero Hallucination)         │
 │                              4. Spaced-Repetition Recall Flashcards                    │
 │                              5. Configurable Episode Retention & Storage Manager       │
 │                              6. Saved full-article Markdown ZIP export                 │
 │                                                                                        │
 └────────────────────────────────────────────────────────────────────────────────────────┘
```

---

## ✨ Feature Highlights

### 🌐 1. 8 Deep-Tech Domains (Full-Spectrum Coverage)
Monitors, filters, and synthesizes primary sources daily:
- 🤖 **AI & Agentic Systems**: Anthropic Research, OpenAI Engineering, Hugging Face, Simon Willison.
- ☁️ **Cloud Platforms & Resiliency**: Azure Architecture Center, AWS Architecture, Google Cloud.
- 📊 **Data & Modern Lakehouse**: Microsoft Fabric Engineering, Databricks, Apache Iceberg.
- 🛡️ **Zero Trust & Security**: SPIFFE/SPIRE, NIST SP 800-207, Cloudflare Engineering, CNCF Security.
- ⚙️ **SRE & Kernel Observability**: eBPF.io, Kubernetes Blog, SRE Weekly.
- ⚡ **Distributed Systems & Microservices**: Martin Fowler, Debezium CDC, InfoQ Architecture.
- 💰 **Cloud FinOps & GPU Economics**: FinOps Foundation, Spot GPU Scheduling, AWS Compute.
- ⚖️ **AI Governance & Risk**: NIST AI RMF 1.0, ISO/IEC 42001, Regulatory Safety Frameworks.

### 🎙️ 2. Autonomous Dual-Host Neural Podcast
- **Natural conversational banter** between an Enterprise Cloud Architect (*Host A — GuyNeural*) and a Principal SRE & Governance Lead (*Host B — AriaNeural*).
- Zero paid voice API keys needed — powered 100% by high-fidelity Microsoft Edge Neural TTS.
- Generated with **accurate timecoded chapter markers** and live source attribution.

### 🎧 3. In-App Audio (Podcast RSS Retired)
- Play each episode's single committed main audio inside the web app. `GET /audio/{filename}` needs `X-API-Key` (when `API_SECRET_KEY` is set) or a valid admin session cookie, honours one bounded `Range: bytes=start-end` request (`206`/`416`, `Accept-Ranges: bytes`) and never synthesizes, repairs or substitutes audio while reading.
- `/feed.xml` is retired and returns `410 Gone`; there is no podcast feed, enclosure or Podlove chapter output.
- Legacy retained episodes keep read-only access to their retained audio; per-domain clips exist only for retained pre-manifest fixtures.

### 🧠 4. Grounded Socratic AI Sparring Partner
- **Zero Hallucination Guardrails**: Chat responses are strictly grounded in active episode papers and official release notes.
- **Architectural Interview Sparring**: Put yourself in the hot seat. Ask the AI to grill you on system design trade-offs, multi-region failover, or zero-trust identity token lifecycles.
- **Verifiable Citations**: Every response references verified vendor docs.

### 💾 5. Configurable Retention Policy & Storage Engine
- **Automated Storage Management**: Set retention rules (7, 14, 30, 60, or 90 episodes) to automatically prune older audio and datasets.
- **Runtime Storage Monitor**: Real-time persistent disk usage dashboard with a 1-click **"Purge Excess Episodes Now"** action.
- **Granular Settings Page**: Configure chapter density (4, 6, or 8 domains), Gemini model selection, and daily ingestion cron schedules.

### 🛡️ 6. Robust Pipeline Control & Emergency Stop
- Live visual progress tracker (`Scanning Feeds` ➔ `Synthesizing` ➔ `Generating Audio`).
- Dedicated **`⏹ Stop`** button allows instant abort of running ingestion tasks.
- Hard timeout guards across all network and LLM stages prevent background hangs.

### 📝 7. Saved Full-Article Markdown ZIP Export
- `GET /api/episodes/{episode_id}/export-zip` returns one Markdown file per saved full source article (YAML frontmatter, exact publication-date evidence, structure-preserving body) in a ZIP. Every article is validated before the first byte is sent: one missing, corrupt or incomplete article fails the whole export with `404`/`409`. Summary-only Markdown, `ep-142` substitution and partial archives no longer exist.

### 🎨 8. 7 Glassmorphic Cyberpunk Theme Palettes
- Responsive UI designed for both mobile touch and wide desktop displays:
  - 🌸 **Tokyo Night**
  - ⚡ **Cyberpunk 2077**
  - 🖤 **Pure OLED**
  - 🌌 **Midnight**
  - 🌊 **Cobalt**
  - ❄️ **Nordic**
  - 🏺 **Amber Terminal**

---

## 🚀 Quickstart (Docker Compose)

### 1. Clone the Repository
```bash
git clone https://github.com/devttyac/techpulse-os.git
cd techpulse-os
```

### 2. Configure Environment
```bash
cp .env.example .env
```
Edit `.env` for your installation (generic Linux / Docker / local-filesystem profile):
```env
# Root application URL (HTTPS required for public access; private/loopback HTTP requires opt-in)
HOST_URL=https://techpulse.example.com
# Optional private/loopback HTTP mode (displays transport warning, omits Secure cookie flag):
# HOST_URL=http://127.0.0.1:8080
# TECHPULSE_PRIVATE_HTTP_OPT_IN=1
TECHPULSE_PRIVATE_HTTP_OPT_IN=0

# Reverse-proxy IP/CIDR allowlist (when behind TLS termination)
TRUSTED_PROXIES=

# Host-published port (PORT) and in-container backend listener (TECHPULSE_LISTEN_PORT)
PORT=8080
TECHPULSE_LISTEN_PORT=8000

# Retained storage root inside container and host volume/bind target
STORAGE_DIR=/app/data
TECHPULSE_DATA_DIR=techpulse_data

# Optional initial schedule seed for authorized new-state initialization
CRON_SCHEDULE=0 6 * * *

# Installation-owned secrets (set externally; keep distinct and outside retained storage)
API_SECRET_KEY=
GEMINI_API_KEY=
OPENROUTER_API_KEY=
TECHPULSE_BOOTSTRAP_TOKEN=
TECHPULSE_MFA_ENCRYPTION_KEY=
TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY=
```

Validate configuration and emit the non-secret Compose model before starting:
```bash
python3 -m src.settings preflight > compose.generated.yml
```

### 3. Launch with Docker Compose
```bash
docker compose up -d --build
```

Access the web dashboard via your configured `HOST_URL` (for example `https://techpulse.example.com` or `http://127.0.0.1:<PORT>` in opt-in private mode).

---

## 🎧 Listening

Open the web interface and use the in-app player. Authenticated requests carry `X-API-Key` (or the admin session cookie); browsers seek through `Range` requests. Podcast apps are no longer supported because the RSS feed is retired.

---

## 🔌 API Reference

| Endpoint | Method | Description |
|---|---|---|
| `/` | `GET` | Single-Page Responsive Web Interface |
| `/feed.xml` | `GET` | Retired: `410 Gone` (no podcast feed) |
| `/audio/{filename}` | `GET` | In-app main audio; auth + bounded `Range` (`206`/`416`) |
| `/api/episodes` | `GET` | List all synthesized daily episodes |
| `/api/episodes/{id}` | `GET` | Full episode metadata (script, chapters, takeaways) |
| `/api/chat` | `POST` | Grounded Q&A and Socratic interview sparring |
| `/api/refresh` | `POST` | Trigger manual ingestion & synthesis |
| `/api/refresh/cancel`| `POST` | Instantly cancel and abort running ingestion task |
| `/api/refresh/status`| `GET`  | Real-time pipeline status and progress percentage |
| `/api/settings` | `GET/POST` | Read or update retention limits, models & cron |
| `/api/settings/cleanup` | `POST` | Manually purge excess episodes per retention policy |
| `/api/episodes/{id}/export-zip` | `GET` | ZIP of saved full-article Markdown; whole-archive `404`/`409` on any gap |
| `/api/source-health` | `GET` | Recorded, sanitized per-stage source health (no fetch or model call) |
| `/api/export-markdown/{id}`, `/api/export-vault` | `GET`/`POST` | Retired summary exports: `410 Gone` |
| `/healthz` | `GET` | Docker healthcheck and subsystem monitor |

---

## 🛠️ Tech Stack

- **Backend**: FastAPI (Python 3.11+), Uvicorn, APScheduler, httpx, BeautifulSoup4, Feedparser.
- **Synthesis**: Google Gemini 3.6 Flash / 2.5 Flash via `google-genai` and direct REST cascade.
- **Audio Generation**: Microsoft Edge Neural TTS (`edge-tts`), Mutagen ID3 / MP3 chapter tagger.
- **Frontend**: Vanilla ES6+, Tailwind CSS, HTML5 Audio API, Glassmorphic CSS.
- **Containerization**: Docker, Docker Compose (Linux / local-filesystem profile).

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).