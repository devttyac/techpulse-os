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

# Installation-owned secrets (inject via OS/.env; keep outside retained storage)
API_SECRET_KEY=
GEMINI_API_KEY=
OPENROUTER_API_KEY=
TECHPULSE_BOOTSTRAP_TOKEN=
TECHPULSE_MFA_ENCRYPTION_KEY=
TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY=
```

**Ports, Storage, and Transport Policy:**
- **`PORT` vs `TECHPULSE_LISTEN_PORT`:** `PORT` controls only the host-published port (`"${PORT:-8000}:${TECHPULSE_LISTEN_PORT:-8000}"`). `TECHPULSE_LISTEN_PORT` (default `8000`) controls the in-container `uvicorn` listener and loopback healthcheck (`python -m src.settings serve` and `python -m src.settings healthcheck`). Invalid, non-integer, out-of-range, or injection-shaped port values fail closed without falling back to `8000`.
- **Public HTTPS vs Private HTTP Opt-In:** Public `HOST_URL` deployments require `https://` and issue `Secure` session cookies. Private or loopback `http://` deployments (`localhost`, `.localhost`, or RFC 1918/loopback IPs) are blocked unless `TECHPULSE_PRIVATE_HTTP_OPT_IN=1` is explicitly set; this limited-trust mode cannot set the `Secure` cookie flag and displays a mandatory transport exposure warning before credential, MFA, or provider-key entry.
- **`TRUSTED_PROXIES`:** Forwarded headers (`Forwarded`, `X-Forwarded-Proto`, `X-Forwarded-Host`, `X-Forwarded-For`) are accepted only from allowlisted `TRUSTED_PROXIES` CIDRs and must match the configured `HOST_URL` scheme and host.
- **Storage & Secret Separation:** `STORAGE_DIR` (container default `/app/data`) persists episodes, audio, settings, and state under `TECHPULSE_DATA_DIR` (a named Docker volume or an absolute host directory path). Keep `API_SECRET_KEY`, `TECHPULSE_BOOTSTRAP_TOKEN`, `TECHPULSE_MFA_ENCRYPTION_KEY`, `TECHPULSE_PROVIDER_KEY_ENCRYPTION_KEY`, and legacy environment provider keys in the host/container OS environment, separate from the retained volume and distinct from one another. `/feed.xml` is retired: it returns `410 Gone` (or `503` when `HOST_URL` is explicitly set to an invalid value) and never falls back to request headers.

### API Authentication
`API_SECRET_KEY` is a shared secret that protects every `/api/*` route. Without it, anyone who can reach the server could change settings, delete episodes, or trigger the pipeline.

- **Generate and set a key:** run `openssl rand -hex 32`, then put the output in `.env` as `API_SECRET_KEY=<value>` and restart with `docker compose up -d --build`.
- **Leave it blank for read-only mode:** the app still starts and serves `GET` requests, but every other `/api/*` request (settings changes, refresh, chat, export) is rejected with `401`. The startup log prints a `READ-ONLY mode` warning naming the variable.
- **First use in the web interface:** the app prompts for the key once and stores it in the browser. If the server rejects it, the app clears the stored key and prompts again.
- **Not covered here:** `/healthz` stays open for the Docker health check. `/audio/{filename}` follows the same gate as `/api/*`: when `API_SECRET_KEY` is set it needs the `X-API-Key` header or, for safe reads on this route only, a valid sole-admin session cookie (browser audio elements cannot send custom headers; the cookie never authorizes `/api/*`). When `API_SECRET_KEY` is unset (read-only local mode) safe `GET`s pass without credentials, exactly like `GET /api/*`; set the key for any shared deployment. `/feed.xml` is retired and serves nothing.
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
Gemini live exercises. The current vault-only tool supports Anthropic and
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
