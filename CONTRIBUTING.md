# Contributing to TechPulse OS

Thank you for contributing to TechPulse OS. Follow this guide to match the repository's CI checks, security boundaries, and coding standards.

## Local Setup

Prerequisites:

- Python `3.11+`
- Node.js `24` (with `npm`)
- `ffmpeg` (for audio stitching and duration verification tests)
- Docker (for final image build verification)

Install Python and frontend dependencies:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
npm --prefix frontend ci
```

## CI Parity Checklist

Run every check below locally before opening a pull request. These commands match `.github/workflows/ci.yml` plus the local NotebookLM chat test file.

1. **Rebuild Tailwind CSS and confirm zero drift:**

   ```bash
   npm --prefix frontend run build:css
   git diff --exit-code static/styles.css
   ```

2. **Bytecode syntax and compile checks:**

   ```bash
   python -m compileall -q src tests
   ```

3. **Full Python `unittest` discovery suite (`883` tests):**

   ```bash
   PYTHON_DOTENV_DISABLED=1 GEMINI_API_KEY='' API_SECRET_KEY='' \
     PYTHONPATH=. python -m unittest discover -s tests -p 'test_*.py'
   ```

4. **Cross-component integration replay (`H01`–`H18`) and prompt-injection self-test:**

   ```bash
   PYTHON_DOTENV_DISABLED=1 GEMINI_API_KEY='' API_SECRET_KEY='' \
     PYTHONPATH=. python tests/test_source_integration_h01_h18.py
   PYTHON_DOTENV_DISABLED=1 GEMINI_API_KEY='' API_SECRET_KEY='' \
     PYTHONPATH=. python tests/test_prompt_injection.py --self-test
   ```

5. **Node.js frontend and NotebookLM chat suites (`136` tests total):**

   ```bash
   node --test tests/test_frontend_*.mjs
   node --test tests/test_prompt_injection_frontend.mjs
   node tests/test_prompt_injection_frontend.mjs --self-test
   node --test frontend/test/chat_notebooklm_grounding.test.js
   ```

6. **Container build:**

   ```bash
   docker build --tag techpulse-local:dev .
   ```

See [TESTING.md](TESTING.md) for the complete list of individual Python suite runners invoked in CI.

## Coding Rules

- **DOM-only frontend (`zero innerHTML`):** Never assign untrusted text, Markdown, or HTML strings through `innerHTML`. Build all elements in `static/js/*.js` using `document.createElement`, `textContent`, and explicit safe attributes.
- **Zero hardcoded secrets or internal hosts:** Never commit API keys, caller tokens, personal emails, private hostnames, or LAN IPs. Use RFC-reserved examples (`https://techpulse.example.com`, `127.0.0.1`) in docs and synthetic fixtures in tests.
- **Fail-closed `public` mode:** Keep `src/acquisition/profiles.json` empty (`{"schema_version": 1, "profiles": []}`). Do not bypass receipt, SSRF, or deployment-profile gates by default.
- **Single-worker SQLite safety:** Preserve transactional `StateStore` invariants, `O_NOFOLLOW` file guards, and atomic `0600` replacements.
- **No external CDN assets:** Keep fonts in `static/fonts/` and styles compiled into `static/styles.css` via `frontend/package.json` (`tailwindcss@3.4.17`).
- **Async I/O discipline:** Use `async`/`await` with explicit timeouts, bounded retries, and cleanup blocks in FastAPI routes and `httpx` clients.

## Pull Request Guidelines

1. Fork the repository and branch from `main`.
2. Keep changes scoped to a single concern; avoid mixing unrelated refactors with bug fixes or docs updates.
3. Update `static/styles.css` whenever `frontend/src/input.css` or `frontend/tailwind.config.js` changes.
4. Confirm all checks in the CI Parity Checklist pass with `PYTHON_DOTENV_DISABLED=1`.
5. Write a concise, specification-oriented PR description summarizing what changed, why it changed, and which tests you ran.
6. Report security issues privately via GitHub Private Security Advisories rather than public PRs (see [SECURITY.md](SECURITY.md)).
