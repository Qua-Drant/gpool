# AGENTS.md — gpool Development Guidelines

## 1. Project Overview & Layout
- **gpool**: Single-process Windows local loopback gateway (`127.0.0.1:48963`) exposing Gemini Web sessions as an OpenAI-compatible API, with multi-account scheduling, failover, DPAPI credential storage, and an interactive TrueColor TUI.
- Key paths:
  - `app/`: FastAPI gateway, OpenAI translation, multi-account pool, browser auth, coalescing, and `app/tui/` dashboard.
  - `vendor/gemini_webapi/`: Vendored, hardened client (endpoint allowlisting, zero disk cache, explicit proxy opt-in).
  - `scripts/`: Bootstrap (`setup.ps1`), offline benchmark (`bench_local.py`), and sanitization gate (`check_sanitized.py`).
  - `tests/`: Fully offline unit and integration tests (zero real credentials or external network traffic).
  - `Start-GeminiPool.ps1` & `gpool.cmd`: Official launcher entry points.

## 2. Security & Zero-Leak Red Lines
- **DPAPI-only credentials**: Cookies and the 64-hex local Bearer token are stored only under `.sessions/` encrypted via current-user Windows DPAPI. Never print plaintext cookies/tokens, log prompt bodies, or hardcode 64-hex tokens or cookie assignment literals.
- **Never commit runtime state**: `.sessions/`, `chrome-profile/`, `profiles/`, `.env`, `*.sec`, `*.bak`, and `.venv/` must remain untracked and excluded from the repository.
- **Public repo hygiene**: Never write personal absolute paths, personal emails, account aliases, private proxy ports, or internal tooling names into code, docs, tests, or commit messages.
- **Safe filesystem operations**: Never follow symlinks/junctions when reading config or removing account slots/profiles.

## 3. Upstream Wire Protocol & Vendored Client Rules
- Treat changes touching upstream wire protocol or `vendor/gemini_webapi/` as high-risk: preserve strict host/endpoint allowlisting, zero disk cache, explicit proxy handling, and default temporary chat mode (`temporary=True`).
- Always add offline fixture regression tests covering both target and unchanged paths; never send live upstream requests from automated tests.
- Keep editable installation resolving `gemini_webapi` to this checkout's `vendor/gemini_webapi/` rather than any site-packages copy.

## 4. Offline Verification Commands
Run all applicable checks offline before opening a PR (ensure dev deps are installed via `.\scripts\setup.ps1 -Dev`):

```powershell
.\.venv\Scripts\pytest.exe -q
.\.venv\Scripts\python.exe -B -m app --offline-probe
.\.venv\Scripts\python.exe scripts\check_sanitized.py
```

- When modifying `Start-GeminiPool.ps1` or `scripts/setup.ps1`, also validate PowerShell AST syntax cleanly.
- When modifying `vendor/gemini_webapi/` or `pyproject.toml`, verify `gemini_webapi.__file__` resolves inside `vendor/gemini_webapi/`.

## 5. Git & PR Discipline
- Work in an isolated worktree and feature branch based on latest `origin/main`; keep commits focused without AI co-author trailers.
- Run offline tests, loopback probe, and the sanitization gate locally before pushing and opening a PR; state changes and verification results in the PR description.
- Never push directly to `main`, force-push/rewrite shared history, tag releases, or self-merge/approve PRs.
