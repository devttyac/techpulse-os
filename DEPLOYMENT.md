# Deployment Guide — TechPulse OS

Deploy and operate TechPulse OS `3.5.0` on Linux with Docker Engine `24.0+` and Docker Compose v2+. TechPulse OS runs as a single-worker (`--workers 1`) non-root container (`app`, `uid=1000`, `gid=1000`) backed by local SQLite storage and `ffmpeg`.

## Zero-Secret Self-Hosted Deployment (Recommended)

Route 100% of Gemini, OpenRouter, Studio Voiceover script, and Gemini 3.8 Flash TTS calls through host-local [`llm-keygate`](https://github.com/devttyac/llm-keygate) (`127.0.0.1:4195`). Upstream API keys stay on the host and never enter `.env`, container environment variables, or SQLite.

### Step 1: Provision `llm-keygate` on the Linux Host

Clone `llm-keygate` to `/opt/llm-keygate` and run the hardened provisioner once as root:

```bash
sudo git clone https://github.com/devttyac/llm-keygate.git /opt/llm-keygate
sudo ./deploy/llm-keygate/provision-linux-host.sh
```

The script performs these actions:

- Creates an unprivileged `keygate` system user.
- Installs the 7 static `POST` routes from `deploy/llm-keygate/routes.techpulse.json` to `/etc/llm-keygate/routes.json` (`0640`, `root:keygate`).
- Prompts interactively (`read -r -s`) for upstream Gemini and OpenRouter API keys and stores them at `/etc/llm-keygate/keys/*.key` (`0600`, `keygate:keygate`).
- Mints `/etc/llm-keygate/callers/techpulse.token` (`0440`, `keygate:1000` — **strictly read-only, no write bits**) for the TechPulse container GID (`1000`).
- Installs and starts `llm-keygate.service` on `127.0.0.1:4195`.

The 7 static routes cover Gemini streaming (`gemini-3.6-flash:streamGenerateContent`), Gemini generate (`gemini-3.6-flash`, `gemini-2.5-flash`, `gemini-2.5-pro`), Gemini Interactions API (`/v1beta/interactions` for `gemini-3.8-flash-tts`), OpenRouter streaming, and OpenRouter generate.

### Step 2: Configure `.env`

```bash
cp .env.example .env
```

Set the required self-hosted options in `.env`:

```env
HOST_URL=https://techpulse.example.com
TRUSTED_PROXIES=127.0.0.1/32
TECHPULSE_PRIVATE_HTTP_OPT_IN=0

TECHPULSE_DEPLOYMENT_PROFILE=homelab
TECHPULSE_HOMELAB_GENERAL_FETCH=1
TECHPULSE_TLDR_DISCOVERY=all
TECHPULSE_HOMELAB_WINDOW_DAYS=14
TECHPULSE_AUTH_SECURITY_ACCEPTED=1

STORAGE_DIR=/app/data
TECHPULSE_DATA_DIR=/srv/techpulse/data
CRON_SCHEDULE=0 6 * * *

# Leave raw upstream keys blank in keygate mode
GEMINI_API_KEY=
OPENROUTER_API_KEY=
```

When `TECHPULSE_DEPLOYMENT_PROFILE=homelab`, `TECHPULSE_HOMELAB_GENERAL_FETCH=1`, and no `TECHPULSE_BOOTSTRAP_TOKEN` / `TECHPULSE_BOOTSTRAP_TOKEN_FILE` is set, TechPulse OS enables a one-time Dockge-style first-user admin claim on first visit and auto-generates a `0600` MFA encryption key at `<STORAGE_DIR>/state/mfa_encryption.key`.

For loopback-only HTTP testing without TLS, set `HOST_URL=http://127.0.0.1:8088` and `TECHPULSE_PRIVATE_HTTP_OPT_IN=1` (disables `Secure` cookie flag and displays a mandatory transport warning).

### Step 3: Start with `docker-compose.keygate.yml`

```bash
docker compose -f docker-compose.yml -f docker-compose.keygate.yml up -d --build
```

`docker-compose.keygate.yml` enforces these defaults:

- `network_mode: host` (because `llm-keygate` binds strictly to `127.0.0.1:4195` and rejects non-loopback `Host` headers).
- `ports: !reset []` (Compose `v2.24.4+`).
- `TECHPULSE_LISTEN_HOST=127.0.0.1` and `TECHPULSE_LISTEN_PORT=8088` (put your reverse proxy or tunnel in front of `127.0.0.1:8088`).
- `TECHPULSE_LLM_KEYGATE_ENABLED=1` with blank `GEMINI_API_KEY=` and `OPENROUTER_API_KEY=`.
- Read-only mount of `/etc/llm-keygate/callers/techpulse.token` to `/run/secrets/techpulse.token`.

Verify startup:

```bash
curl -s http://127.0.0.1:8088/healthz
```

Confirm `"status":"ok"` and `"version":"3.5.0"`.

### Dockge / Pre-Built GHCR Compose Snippet (`network_mode: host`)

Use the signed multi-arch GHCR image (`linux/amd64`, `linux/arm64`) for fast updates without local builds:

```yaml
services:
  techpulse-os:
    image: ghcr.io/devttyac/techpulse-os:latest
    container_name: techpulse-os
    restart: always
    network_mode: host
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    environment:
      - TZ=Asia/Singapore
      - HOST_URL=https://techpulse.example.com
      - TRUSTED_PROXIES=127.0.0.1/32
      - TECHPULSE_LISTEN_HOST=127.0.0.1
      - TECHPULSE_LISTEN_PORT=8088
      - TECHPULSE_DEPLOYMENT_PROFILE=homelab
      - TECHPULSE_HOMELAB_GENERAL_FETCH=1
      - TECHPULSE_TLDR_DISCOVERY=all
      - TECHPULSE_HOMELAB_WINDOW_DAYS=14
      - TECHPULSE_AUTH_SECURITY_ACCEPTED=1
      - TECHPULSE_LLM_KEYGATE_ENABLED=1
      - TECHPULSE_GEMINI_KEYGATE_URL=http://127.0.0.1:4195/v1/techpulse/gemini-stream?alt=sse
      - TECHPULSE_OPENROUTER_KEYGATE_URL=http://127.0.0.1:4195/v1/techpulse/openrouter
      - TECHPULSE_KEYGATE_CALLER_TOKEN_FILE=/run/secrets/techpulse.token
      - GEMINI_API_KEY=
      - OPENROUTER_API_KEY=
      - STORAGE_DIR=/app/data
      - CRON_SCHEDULE=0 6 * * *
    volumes:
      - /srv/techpulse/data:/app/data
      - /etc/llm-keygate/callers/techpulse.token:/run/secrets/techpulse.token:ro
```

## Direct-Key Self-Hosted Option

If you run without `llm-keygate`, launch `docker-compose.yml` directly:

```bash
docker compose up -d --build
```

- Maps `"${TECHPULSE_BIND_HOST:-127.0.0.1}:${PORT:-8000}:${TECHPULSE_LISTEN_PORT:-8000}"`.
- Set `GEMINI_API_KEY` (and optional `OPENROUTER_API_KEY`) in `.env` or configure them inside Studio Settings after enrolling the sole-admin account with distinct 64-hex values for `TECHPULSE_BOOTSTRAP_TOKEN`, `TECHPULSE_MFA_ENCRYPTION_KEY`, and `TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY`.
- Validate non-secret configuration before launch with `python3 -m src.settings preflight`.

## Public Fail-Closed Mode

Set `TECHPULSE_DEPLOYMENT_PROFILE=public` for shared or internet-facing hosts:

- `src/acquisition/profiles.json` ships empty (`{"schema_version": 1, "profiles": []}`), so acquisition fails closed and creates no episodes until approved source profiles are installed.
- `TECHPULSE_HOMELAB_GENERAL_FETCH` stays `0`, `TECHPULSE_TLDR_DISCOVERY` stays `pilot` or `disabled`, and the candidate window is strictly clamped to `7` days.
- Set `API_SECRET_KEY`, `TECHPULSE_BOOTSTRAP_TOKEN`, `TECHPULSE_MFA_ENCRYPTION_KEY`, and `TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY` to distinct 64-hex secrets (`openssl rand -hex 32`).
- Provide valid `0600` non-symlink receipt files for `TECHPULSE_CHAT_T57_RECEIPT_FILE`, `TECHPULSE_GENERATION_T57_RECEIPT_FILE`, and `TECHPULSE_TTS_PIN_RECEIPT_FILE` (plus `TECHPULSE_TTS_EXPECTED_WHEEL_SHA256`) before enabling live generation or TTS.
- Always use `https://` for `HOST_URL` and configure `TRUSTED_PROXIES` to the exact reverse-proxy IP/CIDR.

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST_URL` | — | Root app URL (no subpath, userinfo, query, or fragment). HTTPS required for public origins. |
| `TECHPULSE_PRIVATE_HTTP_OPT_IN` | `0` | Set `1` to allow loopback/private HTTP (disables `Secure` cookies and shows a warning banner). |
| `TRUSTED_PROXIES` | empty | Comma-separated IP/CIDR allowlist for forwarded headers (`X-Forwarded-*`, `Forwarded`). |
| `TECHPULSE_BIND_HOST` | `127.0.0.1` | Host interface bound by `docker-compose.yml` port mapping. |
| `PORT` | `8000` | Host-published port in `docker-compose.yml` (unused under `network_mode: host`). |
| `TECHPULSE_LISTEN_HOST` | `0.0.0.0` (`127.0.0.1` in keygate) | Bind address for in-container Uvicorn (`python -m src.settings serve`). |
| `TECHPULSE_LISTEN_PORT` | `8000` (`8088` in keygate) | In-container Uvicorn listener and loopback healthcheck port. |
| `STORAGE_DIR` | `/app/data` | Persistent root for SQLite state, audio, episodes, and `homelab_chat/`. |
| `TECHPULSE_DATA_DIR` | `techpulse_data` | Named Docker volume or absolute host bind-mount path for `/app/data`. |
| `TZ` | `Asia/Singapore` | Container timezone (`tzdata` installed in image). |
| `CRON_SCHEDULE` | `0 6 * * *` (seed) / `0 7 * * *` (dict default) | Initial daily schedule seed (`src/main.py` seeds `0 6 * * *` when `CRON_SCHEDULE` is unset; legacy config dictionary default is `0 7 * * *`). Set explicitly to avoid ambiguity. |
| `TECHPULSE_DEPLOYMENT_PROFILE` | `homelab` | Explicit `homelab` or `public`. Always set explicitly (see [SECURITY.md](SECURITY.md#known-implementation-notes)). |
| `TECHPULSE_HOMELAB_GENERAL_FETCH` | `0` | Set `1` (or `true`) with explicit `homelab` profile to enable SSRF-safe HTTPS fetch (`32` max candidates, `2 MB` wire / `4 MB` decompressed, `trafilatura`). |
| `TECHPULSE_TLDR_DISCOVERY` | `pilot` | `pilot` (`ai`, `infosec`), `all` (6 editions: `ai`, `infosec`, `data`, `devops`, `it`, `dev`), or `disabled`. |
| `TECHPULSE_HOMELAB_WINDOW_DAYS` | `14` | Candidate lookback window in self-hosted mode, clamped `7..30` (strictly `7` outside `homelab` profile). |
| `TECHPULSE_STUDIO_VOICEOVER` | `1` | Toggle two-host Studio Voiceover dialogue synthesis. |
| `TECHPULSE_STUDIO_VOICE_MALE` | `Puck` | Default Gemini prebuilt voice for Marcus (30 selectable voices). |
| `TECHPULSE_STUDIO_VOICE_FEMALE` | `Kore` | Default Gemini prebuilt voice for Elena (30 selectable voices). |
| `TECHPULSE_AUTH_SECURITY_ACCEPTED` | `false` | Set `1` or `true` to enable mutating `/auth/*` routes after reviewing transport and origin settings. |
| `TECHPULSE_LLM_KEYGATE_ENABLED` | `0` | Set `1` to route all LLM/TTS traffic through loopback `llm-keygate`. |
| `TECHPULSE_GEMINI_KEYGATE_URL` | `http://127.0.0.1:4195/v1/techpulse/gemini-stream?alt=sse` | Keygate streaming endpoint for Gemini. |
| `TECHPULSE_OPENROUTER_KEYGATE_URL` | `http://127.0.0.1:4195/v1/techpulse/openrouter` | Keygate streaming endpoint for OpenRouter. |
| `TECHPULSE_KEYGATE_CALLER_TOKEN_FILE` | `/run/secrets/techpulse.token` | Path inside the container to the read-only `0440` caller token. |
| `API_SECRET_KEY` | empty | Shared secret for scripted `X-API-Key` access to `/api/*`. |
| `GEMINI_API_KEY` / `OPENROUTER_API_KEY` | empty | Direct upstream keys (blanked automatically in `docker-compose.keygate.yml`). |
| `TECHPULSE_BOOTSTRAP_TOKEN` / `*_FILE` | empty | First-time admin bootstrap token (omit in self-hosted opt-in for one-time first-user claim). |
| `TECHPULSE_MFA_ENCRYPTION_KEY` / `*_FILE` | empty | 64-hex AES-256-GCM key for TOTP seeds (auto-generated at `0600` in self-hosted opt-in). |
| `TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY` | empty | 64-hex key for encrypting provider keys stored in direct-key mode. |
| `TECHPULSE_CHAT_T57_RECEIPT_FILE` | empty | `0600` non-symlink T57 evaluation receipt required in `public` mode for chat. |
| `TECHPULSE_GENERATION_T57_RECEIPT_FILE` | empty | `0600` non-symlink T57 evaluation receipt required in `public` mode for generation. |
| `TECHPULSE_TTS_PIN_RECEIPT_FILE` | empty | `0600` non-symlink TTS pin receipt for pinned `public` mode rendering. |
| `TECHPULSE_TTS_EXPECTED_WHEEL_SHA256` | empty | Expected SHA-256 digest when using a pinned TTS wheel receipt. |

## Container Registry & Supply Chain (`GHCR`)

`.github/workflows/publish-ghcr.yml` runs on every push to `main` after the CI suite passes:

- Builds multi-arch images for `linux/amd64` and `linux/arm64`.
- Attaches SBOM (`sbom: true`) and SLSA provenance (`provenance: mode=max`).
- Scans each pushed digest with Trivy (`CRITICAL`, `HIGH`, `ignore-unfixed: true`) and fails the build on fixable findings.
- Merges both verified architecture digests into `ghcr.io/devttyac/techpulse-os:latest` and `sha-<commit>`, then signs the manifest digest with keyless Cosign.

## Backups & Maintenance

### Full Storage Backup

Stop writes or snapshot the entire `STORAGE_DIR` so SQLite state, audio files, audit logs, and chat history stay consistent:

```bash
docker compose stop techpulse-os
tar -czf techpulse-backup-$(date +%F).tar.gz -C /srv/techpulse data
docker compose start techpulse-os
```

Important subdirectories inside `STORAGE_DIR`:

- `state/` — SQLite `StateStore`, lifecycle metadata, and auto-generated `mfa_encryption.key` (`0600`).
- `audio/` and `episodes/` — Rendered MP3 files and episode JSON payloads.
- `homelab_chat/<episode_id>.json` — Per-episode multi-turn local chat memory (`0600`, max `20` turns / `256 KiB`), separate from TP20 `StateStore` `chat_attempts`.
- `runs.jsonl`, `audit.jsonl`, `latest_source_health.json` — Durable operational logs and recorded source-health snapshot.

### Backing Up a Single Episode Folder Safely

To export saved source articles for one episode without touching live SQLite files, use the in-app **Export Sources (ZIP)** button or call:

```bash
curl -fsSL -H "X-API-Key: <API_SECRET_KEY>" \
  "http://127.0.0.1:8088/api/episodes/<episode_id>/export-zip" \
  -o "<episode_id>-sources.zip"
```

If you also want a filesystem copy of that episode's media and chat memory, copy only after confirming no re-voice or chat request is active:

```bash
mkdir -p "backup-<episode_id>"
cp -p "/srv/techpulse/data/audio/<episode_id>.mp3" "backup-<episode_id>/" 2>/dev/null || true
cp -p "/srv/techpulse/data/episodes/<episode_id>.json" "backup-<episode_id>/" 2>/dev/null || true
cp -p "/srv/techpulse/data/homelab_chat/<episode_id>.json" "backup-<episode_id>/" 2>/dev/null || true
```

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `HTTP 409 keygate_managed` on provider settings save/rotate | `llm-keygate` mode is active; API keys are host-managed. | Update keys on the host via `sudo ROTATE_KEYS=1 ./deploy/llm-keygate/provision-linux-host.sh` and restart `llm-keygate.service`. |
| `HTTP 503 caller_auth_unavailable` from `llm-keygate` | Caller token file permissions allow writes or ownership/GID does not match `1000`. | Run `sudo chown keygate:1000 /etc/llm-keygate/callers/techpulse.token && sudo chmod 0440 /etc/llm-keygate/callers/techpulse.token`, confirm no symlink, and restart both services. |
| `403 {"detail":"untrusted_proxy_headers"}` on `/auth/status` | Reverse proxy IP is missing from `TRUSTED_PROXIES`, or `HOST_URL` does not match `X-Forwarded-Proto`/`X-Forwarded-Host`. | Add your proxy IP/CIDR to `TRUSTED_PROXIES`, ensure `HOST_URL` has no trailing slash, and restart the container. |
| Old episodes still have legacy single-voice audio or old stitching after container update | Existing episodes are not auto-rewritten on upgrade. | Trigger atomic background re-voicing via `POST /api/episodes/{id}/revoice` (`202 Accepted`) and poll `GET /api/episodes/{id}/revoice/status`. |
| `410 Gone` on `/feed.xml`, `/api/export-markdown/{id}`, or `/api/export-vault` | Legacy RSS and Markdown vault routes are retired. | Use in-app audio playback (`/audio/{filename}`) and `GET /api/episodes/{id}/export-zip`. |
