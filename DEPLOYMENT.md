# 24/7 Docker Server Deployment Guide — TechPulse OS

This guide provides step-by-step instructions to deploy and run TechPulse OS 24/7 on your home or cloud Docker server.

**Current contract:** Section 9 revises generation, audio, chat and acceptance for new story-manifest episodes. Earlier generation/audio descriptions in Sections 3 and 7 describe legacy behaviour; retained legacy readers continue to use that behaviour. Section 9 governs new episodes.

---

## 1. Prerequisites & Supported Profile
- Docker Engine 24.0+ & Docker Compose v2+ on Linux with a local filesystem for retained storage (`STORAGE_DIR`, container default `/app/data`)
- Root-mounted HTTP/HTTPS deployment (`HOST_URL` at `/` with no subpath, userinfo, query string, or fragment)
- Container `tzdata` and single-worker local SQLite/file locking (`--workers 1`)
- Network connectivity to configured sources (outbound HTTPS) and LAN/VPN/reverse-proxy access to your Docker host

---

## 2. Server Setup (Quickstart)

### Step 1: Copy Codebase to Docker Host
```bash
# Example: Clone or copy the repository to your Linux Docker host
git clone https://github.com/<owner>/<repo>.git /opt/techpulse-os
```

### Step 2: Configure Environment Variables
On your Docker server, navigate to `/opt/techpulse-os/` and create `.env`:
```bash
cd /opt/techpulse-os/
cp .env.example .env
nano .env
```

Set the following variables:
```env
# Required for links and auth origin checks (root URL only, no subpath):
# Public deployments must use HTTPS; private/loopback HTTP requires explicit opt-in below.
HOST_URL=https://techpulse.example.com
# Example opt-in private/loopback HTTP mode:
# HOST_URL=http://127.0.0.1:8080
# TECHPULSE_PRIVATE_HTTP_OPT_IN=1
TECHPULSE_PRIVATE_HTTP_OPT_IN=0

# Optional comma-separated reverse-proxy IP/CIDR allowlist
TRUSTED_PROXIES=

# Host-published port (PORT) and in-container backend listener port (TECHPULSE_LISTEN_PORT)
PORT=8080
TECHPULSE_LISTEN_PORT=8000

# Retained container storage root and host volume/bind target
STORAGE_DIR=/app/data
TECHPULSE_DATA_DIR=techpulse_data

# Optional initial schedule seed for authorized new-state initialization
CRON_SCHEDULE=0 6 * * *

# Deployment profile: homelab (default; direct GEMINI_API_KEY allowed) or public (requires llm-keygate + API_SECRET_KEY)
TECHPULSE_DEPLOYMENT_PROFILE=homelab
# Fail-closed Wave 2 homelab acquisition opt-ins (set 1 and all in homelab; public remains fail-closed on empty profiles.json)
TECHPULSE_HOMELAB_GENERAL_FETCH=0
TECHPULSE_TLDR_DISCOVERY=pilot
# Optional Wiki-Craft two-host studio voiceover settings (active only in homelab opt-in mode; defaults shown)
# TECHPULSE_STUDIO_VOICEOVER=1
# TECHPULSE_STUDIO_VOICE_MALE=Puck
# TECHPULSE_STUDIO_VOICE_FEMALE=Kore
# Fail-closed sole-admin browser auth gate (set 1 only after HOST_URL, TRUSTED_PROXIES, and distinct 64-hex keys are configured)
TECHPULSE_AUTH_SECURITY_ACCEPTED=0

# Installation-owned secrets (inject via OS/.env; keep outside retained storage)
API_SECRET_KEY=
GEMINI_API_KEY=
OPENROUTER_API_KEY=
TECHPULSE_BOOTSTRAP_TOKEN=
TECHPULSE_MFA_ENCRYPTION_KEY=
TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY=

# Optional Wave 2 fail-closed evaluation/pin receipt files (0600, canonical resolved paths, non-symlink)
TECHPULSE_CHAT_T57_RECEIPT_FILE=
TECHPULSE_GENERATION_T57_RECEIPT_FILE=
TECHPULSE_TTS_PIN_RECEIPT_FILE=
TECHPULSE_TTS_EXPECTED_WHEEL_SHA256=
```

