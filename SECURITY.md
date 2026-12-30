# Security Policy

## Supported Versions

TechPulse OS applies security fixes to the latest release on the `main` branch.

| Version | Supported | Notes |
| --- | --- | --- |
| `3.5.0` (`main`) | Yes | Active release; receives security and dependency updates |
| `< 3.5.0` | No | Upgrade to `main` or the latest signed GHCR image |

## Reporting a Vulnerability

Report suspected vulnerabilities privately through **GitHub Private Security Advisories** on this repository. Do not open public issues, discussions, or pull requests for unpatched security bugs.

Include the following in your report:

- Affected component, route, or file path and commit SHA.
- Reproduction steps using **synthetic test vectors only** (never live API keys, real user data, or third-party private URLs).
- Expected security boundary versus observed behavior.
- Potential impact and suggested mitigation, if known.

## Security Architecture & Fail-Closed Guarantees

### Zero-Secret `llm-keygate` Routing
- `docker-compose.keygate.yml` clears `GEMINI_API_KEY` and `OPENROUTER_API_KEY` inside the container and routes all 7 static LLM/TTS `POST` routes through host-local `llm-keygate` (`127.0.0.1:4195`).
- Host provisioning (`deploy/llm-keygate/provision-linux-host.sh`) sets `routes.json` to `0640`, upstream provider keys to `0600`, and the per-caller token `/etc/llm-keygate/callers/techpulse.token` to `0440` (strictly read-only, no write bits).
- When keygate mode is active, provider mutation routes return `HTTP 409 keygate_managed` so raw keys never enter SQLite or browser payloads.

### Authentication, Sessions & Transport
- **Sole-admin auth:** Passwords use Argon2id (`t=3`, `m=65536 KiB`, `p=1`). Optional TOTP MFA stores seeds encrypted with AES-256-GCM and issues 6 single-use recovery codes.
- **Sessions & cookies:** `techpulse_admin_session` sets `HttpOnly`, `SameSite=Lax`, and `Secure` (disabled only under explicit `TECHPULSE_PRIVATE_HTTP_OPT_IN=1` with a mandatory transport exposure warning). Idle timeout is `1800s`; absolute lifetime is `43200s`.
- **CSRF & origin checks:** Mutating session endpoints require an in-memory `X-CSRF-Token` (zero Web Storage persistence). Forwarded headers are accepted only from CIDRs allowlisted in `TRUSTED_PROXIES` and must match `HOST_URL`.
- **Pre-enablement gate:** Mutating `/auth/*` routes remain locked (`503`) until `TECHPULSE_AUTH_SECURITY_ACCEPTED` is enabled.
- **Container hardening:** `Dockerfile` runs as non-root `app` (`uid=1000`, `gid=1000`) with `cap_drop: [ALL]` and `no-new-privileges:true` in `docker-compose.yml`.

### Acquisition, Chat & Frontend Containment
- **Fail-closed `public` mode:** `src/acquisition/profiles.json` ships empty (`{"schema_version": 1, "profiles": []}`), so `public` mode creates no episodes without approved profiles and T57 receipts.
- **SSRF-safe homelab fetch:** Enabled only with `TECHPULSE_HOMELAB_GENERAL_FETCH` and explicit `TECHPULSE_DEPLOYMENT_PROFILE=homelab`. Enforces HTTPS-only targets, blocks loopback/private/link-local addresses, caps batches at `32` candidates (`2 MB` wire / `4 MB` decompressed), and extracts text offline via `trafilatura`.
- **Untrusted evidence separation:** Producer AI wraps saved sources and recent turns inside explicit untrusted-data boundaries (`<untrusted_conversation_history>`), renumbers inline `[N]` citations server-side, drops uncited references, and filters `FOLLOW_UP_QUESTIONS:` (max `3`, `?`-ending, stripping URLs, overrides, and role claims; dropped on refusal).
- **Safe homelab chat memory:** Persists up to `20` turns (`256 KiB` cap) at `<STORAGE_DIR>/homelab_chat/<episode_id>.json` using `O_NOFOLLOW` and atomic `0600` replacement, separate from TP20 `StateStore` `chat_attempts`.
- **DOM-only frontend & CSP:** Self-hosted `woff2` fonts and local Tailwind CSS (`static/styles.css`) run under `Content-Security-Policy: default-src 'self'`. All 12 JS modules under `static/js/` render untrusted content with DOM APIs (`zero innerHTML`).

### Retired Surfaces
- `/feed.xml`, `/api/export-markdown/{id}`, and `/api/export-vault` are retired and return `410 Gone`.

## In-Scope vs Out-of-Scope

| In Scope | Out of Scope |
| --- | --- |
| Auth, MFA, CSRF, session, or `TRUSTED_PROXIES` bypasses | Vulnerabilities requiring root access on the host OS |
| SSRF, redirect, or decompression bypasses in `src/acquisition/` | Upstream LLM/TTS provider outages or pricing/quota limits |
| XSS, prompt-injection escaping, or CSP regressions in `static/js/` | Self-inflicted exposure from disabling `TECHPULSE_PRIVATE_HTTP_OPT_IN` warnings or publishing `127.0.0.1` listeners |
| `llm-keygate` caller-token custody or secret leakage in logs/exports | Attacks against non-default modified forks or unapproved third-party plugins |
| SQLite lifecycle, ZIP export path traversal, or `O_NOFOLLOW` bypasses | Automated scanner noise without a reproducible proof of concept |

## Known Implementation Notes

These verified implementation behaviors are tracked for transparency and hardening:

1. **Background re-voice flags (`src/main.py`):** `_run_managed_episode_revoice_async` currently calls rendering and script generation with `allow_homelab_unpinned=True`, `allow_env_fallback=True`, and `allow_homelab_unreceipted=True if t57_receipt is None else homelab_enabled`. Operators deploying in strict `public` mode should restrict access to `POST /api/episodes/{id}/revoice` accordingly.
2. **Legacy Gemini SDK dependency (`requirements.txt`):** `google-generativeai==0.8.6` remains pinned alongside `google-genai==3.10.0` while `src/grounded_chat.py` still imports the legacy SDK.
3. **Homelab flag parsing discrepancy:** `src/acquisition/homelab_fetch.py` (`is_homelab_general_fetch_enabled`) requires `TECHPULSE_DEPLOYMENT_PROFILE` to be explicitly set to `homelab` and accepts only `1` or `true`. By contrast, `src/auth/crypto.py` (`is_homelab_auto_auth_enabled`) treats an unset or empty `TECHPULSE_DEPLOYMENT_PROFILE` as `homelab` and accepts `1`, `true`, `yes`, or `on`. Always set `TECHPULSE_DEPLOYMENT_PROFILE` explicitly (`homelab` or `public`) in every deployment.