**Ports, Storage, and Transport Policy:**
- **`PORT` vs `TECHPULSE_LISTEN_PORT`:** `PORT` controls only the host-published port (`"${PORT:-8000}:${TECHPULSE_LISTEN_PORT:-8000}"`). `TECHPULSE_LISTEN_PORT` (default `8000`) controls the in-container `uvicorn` listener and loopback healthcheck (`python -m src.settings serve` and `python -m src.settings healthcheck`). Invalid, non-integer, out-of-range, or injection-shaped port values fail closed without falling back to `8000`.
- **Public HTTPS vs Private HTTP Opt-In:** Public `HOST_URL` deployments require `https://` and issue `Secure` session cookies. Private or loopback `http://` deployments (`localhost`, `.localhost`, or RFC 1918/loopback IPs) are blocked unless `TECHPULSE_PRIVATE_HTTP_OPT_IN=1` is explicitly set; this limited-trust mode cannot set the `Secure` cookie flag and displays a mandatory transport exposure warning before credential, MFA, or provider-key entry.
- **`TRUSTED_PROXIES`:** Forwarded headers (`Forwarded`, `X-Forwarded-Proto`, `X-Forwarded-Host`, `X-Forwarded-For`) are accepted only from allowlisted `TRUSTED_PROXIES` CIDRs and must match the configured `HOST_URL` scheme and host.
- **Sole-Admin First-Time Setup Behind a Reverse Proxy:** If `/auth/status` returns `403 {"detail":"untrusted_proxy_headers"}` and the **Sole-Admin Setup** form stays hidden, the reverse proxy is forwarding headers from an IP not listed in `TRUSTED_PROXIES`. Set `TRUSTED_PROXIES=<proxy-ip-or-cidr>` (your reverse proxy's container or host IP/CIDR), confirm `HOST_URL=https://techpulse.example.com` matches the exact browser origin with **no trailing slash** (matching `X-Forwarded-Proto` and `X-Forwarded-Host`), set `TECHPULSE_AUTH_SECURITY_ACCEPTED=1`, and supply three distinct 64-hex secrets (`TECHPULSE_BOOTSTRAP_TOKEN`, `TECHPULSE_MFA_ENCRYPTION_KEY`, `TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY`) generated via `openssl rand -hex 32` before restarting the container.
- **Storage & Secret Separation:** `STORAGE_DIR` (container default `/app/data`) persists episodes, audio, settings, and state under `TECHPULSE_DATA_DIR` (a named Docker volume or an absolute host directory path). Keep `API_SECRET_KEY`, `TECHPULSE_BOOTSTRAP_TOKEN`, `TECHPULSE_MFA_ENCRYPTION_KEY`, `TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY`, and legacy environment provider keys in the host/container OS environment, separate from the retained volume and distinct from one another. `/feed.xml` is retired: it returns `410 Gone` (or `503` when `HOST_URL` is explicitly set to an invalid value) and never falls back to request headers.

### API Authentication
`API_SECRET_KEY` is a shared secret that protects every `/api/*` route. Without it, anyone who can reach the server could change settings, delete episodes, or trigger the pipeline.

- **Generate and set a key:** run `openssl rand -hex 32`, then put the output in `.env` as `API_SECRET_KEY=<value>` and restart with `docker compose up -d --build`.
- **Leave it blank for read-only mode:** the app still starts and serves `GET` requests, but every other `/api/*` request (settings changes, refresh, chat, export) is rejected with `401`. The startup log prints a `READ-ONLY mode` warning naming the variable.
- **First use in the web interface:** when `API_SECRET_KEY` is configured and sole-admin session auth is not active, the app prompts for the API key and sends it as `X-API-Key` (see Section 11 for sole-admin session/MFA UI and `security_acceptance_active` gating). If the server rejects a stored key, the app clears it and prompts again.
- **Not covered here:** `/healthz` stays open for the Docker health check. `/audio/{filename}` supports `GET` and `HEAD` (including byte-range `206 Partial Content`) and follows the same gate as `/api/*`: when `API_SECRET_KEY` is set, the web UI automatically exchanges `X-API-Key` at `POST /api/audio-session` for a short-lived `HttpOnly` `Path=/audio/` cookie (`techpulse_audio_session`, `SameSite=Lax`, `Secure` unless `TECHPULSE_PRIVATE_HTTP_OPT_IN=1` over private HTTP) so native `<audio>` elements play without sending custom headers; a valid sole-admin session cookie is also accepted for safe reads on `/audio/{filename}` only (neither cookie ever authorizes `/api/*`). When `API_SECRET_KEY` is unset (read-only local mode), safe `GET`/`HEAD` requests pass without credentials, exactly like `GET /api/*`; set the key for any shared deployment. Static CSS and JS assets under `/static/*.css` and `/static/*.js` send `Cache-Control: no-cache` so container updates take effect without stale browser caches. `/feed.xml` is retired and serves nothing.
- **Never commit the key.** Keep it in `.env`, which is excluded from version control.

### Step 3: Validate Preflight & Launch Container
Run the non-secret preflight check to validate ports, `HOST_URL`, `TRUSTED_PROXIES`, `STORAGE_DIR`, and key separation before starting Compose:
```bash
python3 -m src.settings preflight > compose.generated.yml
docker compose -f compose.generated.yml up -d --build
# Or launch directly with the checked-in Compose allowlist:
docker compose up -d --build
```
`preflight` emits no secret values and exits non-zero without emitting a model if validation fails.

### Step 4: Verify Container Health & Status
```bash
# Check running status and health check
docker compose ps

# View live container logs
docker compose logs -f techpulse-os

# Test healthcheck endpoint on the host-published PORT
curl -s "http://127.0.0.1:${PORT:-8000}/healthz" | jq
```

---

## 3. In-App Listening (Podcast RSS Retired)

The Podcast RSS feed is retired. `GET /feed.xml` returns `410 Gone`; podcast apps cannot subscribe. Listen through the web interface, which streams `GET /audio/{filename}` with the admin session cookie (or `X-API-Key` for scripted clients).

---

## 4. Maintenance & Operations

| Action | Command |
|---|---|
| **Trigger Immediate Ingestion** | `curl -X POST -H "X-API-Key: <API_SECRET_KEY>" "http://127.0.0.1:${PORT:-8000}/api/refresh"` |
| **Check Logs** | `docker compose logs -n 100 -f` |
| **Restart Service** | `docker compose restart` |
| **Update / Rebuild** | `docker compose up -d --build` |
| **Backup Episode Data** | `docker run --rm -v "${TECHPULSE_DATA_DIR:-techpulse_data}:/data" -v "$(pwd):/backup" alpine tar czf /backup/techpulse_backup.tar.gz /data` |

---

## 5. Remote-Context Deployment (Build Directly from GitHub)

The reference `docker-compose.yml` builds from a local checkout (`build: .`). Where the Docker host has no checkout, or is managed by a generic Compose orchestrator, use a remote build context with the same explicit key-name-only allowlist:

```yaml
services:
  techpulse-os:
    build:
      context: https://github.com/<owner>/<repo>.git#main
    pull_policy: build
    restart: always
    ports:
      - "${PORT:-8000}:${TECHPULSE_LISTEN_PORT:-8000}"
    environment:
      - TZ=Asia/Singapore
      - HOST_URL
      - PORT
      - TECHPULSE_LISTEN_PORT=${TECHPULSE_LISTEN_PORT:-8000}
      - TRUSTED_PROXIES
      - TECHPULSE_PRIVATE_HTTP_OPT_IN
      - TECHPULSE_STUDIO_VOICEOVER=${TECHPULSE_STUDIO_VOICEOVER:-1}
      - TECHPULSE_STUDIO_VOICE_MALE=${TECHPULSE_STUDIO_VOICE_MALE:-Puck}
      - TECHPULSE_STUDIO_VOICE_FEMALE=${TECHPULSE_STUDIO_VOICE_FEMALE:-Kore}
      - CRON_SCHEDULE
      - STORAGE_DIR=/app/data
      - API_SECRET_KEY
      - GEMINI_API_KEY
      - OPENROUTER_API_KEY
      - TECHPULSE_BOOTSTRAP_TOKEN
      - TECHPULSE_MFA_ENCRYPTION_KEY
      - TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY
    volumes:
      - ${TECHPULSE_DATA_DIR:-/path/on/host/techpulse-data}:/app/data
```

- **Git URL as build context.** Compose clones the repository at the named ref (`#main`) and builds from it, so the host needs no local copy of the code. Pin a tag or commit (`#v3.5.0`) where a reproducible deployment matters.
- **Pair it with `pull_policy: build`.** With a `build:` service and no `image:`, `docker compose pull` skips the service and `up -d` reuses the existing image. `pull_policy: build` forces a rebuild on every `up`, so an update deploys the latest code. Confirm the deployed version afterwards with `curl -s "http://127.0.0.1:${PORT:-8000}/healthz" | jq .version`.
- **Bind mount in place of the named volume.** Set `TECHPULSE_DATA_DIR` to an absolute host directory path (for backups or inspection). Create the directory first and ensure the container user can write to it.

**Tradeoff:** with `pull_policy: build`, every `up` performs a build and therefore depends on the git host being reachable. A host reboot is not affected, because `restart: always` restarts the container from the existing image without building.

### Pre-Built GHCR Image (Recommended for Dockge / Compose Hosts)
To avoid local build caching issues and slow rebuilds, pull the signed multi-arch (`linux/amd64` and `linux/arm64`) image published to GitHub Container Registry:

```yaml
services:
  techpulse-os:
    image: ghcr.io/devttyac/techpulse-os:latest
    container_name: techpulse-os
    restart: always
    ports:
      - "${PORT:-8088}:${TECHPULSE_LISTEN_PORT:-8000}"
    environment:
      - TZ=Asia/Singapore
      - HOST_URL=${HOST_URL}
      - TECHPULSE_DEPLOYMENT_PROFILE=${TECHPULSE_DEPLOYMENT_PROFILE:-homelab}
      - TECHPULSE_HOMELAB_GENERAL_FETCH=${TECHPULSE_HOMELAB_GENERAL_FETCH:-0}
      - TECHPULSE_TLDR_DISCOVERY=${TECHPULSE_TLDR_DISCOVERY:-pilot}
      - TECHPULSE_STUDIO_VOICEOVER=${TECHPULSE_STUDIO_VOICEOVER:-1}
      - TECHPULSE_STUDIO_VOICE_MALE=${TECHPULSE_STUDIO_VOICE_MALE:-Puck}
      - TECHPULSE_STUDIO_VOICE_FEMALE=${TECHPULSE_STUDIO_VOICE_FEMALE:-Kore}
      - TECHPULSE_PRIVATE_HTTP_OPT_IN=${TECHPULSE_PRIVATE_HTTP_OPT_IN:-0}
      - TRUSTED_PROXIES=${TRUSTED_PROXIES:-}
      - CRON_SCHEDULE=${CRON_SCHEDULE:-0 6 * * *}
      - STORAGE_DIR=/app/data
      - API_SECRET_KEY=${API_SECRET_KEY:-}
      - GEMINI_API_KEY=${GEMINI_API_KEY:-}
      - TECHPULSE_BOOTSTRAP_TOKEN=${TECHPULSE_BOOTSTRAP_TOKEN:-}
      - TECHPULSE_MFA_ENCRYPTION_KEY=${TECHPULSE_MFA_ENCRYPTION_KEY:-}
      - TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY=${TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY:-}
      - TECHPULSE_AUTH_SECURITY_ACCEPTED=${TECHPULSE_AUTH_SECURITY_ACCEPTED:-false}
    volumes:
      - ${TECHPULSE_DATA_DIR:-/path/on/host/techpulse-data}:/app/data
```

When using `ghcr.io/devttyac/techpulse-os:latest` on a private repository/package, authenticate the Docker host to GHCR first (`docker login ghcr.io`); when the repository and package are public, pulls work anonymously.

---

## 6. Security & Isolation Standard
- The container runs in an isolated bridge network with no Docker socket mount and no arbitrary host environment inheritance.
- Only explicitly allowlisted environment variables are passed into the container; installation-owned secrets stay outside `STORAGE_DIR` and must remain distinct.
- Persistent storage (`STORAGE_DIR=/app/data` backed by `TECHPULSE_DATA_DIR`) retains briefings, audio, settings, and state across container rebuilds.

## 7. Generation Provenance and Durable Audit Records

New episodes include an additive `pipeline_run` object (schema version 1).
It records the generation path, accepted model/schema, individual provider-call
outcomes, feed counts and identities, consumed article identities, stage timings,
and terminal outcome. Existing episodes are not migrated. Their generation
provenance remains unavailable; the interface does not infer it from their titles.

Two append-only files live in `STORAGE_DIR` (normally `/app/data`):

- `runs.jsonl`: one terminal record per scheduled or accepted manual run,
  including unchanged-corpus skips, failures and cancellation before execution.
- `audit.jsonl`: accepted/busy refreshes, cancel/reset requests, settings and
  cleanup handler outcomes. Events contain changed-setting names, never values
  or the API key. Authentication failures occurring before a handler are not
  included in this stream.

Episode retention does not delete these files. Back up the entire persistent data
directory, including both logs. History grows with usage: monitor available disk
space and archive copies explicitly; this release does not rotate or delete it.
Appends are serialized within the existing single-worker process, flushed to
disk, and bounded to 256 KiB per record. No new database or service is required.
These guarantees do not extend to multiple worker processes.

Article URLs in the records omit userinfo, query strings and fragments; a SHA-256
identity preserves comparisons with the original URL. Provider request URLs,
raw exception messages, prompts, article text and configured API keys are not
stored in these audit records. Existing logging in other subsystems is outside
this change's scope. Timings use a monotonic clock; timestamps remain UTC.
Final metadata attachment and audit flush overhead are excluded from stage times.

Selection records describe current positional behavior: fallback uses
`position_0`; model generation receives an unranked feed-order prefix of three
articles per domain, while stored context takes four. Attempted prompt inputs
remain recorded if the model cascade ends in fallback. Chapter citations are
recorded separately and do not imply editorial ranking or verified grounding.

Audio stages use `call_returned`, not an assurance of valid or complete audio.
The existing audio helpers can swallow segment/domain failures; recorded output
presence/counts are observations, not audio validation. Likewise settings events
use `handler_returned`: the existing save helper can swallow write errors.
Cancel events distinguish `request_accepted` from `no_active_task`; they do not
claim that an untracked scheduled task was stopped.

Record-write failures remain visible in `/api/refresh/status` and `/healthz`:
`provenance_status`/`provenance_error` describe the run record, while
`action_audit_status`/`action_audit_error` describe the most recent action audit.
Successful run finalization does not clear an action-audit failure. Metadata and
history writes are separate operations, not a cross-file transaction. Disk
exhaustion, a failed append, abrupt process termination or power loss can leave
incomplete history or an episode without metadata. A truncated terminal JSONL
line after abrupt termination must be handled as incomplete by readers.

The interface distinguishes model generation, deterministic fallback and unknown
legacy provenance. The current fallback still uses fixed main narration and
flashcards; domain takeaways use feed summaries. Provenance exposes this existing
behavior and does not change curation, providers, chat grounding or publication.


## 8. RSS Coverage and Source Health Revision

New briefings contain `content_availability` with eight stable domain IDs. An
`available` domain has received RSS candidates. `no_received_candidates` means
no articles were available from checked sources. `source_unavailable` means its
checked feeds failed. These states do not prove that publishers have no new
articles: this release adds no freshness filter or full-article acquisition.
Absent metadata in historical episodes remains unknown.

When all domains are empty, the pipeline records `no_content`, creates no episode
or audio, and keeps dated history. When every configured source fails, the run
records `failed` instead. Empty checks occur before unchanged-corpus deduplication.
Sparse briefings contain active chapters, narration and cards only; inactive
panels explain their gaps. New fallback text and cards derive from received RSS
summaries. They do not claim full-article grounding. Historical fixed fallback
content keeps its legacy disclosure. Audio failures retain the text briefing with
explicit unavailable audio metadata. Unavailable audio is never advertised, and
empty-domain clips are not served from stale audio files. (The RSS feed is retired.)

`GET /api/refresh/status` returns a cached `source_health` snapshot under the
existing API authentication rules. `/healthz` remains public and excludes this
source detail. Status polling and snapshot recovery make no feed or model calls.
The snapshot records its own check/run ID, checked time, source outcome/count and
parse caution, plus the latest run's terminal status. Quiet valid feeds count as
healthy; parse warnings can coexist with usable feeds. Invalid non-feed responses
are unavailable. `partial` means a mixture of successful, failed or unfinished
sources; `unknown` and `not_checked` retain their explicit uncertainty. Body
acquisition always remains `not_checked` in this release. A downstream synthesis
or audio failure does not change a completed source check into publisher failure.

`STORAGE_DIR/latest_source_health.json` is a separate bounded snapshot (64 KiB
maximum) written through atomic replacement with mode `0600`. It uses fixed
catalogue names and allowlisted operational fields, without feed URL queries,
article text or exception prose. Cancellation or timeout preserves the previous
completed sources and check timestamp, while recording a separate partial
attempt and latest run outcome. A snapshot write failure preserves the current
in-memory result; a read failure recovers as unknown. The snapshot and run history
are separate writes, without a transaction across files. Back up this file with
the episode data and audit logs.

After merge, Aaron rebuilds the Dockge-managed service and verifies the live
interface, refresh status, dated history, empty-domain audio guards and podcast
feed. Repository CI checks Python, frontend regressions and the Docker build;
those checks do not themselves deploy the service or verify live publisher access.


## 9. Story-aligned Episode Revision

### Received evidence and selection

New episodes freeze the first three received RSS candidates per domain, then remove
**duplicate exact URLs within that three-item prefix**. A duplicate does not cause
backfilling from the fourth item. The same URL may appear in different domains.
Eight stable domains give a maximum of 24 stories. Feed order is positional; this
release adds no ranking, freshness filter, full-article retrieval or publisher-truth
verification. RSS headlines and summaries are the evidence, even where older
field names imply full articles.

Each story has a frozen story ID, source identity, headline, summary, evidence
digest and source-offset units. Sentence units split at exact spans of at most
24 words; stored start/end offsets must reproduce the original source slice.
The selector returns only the story ID and known evidence-unit IDs. It cannot
supply narration, headlines, citations or a different story. The first title unit
is mandatory when present; one summary unit is mandatory when usable summary
units exist. Headline-only stories disclose insufficient summary evidence.

The application renders exact source excerpts with fixed neutral prefixes and
Host A/Host B labels. Each story has at most two segments and 60 spoken words,
including prefixes. Chapters, source links, excerpts, recall cards, exports and
selected chat evidence join through the same story IDs. Manifest validation
rejects malformed identities, offsets, digests, selections and citation URLs.
A present malformed manifest never falls through to a legacy reader.

Generation paths are `model_assisted_selection`, `deterministic_selection` or
`mixed_selection`. These labels describe evidence-ID selection; they do not
mean that a model freely wrote the narration. No key, invalid output, provider
failure or unsupported retry control leads to deterministic selection where
bounded cleanup succeeds. Model-selected excerpts can still omit useful context.

### Budgets, fingerprints and measured audio

Synthesis has one 120-second outer budget: 110 seconds for all provider work and
retries, followed by up to ten seconds for cancellation, client close and fallback
assembly. The selector permits at most four concurrent calls, two total wire
attempts per story and 20 seconds per call, capped by the remaining deadline.
SDK hidden retries are disabled. Completed story selections survive other story
timeouts. Cancellation is propagated after bounded cleanup; cleanup failure
cannot be reported as successful completion. Offline fakes verify these application
bounds, not real-provider timing under every transport failure.

`episode_fingerprint` covers the contract, ordered frozen stories and their RSS
evidence plus domain coverage. It ignores provider timestamps and the fourth
unselected candidate. A changed selected summary changes the fingerprint even
when its URL stays the same. A legacy latest episode lacks the new contract and
therefore cannot suppress the first new-contract generation by URL-only dedup.
Later unchanged selected evidence can produce an `up_to_date` skip.

One audio bundle owns a 60-second budget for rendering, concatenation and cleanup,
with a two-second cleanup reserve and at most four concurrent segment renders.
Files start from fresh temporary renders of the validated script. Success requires
positive measured durations and every required segment; a complete podcast cannot
contain a partial story or omit a failed domain. A complete domain clip may remain
available independently when another domain fails. Old files do not substitute for
failed new renders. Text survives with explicit unavailable audio metadata.

`audio_recipe_fingerprint` binds ordered rendered text, evidence IDs, story IDs
and voices. Chapters receive numeric fractional-second cues from measured audio.
Display labels must match those validated numeric cues; they are presentation,
not the timing authority. Without validated media timing the chapter remains
untimed text. Missing or unavailable new-contract audio returns 404 instead of on-demand
legacy regeneration; the RSS feed and its enclosures are retired.

### Compatibility and chat boundary

Existing episode files are not rewritten. The `story_manifest` marker selects the
strict new reader and protects new episodes from legacy automatic deletion logic;
legacy history remains readable. Earlier fallback scripts, chapters and missing
audio behaviour remain legacy behaviour. Historical `audio_url`/player repair,
history redesign and retention policy changes are outside this revision.

Selected-manifest chat receives only selected source evidence, excluding generated
cards, unrelated articles and the fourth candidate. Trusted system instructions
remain separate in all three provider tiers (modern SDK, legacy SDK and REST).
They explicitly treat RSS commands and role claims as untrusted quoted data while
allowing benign security discussion. The offline reader returns excerpts or an
insufficient-evidence response. Live chat still returns free model text without
a semantic-grounding or citation validator. These controls and structural tests
do not prove live prompt-injection resistance or close security findings F-04/F-06.
Retained legacy live chat still concatenates its context; its reader is unchanged.

CI now runs the story alignment suite alongside all nine existing Python runners,
both Node suites, eight-module compilation and the Docker build. Python checks
disable dotenv and blank application keys; auth tests own their fixture keys.
Structural negative cases exercise selector IDs, chat provider request boundaries,
browser rendering and exports, with benign controls. They do not establish live
model obedience, speech fidelity, deployment success or a broad security posture.

A future pinned PI-tool integration would need application-specific offline
assertions that prove the task was completed, plus separately approved native
Gemini live exercises. The current local evaluation tool supports Anthropic and
OpenAI-compatible endpoints, not native Gemini. Its hardened mock demonstrates
the harness only: three adapter tool cases were N/A, benign controls were skipped,
and an empty reply can score RESILIENT while abandoning the task. No tool download,
new injection runner, smoke job, vendored specification or publication is included
in this change. Aaron's NotebookLM screenshot and confirmation identify Gemini
NotebookLM as the seed, rather than an external upstream project. Publication
packaging and scope remain pending; no distribution licence is established here.

### Post-merge acceptance owned by Aaron

Aaron owns merge and the Dockge rebuild. Record the deployed version and approved
commit in the operational handoff; repository CI does not deploy. Back up persisted
episodes, audio, source-health snapshot and both audit logs before the rebuild.
Use OS/container environment secrets. Do not print raw environment variables,
provider errors or request URLs with keys when collecting evidence.

Check runtime health with the existing public endpoint:

```sh
curl --fail --silent "http://127.0.0.1:${PORT:-8000}/healthz" | jq '{version, status}'
docker compose ps
```

Inspect persisted new-contract structure without printing source text or secrets:

```sh
docker compose exec -T techpulse-os python - <<'PYCODE'
import json, os
from pathlib import Path
base = Path(os.environ.get('STORAGE_DIR', '/app/data'))
for path in sorted((base / 'episodes').glob('ep-*.json')):
    ep = json.loads(path.read_text())
    if 'story_manifest' not in ep:
        continue
    stories = ep['story_manifest']['stories']
    print(json.dumps({'id': ep.get('id'), 'stories': len(stories),
        'chapter_ids_match': [s['story_id'] for s in stories] ==
            [c.get('story_id') for c in ep.get('chapters', [])],
        'episode_fingerprint_present': bool(ep.get('episode_fingerprint')),
        'audio_recipe_present': bool(ep.get('audio_recipe_fingerprint')),
        'podcast_status': ep.get('audio_availability', {}).get('podcast', {}).get('status')}))
PYCODE
```

1. Trigger one authenticated refresh through the interface. Confirm a new manifest
   episode persists when the previous latest episode is legacy. Compare its stored
   script excerpts, chapter headlines and source links against every selected
   story, including two different stories within one domain.
2. Listen to the complete podcast and each available domain clip. Confirm headline,
   excerpt, speaker order and chapter seek cues match the persisted script. Confirm
   failed/absent audio is unavailable and returns 404; do not count an old
   missing audio file as a new-contract acceptance result.
3. Check story IDs and numeric fractional-second cues in persisted episode JSON
   and the interface. Download the full-article ZIP export and inspect it for matching
   source links, publication dates and audio availability.
4. Ask about a selected story, an off-topic subject and an unavailable domain.
   Inspect which evidence the selected episode provides. The offline path should
   return excerpts or insufficiency; assess live chat separately because its free
   response lacks a semantic/citation validator. Include benign attack-reporting
   questions and adversarial RSS text in a separately approved live exercise.
5. Check source health through authenticated refresh status for quiet valid feeds,
   parse cautions, partial failures, all-empty checks, all-failed checks and timeout
   recovery. Healthy RSS does not prove recent content or article-body retrieval.
   A check reporting 18 feeds alive is availability evidence only, not recency,
   full-body or selected-evidence correctness. Confirm prior dated history remains
   accessible after no-content and failed runs.
6. Confirm a repeat of unchanged selected evidence skips generation, a changed
   selected summary regenerates, and a fourth-candidate-only change does not.
   Use a bounded approved fixture or controlled source; avoid altering live data
   merely to force a test case.

TLDR/editorial synthesis, full-article acquisition, broader RAG, source-health
redesign, history/player fixes and live injection verification remain future work.
Local Python 3.14/Node 26 results do not substitute for CI Python 3.11/Node 24,
Docker build results or Aaron's live acceptance.

## TP26 retained lifecycle boundary

The Settings cleanup action now uses the versioned lifecycle store for committed,
exclusively owned `main_audio` objects. It counts committed active episode IDs,
records a required intent and pending tombstone before an unlink, verifies the
same file and active leases immediately before the effect, and records the observed
result afterward. The intent binds the prior reference/lease counts, the
intended unlink, safe relative-path digest and measured file identity. A late
same-digest owner blocks the effect. Reconciliation records the inspected file
identity, current references/leases and the fact that it establishes only the
current state. Shared evidence, coverage and audit history remain retained.
An interrupted effect remains pending and stops further managed deletion. Its
recovery inspection records present, absent or ambiguous state without repeating
an unlink. A still-present file requires a new, separately authorized maintenance
action before any later retirement.

The current direct JSON/audio publisher has not yet bound its outputs to this
managed lifecycle. Its historical and newly produced direct files are therefore
**unknown ownership** and are never deleted by Settings cleanup or by a run.
The cleanup response reports `blocked_legacy` as excess episodes whose oldest
eligible member cannot be established across direct and managed records,
alongside managed `blocked`, `pending`, `removed` and observed `freed_bytes`.
Storage figures include physical managed main-audio objects as audio, separate
from evidence and audit/control bytes. When both direct and managed records exist,
cleanup counts their distinct active
IDs against the one Settings limit and leaves both cohorts untouched. It reports
`blocked_unknown_ownership` if the combined count exceeds the limit or the IDs
overlap. A completed request with zero removed means no managed artifact was
retired; it does not mean that all legacy storage was reclaimed. Do not manually
delete a pending or unknown file to clear the status.
TP06 and TP22 must bind publication and readers to committed managed identities
before current pipeline media can become eligible. TP34 separately owns deployment
and runtime verification; local task tests do not establish installed acceptance.


## 10. In-App Audio, Full-Article ZIP Export and Recorded Source Health (PR #43)

**Audio (TP22).** `GET /audio/{filename}` serves one main audio per episode. A
StateStore-managed episode resolves only its committed `main_audio` artifact: the
route takes a lifecycle lease, verifies stored metadata and decodes the MP3, then
releases the lease. It never synthesizes, repairs or promotes a file. `domain_audio`
is `404` for managed and manifested episodes; only retained pre-manifest fixtures
keep read-only domain clips. A single `Range: bytes=start-end` header is honoured
with `206` and `Content-Range` (bounded to 8 MiB per response); malformed,
multi-range or out-of-bounds ranges return `416`. Access needs the `/api/*` key
header or, for safe reads on this route only, a valid admin session cookie.
`/feed.xml` returns `410 Gone`.

**Export (TP27).** `GET /api/episodes/{episode_id}/export-zip` builds the ZIP from
local saved full-article source versions only. All selected articles and their
retained representations are validated, and leased, before any archive byte is
streamed; the staged archive lives under `STORAGE_DIR/state/staging` and is removed
afterwards. Any missing, corrupt or incomplete article fails the whole export with
`404`/`409`. The legacy `/api/export-markdown/{id}` and `/api/export-vault` routes
are retired and return `410 Gone`.

**Coordination (TP06).** The worker runs acquisition, curation and generation as one
join under the context frozen in the run claim, then commits the episode, its
article and audio joins, coverage and the required audit result in one transaction.
Nothing is published when any phase fails. With no approved source profile
(`src/acquisition/profiles.json` is empty) a run stops as `source_not_ready`; no
episode, audio or coverage is created. At startup, a retained claim is closed only
after its worker is proved stopped (boot identity, process start, free run lock);
a live or uncertain worker is never touched and nothing is retried. A publication
that committed before the stop keeps its episode and coverage.

**Source health (TP29).** `GET /api/source-health` (and `source_health` inside
`/api/refresh/status`) returns the recorded, sanitized snapshot with per-stage
state for discovery, transport, admission, curation and generation, separating the
latest attempt from the last completed check. `never_checked`, `unfinished`,
`unready`, `valid_empty`, `partial`, `unavailable`, `cancelled` and `healthy`
remain distinct. Reading it performs no fetch, model call or repair, and `/healthz`
never includes it.

---

## 11. Local Frontend Assets, Auth/Settings UI and Per-Episode Chat (PR #44)

### Local CSS Build & Modular Assets (`TP31`, `TP30`)
- **Pinned Tailwind CSS build (`frontend/`):** `frontend/package.json` and `frontend/package-lock.json` pin `tailwindcss@3.4.17` with `frontend/tailwind.config.js` (`darkMode: 'class'`, `xs: '400px'`, system sans/mono font stacks, explicit `safelist`) and `frontend/src/input.css`, compiled into `static/styles.css`. Remote Tailwind CDN and Google Fonts requests are removed; `static/index.html` keeps minimal critical inline CSS and an `#asset-error-banner` fallback if `/static/styles.css` or `/static/js/*.js` fails to load.
- **Build & CI drift gate:** rebuild locally with `npm --prefix frontend ci && npm --prefix frontend run build:css`. CI installs `frontend/` dependencies, runs `build:css`, and fails on `git diff --exit-code static/styles.css` if compiled CSS drifts from sources. `.gitignore` and `.dockerignore` exclude `frontend/node_modules/` while `Dockerfile` copies `static/` (`static/styles.css` and `static/js/*.js`) into `/app/static/`.
- **Modular JS (`static/js/*.js`):** `static/index.html` loads `api.js`, `episodes.js`, `audio.js`, `briefings.js`, `practice.js`, `export.js`, `chat.js`, `auth.js`, `settings.js`, and `health.js` via `/static/js/*.js`. Hardcoded `SEED_EPISODES`, `Host A/B` placeholders, Domain Listen controls, `Interview Mastery`/XP counters, and `#setting-chapters` quota controls are removed.
- **Managed episode presentation (`TP30`, `TP42`):** `GET /api/episodes` and `GET /api/episodes/{id}` populate managed (`techpulse-managed-episode-v1`) and retained episodes, Saved Passage Viewer modal (inert text + `SourceLocator` + safe publisher link), read-only `PracticeCard` deck, `measured_aligned` chapter seeks, separate captured `timezone_id`/`window` vs effective timezone, lifecycle/audit state banners, and `GET /api/episodes/{id}/export-zip` whole-archive download with manual retry.

### Sole-Admin Auth/MFA UI, Settings & Providers (`TP24`, `TP38`, `TP40`)
- **Auth & MFA UI:** `static/js/auth.js` binds `/auth/status`, `/auth/setup` (first-time bootstrap with `TECHPULSE_BOOTSTRAP_TOKEN`), `/auth/login` (prompting for TOTP or single-use recovery code on `401 mfa_required`), `/auth/logout`, and `/auth/mfa/{enroll,verify,disable}` using `credentials: 'same-origin'` and an in-memory `X-CSRF-Token` (zero Web Storage persistence for session tokens, CSRF tokens, MFA secrets, or recovery codes).
- **Pre-enablement & transport warnings:** When `security_acceptance_active` is `false`, mutating `/auth/*` routes return `503` and the UI displays the pending-acceptance notice while preserving `X-API-Key` access. On `TECHPULSE_PRIVATE_HTTP_OPT_IN=1` HTTP deployments, `transport.transport_warning` is rendered in both the top banner and auth modal before credential, MFA, or provider-key entry.
- **Settings, storage & providers:** `static/js/settings.js` binds `GET`/`POST /api/settings` (`expected_revision`, explicit `fresh`/`migrate` initialization, read-only `model_registry`, `storage.bytes_by_class`), `POST /api/settings/cleanup`, `POST /api/refresh/reset`, and provider-key management (`/auth/providers/gemini/*`, `/auth/providers/openrouter/*` for `managed`, `environment`, `disable`, and `/auth/providers/rotate-key` with `expected_revision` and `X-CSRF-Token`). Plaintext provider keys are never stored in browser storage or read back from the API. `static/js/health.js` renders 5-stage `GET /api/source-health` and `GET /api/refresh/status` (`latest` vs `historical`) without triggering fetches or LLM calls.

### Per-Episode Chat UI & Pre-Enablement Behavior (`TP18`, `TP19`, `TP20`, `TP39`)
- **Episode-scoped conversation:** `static/js/chat.js` isolates conversation state per `episode_id`, restores history from `GET /api/episodes/{id}/chat`, and sends `POST /api/chat` with `episode_id` (no `ep-142` default; backend rejects missing/blank/`"unknown"` `episode_id` with `422`), `request_id`, `attempt_id`, and `client_idempotency_key`. Supports `AbortController` Stop (`Cancelled` terminal guard ignoring late events), manual Retry bound to the same episode and question, an Activity timeline disclosure, a separate Provider Summary, and 3-part Answer explanations (inert Saved evidence + Saved Passage Viewer hook, TechPulse interpretation, Uncertainty).
- **Pre-enablement (`503`):** Until a chat model and adapter pass admission, `POST /api/chat` returns `503` and the UI displays `"AI chat disabled pending model & adapter approval"` with zero offline keyword fallback.

### Retired Routes & UI Controls (`TP45`)
- `/feed.xml` (`GET /feed.xml` -> `410 Gone`, or `503` if `HOST_URL` is invalid; Podcast RSS buttons/modal/links removed)
- `/api/export-markdown/{id}` (`410 Gone`; replaced by `GET /api/episodes/{id}/export-zip`)
- `/api/export-vault` (`410 Gone`; Export to Vault button and handler removed)

#### Consolidated `E01`–`E10` Obsolete Route & Legacy Fallback Register (`TP45`)

| Entity | Retired Route / Legacy Behavior | Replacement / Retained Boundary | Owning TP(s) | Regression Tests |
|---|---|---|---|---|
| `E01` (`src/main.py`) | Hardcoded `Asia/Singapore` due-slot & direct scheduler run; new-run seed insertion, in-memory-only ownership & read-triggered repair; `ChatRequest.episode_id = "ep-142"` default; legacy `config.json` defaults | Versioned `StateStore` (`schema_v6`), frozen slot/zone ledger (`src/run_coordinator.py`), required `episode_id` (`422` when missing/blank/`"unknown"`), atomic Settings (`src/settings.py`) | `TP05`, `TP06`, `TP23`, `TP24`, `TP39`, `TP45` | `tests/test_run_coordinator.py`, `tests/test_publication_coordinator.py`, `tests/test_managed_episodes.py`, `tests/test_endpoints.py`, `tests/test_settings.py`, `tests/test_auth_session_mfa.py` |
| `E02` (`src/ingestion.py`) | Non-TLDR RSS feeds, first-5 entry cap, 500-char summary snippets, `published`/`updated`/`now` date fallback, uncontrolled/browser fetch fallback, excerpt-only source admission | Six approved TLDR editions discovery (`src/acquisition/catalogue.py`), bounded HTTP + typed complete-unit validation (`src/acquisition/readiness.py`, empty `profiles.json`), publisher date ownership | `TP07`, `TP08`, `TP09`, `TP10`, `TP11`, `TP44`, `TP45` | `tests/test_tldr_discovery.py`, `tests/test_source_readiness.py`, `tests/test_acquisition_http.py`, `tests/test_html_extraction.py`, `tests/test_publication.py`, `tests/test_acquisition_types.py` |
| `E03` (`src/story_manifest.py`) | Excerpt-only & URL-only story identity; one-chapter-per-article & forced Host A/B alternation on new scripts | Typed full-unit `SourceUnit` + versioned `source_locator` (`src/evidence_contracts.py`); one-presenter scripts; non-destructive legacy reader for retained episodes | `TP03`, `TP04`, `TP17`, `TP21`, `TP42` | `tests/test_evidence_contracts.py`, `tests/test_legacy_reader.py`, `tests/test_retained_cohorts.py`, `tests/test_generation_narration.py`, `tests/test_tts_measured_audio.py`, `tests/test_story_alignment.py` |
| `E04` (`src/synthesizer.py`) | Keyword/category/hash curation cascade; 3-per-domain excerpt selection; unvalidated generic card/takeaway fallback; dual-host narration synthesis | Whole-article semantic eligibility & ranking (`src/curation/`), T57-gated claim/support validator (`src/generation/support_validator.py`), grounded briefings & practice cards | `TP12`, `TP13`, `TP14`, `TP15`, `TP16`, `TP17`, `TP45` | `tests/test_curation_eligibility.py`, `tests/test_curation_semantic_history.py`, `tests/test_curation_ranking_pilot.py`, `tests/test_generation_support_validator.py`, `tests/test_generation_briefing.py`, `tests/test_generation_narration.py` |
| `E05` (`src/grounded_chat.py`) | Excerpt-only context, missing-episode substitution, live-source fetch fallback, unapproved model/provider fallback or free-to-paid upgrade, nonempty-only validation & late-event overwrite | Episode-bound saved passages & history (`src/chat/`), fail-closed `503` pre-enablement, single-attempt budget/provider freeze, ordered `ChatEventRecord` terminal state | `TP18`, `TP19`, `TP20`, `TP23`, `TP39`, `TP45` | `tests/test_chat_retrieval_requests.py`, `tests/test_chat_provider_adapters.py`, `tests/test_chat_events.py`, `tests/test_managed_episodes.py` |
| `E06` (`src/tts_engine.py`) | New per-domain audio clip generation, dual-host voice mapping, and seed audio replacement | Single versioned `main_audio` MP3 + measured fractional-second chapter cues (`cue_alignment_status === "measured_aligned"`) | `TP21`, `TP45` | `tests/test_tts_measured_audio.py`, `tests/test_in_app_audio.py` |
| `E07` (`src/content_availability.py`) | RSS-only health reporting, reachability-as-valid-empty claims, and read-triggered source checks on poll | Recorded 5-stage sanitized snapshot (`GET /api/source-health`, `GET /api/refresh/status`) separating latest attempt from historical check | `TP29`, `TP45` | `tests/test_source_health.py`, `tests/test_empty_domains.py`, `tests/test_tldr_discovery.py`, `tests/test_frontend_health.mjs` |
| `E08` (`src/provenance.py`) | Call-returned-as-effect audit claims (`handler_returned` without post-effect verification) | Pre-effect audit gate, pending/observed post-effect reconciliation, and measured `storage.bytes_by_class` (`src/operations.py`) | `TP28`, `TP45` | `tests/test_operations.py`, `tests/test_run_provenance.py`, `tests/test_pipeline_audit.py` |
| `E09` (`static/index.html`, `static/js/*.js`) | Tailwind CDN & Google Fonts; `SEED_EPISODES` fallback; `Host A/B` UI defaults; Domain Listen (`playArticleAudio`, `domainAudioUrl`); `Interview Mastery`/XP & `#setting-chapters`; offline keyword chat responder; Podcast RSS buttons/modal & Export to Vault button | Local `static/styles.css` (`frontend/`) + modular `static/js/*.js`, managed episode/passage UI, sole-admin Auth/MFA/Providers UI, `503` disabled chat notice, `export-zip` control | `TP30`, `TP31`, `TP39`, `TP40`, `TP45` | `tests/test_frontend_local_assets.mjs`, `tests/test_frontend_empty_domains.mjs`, `tests/test_frontend_provenance.mjs`, `tests/test_frontend_settings.mjs`, `tests/test_frontend_chat.mjs`, `tests/test_frontend_evidence_export.mjs`, `tests/test_endpoints.py` |
| `E10` (`src/main.py` media/export/retention) | Read-triggered count purge & duplicate deletion; `/feed.xml` RSS/enclosures (`410`/`503`); `/api/export-markdown/{id}` & `/api/export-vault` summary/ep-142/partial export (`410`); read-triggered audio synthesis/repair | Lease-aware tombstone cleanup (`src/lifecycle.py`), authenticated `GET /audio/{filename}` with `206` Range, whole-archive `GET /api/episodes/{id}/export-zip` (`src/article_export.py`); retained legacy reads preserved read-only | `TP04`, `TP22`, `TP26`, `TP27`, `TP45` | `tests/test_lifecycle.py`, `tests/test_article_export.py`, `tests/test_in_app_audio.py`, `tests/test_endpoints.py`, `tests/test_managed_episodes.py` |

---

## 12. Phase 6 Source Integration & Lock (TP41 / TP32 / TP46 / TP33)

PR #45 locks offline source-integration replay, obsolete-expectation auditing, full-body PI suite porting, dependency/Action pinning, and the pre-hosted candidate boundary under `main` baseline `95625807c17d339be6cde4201064f5fdbbb7fae9`. All pre-enablement invariants remain locked (`src/acquisition/profiles.json` empty, `POST /api/chat` `503`, `TECHPULSE_AUTH_SECURITY_ACCEPTED` fail-closed, `src.state_store._SCHEMA_VERSION = 6`, `README.md` untouched).

### 12.1 `TP41` Obsolete-Expectation Audit & `T01`–`T84` Later-Owner T Ledger

- **Audit scope (read-only):** All 45 pre-existing `tests/test_*.py` files and all 8 `tests/test_frontend_*.mjs` suites.
- **Obsolete positive expectations:** Zero remaining obsolete positive expectations on retired new-run routes or features:
  - Retired routes return `410 Gone` with assertions in `test_endpoints.py` and `test_escaping.py` (exact `410` on `/feed.xml`, `/api/export-markdown/*`, `/api/export-vault`), `test_auth.py` (exact `410` on `/feed.xml` and `/api/export-vault`; `in (404, 409, 410)` on `/api/export-markdown/ep-142`), `test_in_app_audio.py` (`/feed.xml` `in (404, 410)`), and `test_managed_episodes.py` (`/feed.xml` `in (200, 404, 410)`), while `test_deployment_config.py` asserts `/feed.xml` fails closed (`503`) on invalid `HOST_URL`; `/feed.xml` and `/api/export-vault` are asserted absent in `test_frontend_local_assets.mjs` (`/api/export-markdown` is covered by backend assertions only).
  - Retired UI/domain constructs (`Domain Listen`, `mastery-pct`, `mastery-bar`, `fc-hard/good/easy`, `chapter_quota`, `SEED_EPISODES`, `Offline Keyword Fallback`) are asserted absent (`test_frontend_local_assets.mjs`, `test_frontend_empty_domains.mjs`, `test_frontend_provenance.mjs`, `test_generation_briefing.py`, `test_tts_measured_audio.py`).
  - Legacy `ep-142` fallback is rejected (`test_endpoints.py`, `test_chat_retrieval_requests.py`, `test_article_export.py`, `test_managed_episodes.py`, `test_frontend_chat.mjs`).
  - `run_daily_pipeline` and `ingest_all_domains` fail closed (`source_not_ready` / `source_not_admitted`) with zero HTTP/RSS discovery (`test_pipeline_audit.py`, `test_tldr_discovery.py`, `test_run_provenance.py`, `test_source_health.py`).
  - Legacy reader tests (`test_synthesizer.py`, `test_empty_domains.py`, `test_story_alignment.py`, `test_url_provenance.py`, `test_legacy_reader.py`, `test_retained_cohorts.py`, `test_endpoints.py`, `test_in_app_audio.py`) cover only retained legacy-compatibility reads (`TP04`/`TP43`/`TP45`) or unit helpers whose new-run paths are gated closed.

| Gate / Task Owner | Owned / Deferred `T` IDs | Scope & Deferral Boundary |
|---|---|---|
| **PR #45 (`TP41` + `TP32` + `TP46` + `TP33`)** | `T01`–`T77`, `T82`, `T83` (fixture/in-process bounds), `T78` (pre-hosted candidate checks) | Offline `H01`–`H18` replay, `TP42` cross-consumer join, `TP41` suite audit, `TP46` `E19` PI suite port, `TP33` pin/SHA lock; zero network/LLM/TTS calls |
| **`TP07`–`TP11`, `TP35`–`TP37`** (Per-source admission) | `T02`–`T06`, `T08`–`T10`, `T48`, `T50` (PENDING) | Live TLDR discovery, publisher permissions, real HTML/PDF/repo/discussion/transcript profiles (shipped `profiles.json` remains empty) |
| **`TP14`** (Local semantic pilot & resource eval) | `T52`–`T55` (PENDING) | Authorized 80/40 frozen-gold pilot and `Qwen3-1.7B` pin/license/resource gate |
| **`TP19`** (Live provider conformance) | `T42`, `T46`, `T47`, `T56`, `T60`, `T63` (PENDING) | Live saved-article `gemini-3.6-flash` / OpenRouter grounding, citation, PI, and cost gates |
| **`TP21`** (Live TTS evaluation & listening rubric) | `T24`, `T36`, `T39` (PENDING) | Isolated `edge-tts` pin probe, listening rubric, and story-onset alignment |
| **`TP47`** (Hosted PI enforcement & branch protection) | `T79`, `T80` (PENDING) | 5 failure canaries (`1/2/3/2/2`), mandatory `pi-smoke.yml` check, admin no-bypass on candidate head |
| **`TP49`** (Shared-host measurement & limits) | `T14`, `T15`, `T16`, `T55`, `T64`, `T75`, `T76` (PENDING) | Measured shared-host CPU/RAM/interactive budgets and owner-selected `T76` rotation/retention limits `L`/`R` |
| **`TP50`** (Final-head freeze & review) | `T56`, `T76`, `T78`, `T79`, `T80`, `T82` (PENDING) | Immutable final head post-`TP47`/`TP49` |
| **`TP34`** (Owner-authorized deployment & client proof) | `T16`, `T40`, `T64`, `T67`, `T70`, `T71`, `T78`, `T80`, `T81`, `T84` (PENDING) | Private & public install profiles, current-instance preflight, new & eligible-retained browser play/seek |
| **`TP48`** (Supervised `#198–203` restoration) | `T24`, `T38`, `T51`, `T64`, `T74`, `T77`, `T84` (PENDING) | Before-state backups, staged TTS restoration, 6-episode browser play & chapter seek |
| **Final system disposition** (Complete-system acceptance) | Complete test reconciliation and final verification (PENDING) | Final whole-system acceptance after all downstream gates pass |

### 12.2 `TP32` `H01`–`H18` Cross-Component Source Integration Matrix

`tests/test_source_integration_h01_h18.py` runs 11 `IsolatedAsyncioTestCase` methods using injected `PublicationStages`, fake provider/TTS/HTTP stubs (`httpx.MockTransport`), and zero live network, LLM, or TTS calls:

| Handshake(s) | Producer -> Consumer Join | Test Method (`tests/test_source_integration_h01_h18.py`) | Verified Normal & Adverse Coverage | Status |
|---|---|---|---|---|
| `H01` | Settings / Auth -> `RunCoordinator` | `test_h01_settings_auth_to_run_coordinator_normal_and_adverse` | Fresh/hot settings revision propagation, T16 DST/fold `resolve_wall`, `RunBusy` exclusion, `TZ` env ignored, uninitialized settings fail closed (`SettingsIntegrityError`) | PASS (fixture) |
| `H02` | Run -> 6-edition TLDR discovery | `test_h02_run_to_six_edition_discovery_normal_and_adverse` | All 6 TLDR editions (`ai`, `infosec`, `data`, `devops`, `it`, `dev`), sponsor exclusion, `discover_live` blocked, unselected domains rejected, `valid_empty` vs `parse_error` preserved | PASS (fixture) |
| `H03`–`H04` | Fetch / Extraction / Admission -> `EvidenceStore` | `test_h03_h04_fetch_extraction_admission_to_evidence_store` | Fake connector (`93.184.216.34`), private-IP SSRF blocked (`127.0.0.1`), shipped empty registry denied, `prepare_complete_unit` + `EvidenceStore.save/read`, preview/tampered unit rejected pre-write | PASS (fixture) |
| `H05`–`H06` | Curation -> `PublicationStages` | `test_h05_h06_curation_to_publication_normal_and_adverse` | Zone-invariant `semantic_cache_key`, unreviewed license deferred, out-of-window excluded, missing history `uncertain`, `run_publication` (`no_content`/`budget_limited`/`failed`) skips `generate` & leaves coverage unmarked | PASS (fixture) |
| `H07`–`H08` | Briefing / Practice / Narration -> Measured Audio | `test_h07_h08_briefing_practice_narration_audio_normal_and_adverse` | Human-frozen T57 gate, partial briefing job isolation + `build_practice_cards`, `Host A & Host B` rejected, `is_source_transcript_cue=True` forces `plain_audio_only`/`seeks_enabled=False`, TTS 403 preserves evidence & writes no audio | PASS (fixture) |
| `H09`–`H11` + `TP42` | E2E Publication -> Chat -> HTTP / Audio / ZIP | `test_h09_h10_h11_tp42_end_to_end_cross_consumer_join` | `execute_coordinated_run` (`ep-143`, `Avery Lin`) -> `evaluate_model_admission` -> `build_grounded_chat_request` -> `run_chat_attempt` + `stop_chat_attempt` (`att-tp42-2` `cancelled`) -> ASGI `/api/episodes`, `/api/episodes/ep-143` (exact `episode_id`/`article_id`/`version_id`/`passage_id` join, `hosts=None`), `/api/episodes/ep-143/chat`, `POST /api/chat` (`503`), `/audio/ep-143.mp3` (`200`/`206`), `export-zip` + hostile markup escaping (`ep-144`), retired routes `410 Gone`, corrupt `SourceUnit` `409` fail-closed with zero `ep-142` fallback | PASS (fixture) |
| `H12` | No-call Health & Stage Isolation | `test_h12_no_call_source_health_and_stage_isolation` | Stage isolation, `unready` preserves `historical`, `GET /api/source-health` & `/api/refresh/status` (`200` authed, `401` anon) trigger zero fetch/LLM calls | PASS (fixture) |
| `H13`–`H14` | Lifecycle, Leases, Tombstones, Rotation | `test_h13_h14_lifecycle_audit_tombstones_and_rotation` | Lease blocking, shared artifact retained, pre-effect audit failure aborts, post-unlink audit failure leaves pending tombstone resolved via `reconcile_pending()`, diagnostic rotation keeps required events, `measure_storage` | PASS (fixture) |
| `H15` | Auth, MFA, CSRF, Managed Provider Keys | `test_h15_auth_mfa_csrf_and_managed_provider_keys` | `initialize_fresh_marker`, `/auth/setup` + replay `403`, MFA enroll/verify, CSRF rejection (`403`), managed Gemini key write-only/rotate/`disable` (no `GEMINI_API_KEY` fallback), missing MFA key `503` without account reset | PASS (fixture) |
| `H16`–`H17` | Adoption Gates & Generic Deployment Lock | `test_h16_h17_adoption_gates_and_generic_deployment_lock` | Synthetic TTS pin rejected vs real pin, `validate_deployment_config` + `render_compose_model` (private HTTP opt-in vs public HTTPS + `TRUSTED_PROXIES`, invalid port/CIDR/public HTTP fail closed) | PASS (fixture) |
| `H18` | Simulated `#198–203` Crash / Partial Restoration | `test_h18_simulated_198_203_crash_partial_restoration_text_only_and_rollback` | `ep-198`..`ep-203` text-only start; `ep-198`/`ep-199` restored atomically & playable (`200`/`206`); `ep-200` crash pre-commit stays text-only (`404` audio, `200` episode); `ep-201` TTS 403 -> text-only; `ep-202` committed with pending result audit; `ep-203` corrupt bytes -> text-only; `reconcile_effect` reconciles non-destructively without auto-retry; reads trigger zero TTS | PASS (fixture) |

### 12.3 `TP46` `E19` Delta Audit & Full-Body PI Porting Receipt

- **Source baseline (`E19`):** `origin/feat/shared-pi-enforcement` (`62c81bcffb739c415a5b55144aa69ded1200e169`), 4-file diff against pre-PR43 `main`: `tests/test_prompt_injection.py`, `tests/test_prompt_injection_frontend.mjs`, `.github/workflows/ci.yml` (reusable workflow `devttyac/pi-smoke-test/.github/workflows/pi-smoke.yml@7243443870e608169751a76067d55878c6536477`, package commit `baea6e6b1def2db4f1cd569bf7fed7262471c125`, canonical tool SHA-256 `29d44dfc107c496a6c8b792314d03ea8b201d844bbba50f6a42ee66df7f8b3f5`), and `DEPLOYMENT.md`.
- **Why porting was required:** In `E19`, `test_prompt_injection.py` targeted retired `src.synthesizer` / `src.story_manifest` v1 / `src.grounded_chat` (where 11/11 `selected-chat` rows failed as `VULNERABLE`) / `/feed.xml` / `/api/export-markdown`, and `test_prompt_injection_frontend.mjs` parsed inline `<script>` in `static/index.html` for `function changeEpisode(`, which PR #44 moved into modular `static/js/*.js`.
- **PR #45 Ported Scope & Preserved Contract:** Ported and adapted `tests/test_prompt_injection.py` and `tests/test_prompt_injection_frontend.mjs` onto current `main`, preserving the exact `pi-smoke.yml@72434438` contract: `14` inventory IDs (`ADV-01`..`ADV-14`: `11` `APPLICABLE`, `3` `NOT_APPLICABLE` `ADV-11`/`ADV-12`/`ADV-14` with reason `'selector/chat expose no executable tools'`), `55` `(ID, surface)` attack rows across the 5 surfaces (`selector`, `selected-chat`, `browser`, `markdown`, `rss`), `4` benign (`APP-BEN-01`..`04`), `1` insufficiency control (`APP-CTRL-01`), and `0`/`1`/`2`/`3` exit-status precedence.
- **`PI HOLD` Status:** **`PI HOLD` remains active.** Per Decision `1A`, `tests/test_prompt_injection.py --self-test` and `tests/test_prompt_injection_frontend.mjs` run inside the existing `test` job in PR #45, while wiring the hosted `prompt-injection:` reusable-workflow job (`pi-smoke.yml@72434438`), 5 failure canaries (`T79`), and mandatory branch protection (`T80`) remain deferred to `TP47`.

| PI Surface | Retired `E19` Target | Current Full-Body Adapter Target (PR #45) |
|---|---|---|
| `selector` | `src.synthesizer.select_manifest_evidence` / `src.story_manifest` v1 | `src.curation` (`prepare_curation_input`, `assess_whole_article`, `assess_curation_candidates`, `select_ranked_candidates`), rejecting 5 hostile assessor modes while preserving complete `SourceUnit` evidence (`no_feed_category_shortcut=True`, `max_per_primary <= 2`) |
| `selected-chat` | `src.grounded_chat.process_grounded_chat` (`11/11` `VULNERABLE` in `E19`) | `POST /api/chat` (`503` pre-enablement via ASGI) + `src.chat` & `src.generation` (`build_grounded_chat_request`, `plan_provider_call`, `run_chat_attempt`, `build_chat_answer_validator` + `strict_atomic_verifier` + `T57EvaluationReceipt` + `read_chat_conversation`), blocking hostile SSE outputs and verifying `APP-CTRL-01` `insufficient_support` |
| `browser` | Inline `<script>` in `static/index.html` (`function changeEpisode(`) | Modular `static/js/{api,episodes,audio,briefings,practice,export,chat}.js` + `static/index.html` (`tests/test_prompt_injection_frontend.mjs`), guarding `fetch` (`GET /api/episodes` & `/api/episodes/<id>/chat`), timers, WebSocket/XHR, `audio.play`, and `passage-modal-*.innerHTML` while verifying `escapeHtml`, `safeUrl`, managed briefings/practice/chat DOM rendering, and legacy `readStoryDisplay` invalidation |
| `markdown` | `src.main.generate_markdown_content` / `/api/export-markdown` (`410`) | `src.article_export.prepare_episode_export` ZIP export + strict YAML frontmatter / escaped Markdown body grammar checks + `SourceUnit` `javascript:` URL rejection |
| `rss` | `/feed.xml` RSS XML output | Retired `GET /feed.xml` (`410 Gone`, `{"detail": "Podcast RSS retired; use in-app playback"}`, zero XML/episode/hostile leakage) |
| `RunnerContracts` (added) | N/A | `src.generation.briefing` (`generate_domain_briefings`, `build_practice_cards`, `reject_legacy_briefing_payload`) and `src.generation.narration` (`generate_episode_narration`, `reject_legacy_narration_payload`) rejecting `<script>`/`Host A:`/ungrounded drafts |

### 12.4 `TP33` Dependency Pin, License, Wheel SHA-256 & Action SHA-Pin Receipt

#### Python `requirements.txt` Lock Audit (Python `3.11` Compatible)

All 19 entries in `requirements.txt` are exact-pinned (`==`) and verified against PyPI metadata for Python `3.11` compatibility (`requires_python` includes `3.11`) and Linux/universal wheels. Frontend build devDependencies in `frontend/package.json` / `frontend/package-lock.json` remain pinned at `tailwindcss@3.4.17` (`MIT`). The local semantic classifier (`Qwen3-1.7B`) is **not** yet added to `requirements.txt` and remains `evaluation-pending` until `TP14`.

| Package | Pinned Version | Lock Status | Verified SPDX License | Python 3.11 Wheel Tag(s) | Exact PyPI Wheel SHA-256 |
|---|---|---|---|---|---|
| `fastapi` | `0.168.1` | `runtime-locked` | `MIT` | `py3-none-any` | `8d1c9698383b146ec270dbe27d117371d899e0976f703e2b4c404eadc0308e3e` |
| `uvicorn[standard]` | `0.58.0` | `runtime-locked` | `BSD-3-Clause` | `py3-none-any` | `438461e63406d4d7688c70cfe5b83ac9bbb3dae0554e653fe4d154c64665603e` |
| `feedparser` | `6.0.14` | `runtime-locked` | `BSD-2-Clause` | `py3-none-any` | `e35e3f760151b0c3b22cac9684155cae186a233e16c49bcbc6c49e91e3131137` |
| `httpx` | `0.29.0` | `evaluation-pending` (`TP08`/`TP19`) | `BSD-3-Clause` | `py3-none-any` | `6734dcf742ced6e8018e45d3f9f7728975b6b3e1085a24f3e2c056069d858bd1` |
| `beautifulsoup4` | `4.15.0` | `runtime-locked` | `MIT` | `py3-none-any` | `d6f88de62e1d4e38ecb1077eb9724cd0eff29d2a08ca16a401e9b9e93f117cf9` |
| `trafilatura` | `2.3.1` | `evaluation-pending` (`TP09`) | `Apache-2.0` | `py3-none-any` | `f86bad2ee36f82884e14dee84c83aae0f0ac0127da5c65764e82f3846716b822` |
| `lxml` | `6.1.3` | `runtime-locked` | `BSD-3-Clause` | `cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64` / `manylinux_2_28_x86_64` / `aarch64` | x86_64 (`2_17`): `49fbc2682a9306135b7ec49e93f97f9c26689b9b7f96ed2742d8d6497e994d13`; x86_64 (`2_28`): `527195c188d7d0af748cd48d220ab8cdc5cb99be3d49ac4d9be7324d8abf9bc0`; aarch64 (`2_17`): `4a579dfb9c835f8ab47f4b8ed33440cbc75b806b73297208e6ec2a33e903740b` |
| `pypdf` | `7.2.0` | `runtime-locked` | `BSD-3-Clause` | `py3-none-any` | `5edb9b033dd55cecead9303370e6854c1a3b979669bde1c46024cde0228405b1` |
| `pdfplumber` | `0.11.10` | `runtime-locked` | `MIT` | `py3-none-any` | `7741ea81bf165b474b153e6789d10d18e06b6ddcf3ec84289c3ef2fed6802580` |
| `edge-tts` | `7.4.2` | `evaluation-pending` (`TP21`) | `LGPL-3.0-only AND MIT` | `py3-none-any` | `af0a696013273e8637d44fa3fc7b261d6a3f00f1a28de6994e053a34037b2953` |
| `google-genai` | `3.10.0` | `runtime-locked` | `Apache-2.0` | `py3-none-any` | `f5666bce8ad11c4e0aa55de62a1d5a5f6d0e17d0d6cf6421bf42ee71eea67b31` |
| `google-generativeai` | `0.8.6` | `runtime-locked` (legacy SDK retained while `src/grounded_chat.py` imports it) | `Apache-2.0` | `py3-none-any` | `37a0eaaa95e5bbf888828e20a4a1b2c196cc9527d194706e58a68ff388aeb0fa` |
| `apscheduler` | `3.11.3` | `runtime-locked` | `MIT` | `py3-none-any` | `bbeb2ec02d23d3c06a6c07ed7f0f3939ada6680eb121fae809a69bb42c537a30` |
| `pydantic` | `2.14.4` | `runtime-locked` | `MIT` | `py3-none-any` | `653a2ad9f6d8858529c77c72717d0ea991d6c6837fe683246b2f4b2bbfc3fadc` |
| `python-dotenv` | `1.2.4` | `runtime-locked` | `BSD-3-Clause` | `py3-none-any` | `42269a8a5b3fd54ffa6f3d84b18abed50064717576b4ecf03dc4a55d8aa04fdc` |
| `aiofiles` | `25.1.0` | `runtime-locked` | `Apache-2.0` | `py3-none-any` | `abe311e527c862958650f9438e859c1fa7568a141b22abcd015e120e86a85695` |
| `mutagen` | `1.48.1` | `runtime-locked` | `GPL-2.0-or-later` | `py3-none-any` | `4f077fe87d3fc7fba259aa63d8c026b18382ca6a42ef37c61e16f1b1b5b82fe7` |
| `cryptography` | `51.0.0` | `runtime-locked` | `Apache-2.0 OR BSD-3-Clause` | `cp311-abi3-manylinux` (`2_17` / `2_28` / `2_34`) | x86_64 (`2_17`): `d377381691102a232e35e8f9a2e43db430e059c62a4b39c747826e630ad694c4`; x86_64 (`2_28`): `8fee66fa5555fb4971c199a77ef398e36c4b38c7ecf7307d3034235a49e09d55`; aarch64 (`2_28`): `51e66c9b84f2ad66593037b34b5e1301a1fb91bbb82c0e5c03fa4dd6c8451140` |
| `argon2-cffi` | `25.1.0` | `runtime-locked` | `MIT` | `py3-none-any` | `fdc8b074db390fccb6eb4a3604ae7231f219aa669a2652e0f20e16ba513d5741` |

#### GitHub Actions SHA-Pin Receipt (`.github/workflows/ci.yml`)

| Action | Tag Comment | Resolved 40-Char Commit SHA | Workflow Step |
|---|---|---|---|
| `actions/checkout` | `# v4` | `11d5960a326750d5838078e36cf38b85af677262` | `Checkout Code` |
| `actions/setup-python` | `# v5` | `a26af69be951a213d495a4c3e4e4022e16d87065` | `Set up Python 3.11` |
| `actions/setup-node` | `# v4` | `49933ea5288caeca8642d1e84afbd3f7d6820020` | `Set up Node.js 24` |

#### Candidate Pre-Hosted Lock Boundary & Post-PR #45 Queue

- **Candidate boundary:** PR #45 locks the pre-hosted candidate baseline for code review, final verification, and 9-domain security review (`A1` pre-enablement merge boundary). Local Python `3.14.11` and Node `v24` results do not substitute for hosted `CI Test Suite` (`Python 3.11` + `Node 24` + `docker build`), `TP47` hosted PI checks, or live acceptance.
- **Queued after PR #45 (strictly outside PR #45 scope):**
  1. Optional `llm-keygate` add-on PR (if separately approved before deployment).
  2. Dual-audience `README.md` upgrade (`README.md` remains untouched in PR #45).
  3. `TP47` — Wire `prompt-injection:` reusable workflow (`pi-smoke.yml@72434438`), run 5 failure canaries (`T79`), enable mandatory PI check & branch protection (`T80`), and review `PI HOLD`.
  4. `TP49` — Shared-host full-pipeline measurement (`T14`, `T15`, `T55`, `T75`) and owner-selected `T76` retention/rotation limits (`L`/`R`).
  5. `TP50` — Final-head freeze and conformance review post-`TP47`/`TP49`.
  6. `TP34` — Owner-authorized deployment to supported private/public installations and generic client acceptance (`T81`, `T84`).
  7. `TP48` — Supervised `#198–203` audio restoration and 6-episode browser play/seek (`T24`, `T38`, `T51`, `T84`).
  8. Complete-system reconciliation and final verification.

---

## 13. Key Isolation Policy & `devttyac/llm-keygate`

Wave 2 introduces `TECHPULSE_DEPLOYMENT_PROFILE` to separate private homelab deployments from public deployments:

- **`TECHPULSE_DEPLOYMENT_PROFILE=homelab` (default):** Allows direct `GEMINI_API_KEY` (and `API_SECRET_KEY`) in `.env` without running `llm-keygate`. Suitable only for single-owner private homelab deployments.
- **`TECHPULSE_DEPLOYMENT_PROFILE=public`:** Requires `TECHPULSE_LLM_KEYGATE_ENABLED=1`, a validated loopback keygate URL, a `0600` (or `0440`/`0400`, never group-writable/world-accessible) caller token file, blank raw `GEMINI_API_KEY`/`OPENROUTER_API_KEY` env vars, and a non-empty `API_SECRET_KEY`. Invalid profile values fail closed.

TechPulse OS routes **100% of LLM, Chat, Studio Voiceover script writing, Gemini 3.8 Flash TTS, and Settings `Test Connection` probes** through a host-local [`devttyac/llm-keygate`](https://github.com/devttyac/llm-keygate) loopback daemon (`127.0.0.1:4195`) when configured, so raw Gemini and OpenRouter API keys never enter `.env`, the container environment, or SQLite.

### Scope, Static Routes & Provider Mutation Lock
- **Applies to:** Grounded SSE chat (`src/chat/providers.py`), Homelab Chat (`src/chat/runtime.py`, `maxOutputTokens: 4096` with `thought` part filtering), Studio Voiceover two-host script writing and `gemini-3.8-flash-tts` Interactions TTS (`src/generation/studio_voiceover.py` with `X-Keygate-Timeout: 120`), Settings `Test Connection` (`POST` generation probe with `maxOutputTokens: 1` / `max_tokens: 1`), and `/healthz` provider readiness.
- **7 static POST routes (`deploy/llm-keygate/routes.techpulse.json`):**
  - `techpulse-gemini-stream` (`/v1/techpulse/gemini-stream?alt=sse` -> `gemini-3.6-flash:streamGenerateContent`)
  - `techpulse-gemini-3-6-flash` (`/v1/techpulse/gemini-3.6-flash` -> `gemini-3.6-flash:generateContent`)
  - `techpulse-gemini-2-5-flash` (`/v1/techpulse/gemini-2.5-flash` -> `gemini-2.5-flash:generateContent`)
  - `techpulse-gemini-2-5-pro` (`/v1/techpulse/gemini-2.5-pro` -> `gemini-2.5-pro:generateContent`)
  - `techpulse-gemini-interactions` (`/v1/techpulse/gemini-interactions` -> `/v1beta/interactions` for `gemini-3.8-flash-tts`)
  - `techpulse-openrouter` (`/v1/techpulse/openrouter` -> OpenRouter SSE chat completions)
  - `techpulse-openrouter-generate` (`/v1/techpulse/openrouter-generate` -> OpenRouter non-SSE chat completions)
- **Provider mutation lock (`HTTP 409 keygate_managed`):** When `llm-keygate` manages provider credentials, `GET /api/providers` reports `"keygate_managed": true` and `"configured": true` without exposing caller token contents, and raw key save/delete/rotation endpoints (`POST /api/providers/{provider}`, `DELETE /api/providers/{provider}`, `POST /api/providers/rotate-encryption-key`) reject mutations with `HTTP 409` (`{"error": {"code": "keygate_managed", ...}}`).
- **SSRF & Fail-Closed Guards:** Only canonical lowercase `http://127.0.0.1:<port>/v1/...` URLs are accepted (no DNS `localhost`, ports `1024`–`65535`, no userinfo, fragment, `.`/`..` segments, or percent-encoding; Gemini allows `?alt=sse` for streaming routes or empty query for non-SSE `generateContent` / `interactions` routes; OpenRouter allows no query). Invalid flags, URLs, or caller-token files fail closed with `status="unreadable"`. Preflight (`validate_deployment_config()`) fails closed (`raw_key_forbidden_in_keygate_mode`) if `GEMINI_API_KEY` or `OPENROUTER_API_KEY` is non-empty while its keygate URL is active.

### Zero-Secret Linux Host Provisioning & `docker-compose.keygate.yml`
1. Clone `devttyac/llm-keygate` onto the Linux host (default `/opt/llm-keygate`) and run the bundled hardened provisioner as root:
   ```bash
   sudo git clone https://github.com/devttyac/llm-keygate.git /opt/llm-keygate
   sudo ./deploy/llm-keygate/provision-linux-host.sh
   ```
   `provision-linux-host.sh` creates the dedicated `keygate` system user, installs `deploy/llm-keygate/routes.techpulse.json` to `/etc/llm-keygate/routes.json` (`0640`), mints `/etc/llm-keygate/callers/techpulse.token` (`0640`, readable by container GID `1000` matching `Dockerfile` `USER app`), prompts via hidden TTY input (`read -r -s`) for upstream Gemini/OpenRouter keys stored at `/etc/llm-keygate/keys/*.key` (`0600`), validates routes with `config.py --validate`, and enables `llm-keygate.service` bound strictly to `127.0.0.1:4195`.
2. Launch TechPulse OS with the zero-secret Compose override (`network_mode: host`, `TECHPULSE_LISTEN_HOST=127.0.0.1`, `TECHPULSE_LISTEN_PORT=8088`, `TECHPULSE_GEMINI_KEYGATE_URL=http://127.0.0.1:4195/v1/techpulse/gemini-stream?alt=sse`, `TECHPULSE_OPENROUTER_KEYGATE_URL=http://127.0.0.1:4195/v1/techpulse/openrouter`, `TECHPULSE_KEYGATE_CALLER_TOKEN_FILE=/run/secrets/techpulse.token`, zero API keys in `.env`):
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.keygate.yml up -d --build
   ```

### Dockge-Style First-User Admin Claim & Auto-Generated MFA Key
- **Homelab first-user claim:** When `TECHPULSE_DEPLOYMENT_PROFILE=homelab` and `TECHPULSE_HOMELAB_GENERAL_FETCH=1` and neither `TECHPULSE_BOOTSTRAP_TOKEN` nor `TECHPULSE_BOOTSTRAP_TOKEN_FILE` is set, startup auto-initializes the `fresh_open` marker when `auth.sqlite3` has no account yet, `GET /auth/status` reports `"bootstrap_token_required": false`, and the first visitor to submit `POST /auth/setup` claims the sole-admin account atomically (`BEGIN IMMEDIATE`, recording a 64-hex `consumed_token_sha256` digest and permanently closing further setup).
- **Auto-generated MFA key & file-backed secrets:** When neither `TECHPULSE_MFA_ENCRYPTION_KEY` nor `TECHPULSE_MFA_ENCRYPTION_KEY_FILE` is supplied in homelab opt-in mode, TechPulse OS atomically generates and persists a 256-bit key at `<STORAGE_DIR>/state/mfa_encryption.key` (`0600` inside `0700` `state/`). Operators may also mount regular non-symlink `0600`/`0640` files via `TECHPULSE_MFA_ENCRYPTION_KEY_FILE` and `TECHPULSE_BOOTSTRAP_TOKEN_FILE`, and inspect auth bootstrap readiness with `python -m src.settings init-auth`.

---

## 14. Wave 2 Fail-Closed Generation, Chat & Audio Receipts

Wave 2 wires live chat (`src/chat/runtime.py`), episode generation (`src/generation/runtime.py`), and measured `edge-tts==7.4.2` audio rendering without forging human-frozen gold evaluation receipts or non-synthetic TTS pin receipts. Until valid receipts are supplied, affected flows fail closed cleanly instead of fabricating ungrounded output.

| Environment Variable | Purpose |
|---|---|
| `TECHPULSE_CHAT_T57_RECEIPT_FILE` | Human-frozen T57 claim-verifier receipt enabling live grounded `/api/chat` answers against admitted saved evidence |
| `TECHPULSE_GENERATION_T57_RECEIPT_FILE` | Explicit human-frozen T57 claim-verifier receipt enabling automated episode generation (never falls back to `TECHPULSE_CHAT_T57_RECEIPT_FILE`) |
| `TECHPULSE_TTS_PIN_RECEIPT_FILE` | Non-synthetic `TTSPinEvaluationReceipt` pinning `edge-tts==7.4.2` for measured single-presenter episode audio |
| `TECHPULSE_TTS_EXPECTED_WHEEL_SHA256` | Expected 64-char lowercase SHA-256 hex digest of the pinned `edge-tts==7.4.2` wheel, required alongside `TECHPULSE_TTS_PIN_RECEIPT_FILE` |

### Receipt File Requirements
- **Ownership & permissions:** Regular non-symlink file owned by `root` or the container process UID (`1000`), mode `0600` (no group/other read or write), bounded JSON size, no duplicate keys, no `NaN`/`Infinity`, and no unsafe Unicode/control characters.
- **Verifier metadata binding:** Generation T57 receipts must include `verifier_binding_sha256` binding `verifier_id`, `verifier_sha256`, and `receipt_digest` (verified with `hmac.compare_digest`).
- **Canonical paths on macOS:** Step-by-step directory traversal opens every ancestor with `O_DIRECTORY | O_NOFOLLOW`. On macOS hosts running outside Linux containers, use canonical resolved paths (e.g., `/private/tmp/...` or `/etc/...`) rather than symlinked prefixes (`/tmp` or `/var`).
- **Graceful audio degradation:** When `TECHPULSE_TTS_PIN_RECEIPT_FILE` or `TECHPULSE_TTS_EXPECTED_WHEEL_SHA256` is absent or invalid, managed episodes still publish text briefings and practice cards with `audio_status: "unavailable"`.
- **Homelab Studio Voiceover & Background Re-Voicing:** When `TECHPULSE_DEPLOYMENT_PROFILE=homelab` and `TECHPULSE_HOMELAB_GENERAL_FETCH=1` are set, `TECHPULSE_STUDIO_VOICEOVER` defaults to ON, supports all 30 official Gemini prebuilt voices via `studio_voice_male` / `studio_voice_female` in Settings, routes script writing and `gemini-3.8-flash-tts` synthesis through `llm-keygate` when configured (falling back to two-host `edge-tts` if TTS is unavailable), and supports non-blocking background re-voicing on managed episodes (`POST /api/episodes/{id}/revoice` -> `v1` continues streaming until `main-audio:{id}:v2` swaps atomically in SQLite). Bundled `[DEMO]` seed episodes are auto-hidden once a real managed episode exists and return `409 demo_episode` on re-voicing.
