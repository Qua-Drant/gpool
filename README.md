# gpool — Gemini Web Multi-Account Local Gateway

**English** | [简体中文](README.zh-CN.md)

> [!CAUTION]
> **Unofficial Tool & Terms of Service Disclaimer**
> `gpool` is an unofficial, independent community project that bridges Google Gemini Web sessions to a local OpenAI-compatible loopback API (`127.0.0.1`). It is **not** affiliated with or endorsed by Google. Automating web sessions, pooling multiple accounts, or disabling Device Bound Session Credentials (DBSC) inside an isolated Chrome profile may violate Google's Terms of Service and can result in rate limits, interactive verification challenges, or account suspension. **Use strictly at your own risk.**

> [!IMPORTANT]
> **Windows 10 / 11 Only**
> This release targets **Windows 10/11** (`PowerShell 5.1+` / `7+`, `Python 3.11+`, and `Google Chrome`). It relies on Windows DPAPI (`ConvertTo-SecureString` / `ConvertFrom-SecureString`) for per-user credential encryption and native Win32 console input (`CONIN$`) for the interactive TUI. macOS and Linux are not supported.

---

## Features

- **Local Loopback Only**: Binds strictly to `127.0.0.1` with constant-time 64-hex Bearer token verification and Host header enforcement.
- **Zero Plaintext Secrets**: Generates a random 64-hex local API token on first run (via .NET `RandomNumberGenerator`) and stores both the token and account cookies encrypted with current-user Windows DPAPI under `.sessions/`.
- **Multi-Account Pool & Auto-Failover**: Supports multiple isolated Google accounts (`main`, `alt1`, ...), staggered round-robin load balancing, automatic failover on 429 / quota limits, and lazy standby activation.
- **Interactive TrueColor TUI**: 4-view terminal dashboard (`Overview`, `Account Pool`, `Live Logs`, `Settings`) showing 5-hour / weekly compute usage, latency, and Braille traffic waveforms.
- **OpenAI & OpenCode Ready**: Exposes `/v1/models`, `/v1/chat/completions` (streaming, `reasoning_content`, tool calls), `/v1/status`, and `/v1/diag`, plus a `<1ms` local title fast-path for OpenCode.

---

## Quick Start

### 1. Install Dependencies (Clean Virtual Environment)

```powershell
git clone https://github.com/Qua-Drant/gpool.git
cd gpool
.\scripts\setup.ps1
```

`.\scripts\setup.ps1` creates `.venv`, installs the vendored hardened `vendor/gemini_webapi` package, and installs `gpool` plus test dependencies.

### 2. Launch the Gateway

```powershell
.\Start-GeminiPool.ps1
```

On first launch:
1. A random 64-character local API token is generated and saved encrypted to `.sessions\.token.sec` (never printed in plaintext during normal startup).
2. If no account session exists yet, an isolated Chrome window opens automatically to capture your first account (`main`).

### Optional: Add a `gpool` PowerShell Alias

Add the following function to your PowerShell `$PROFILE` (replace `<path-to-gpool>` with your clone folder):

```powershell
function gpool {
    & "<path-to-gpool>\Start-GeminiPool.ps1" @args
}
```

### CLI Options & Environment Variables

| Option / Env Var | Description |
| --- | --- |
| `-Account <alias>` | Start with a specific saved account slot active (default: `main`). |
| `-Add <alias>` | Open isolated Chrome to add a new account slot (letters, digits, `_`, `-`, 1–20 chars). |
| `-Refresh` | Re-capture cookies for the selected `-Account` (or `main`). |
| `-CopyToken` | Copy the local API token silently to the clipboard and exit (no console echo). |
| `-ShowToken` | Explicitly print the local API token to stdout and exit. |
| `-NoTui` | Run in headless plain-text log mode instead of the interactive TUI. |
| `-Port <1024..65535>` | Override the loopback port (default: `48963`). |
| `GPOOL_TOKEN` | Optional 64-char lowercase hex token override (takes precedence over `.sessions\.token.sec`). |
| `GPOOL_PROXY` / `HTTPS_PROXY` / `HTTP_PROXY` | Optional upstream proxy URL (e.g., `http://127.0.0.1:8080`). Direct connection is used by default; no local ports are probed automatically. |
| `GPOOL_PROMPT_FILTER` | Optional path to a local `.py` prompt filter plugin (see below). Unset by default. |

### Optional: Local Prompt Filter Plugin

Some clients send long, client-specific boilerplate (status blocks, repeated reminders, local paths) that you may want to trim or mask before it reaches the upstream model, without changing gpool itself. Point `GPOOL_PROMPT_FILTER` at a `.py` file on your machine; when the variable is unset, prompts are translated exactly as before. The module may define any of these optional hooks:

| Hook | Called with | Return |
| --- | --- | --- |
| `mask_text(text)` | Text about to go through the built-in local path masking. | Masked text. |
| `filter_section(section)` | Each system instruction section. | Replacement text used as-is, or `None` to keep the built-in cleaning. |
| `filter_message(text, *, role, view)` | Each message text before built-in cleaning; `view` is `full`, `latest`, `compact` or `title`. | Filtered text. |

If the plugin fails to load, raises, or returns the wrong type, gpool logs one warning and passes the text through unchanged, so requests are never interrupted. The plugin runs inside the gateway process with your user rights: keep it local and only load code you trust. Restart gpool after editing it.

---

## Isolated Chrome Verification & Cookie Capture

When you run `.\Start-GeminiPool.ps1` for the first time — or later run `-Add <alias>`, `-Refresh`, or press `F2` / `A` in the TUI — `gpool` launches an **isolated Chrome profile** (`chrome-profile/` for `main`, `profiles/<alias>/` for extra slots). Your daily Chrome profile is never touched, and each slot keeps its own persistent sign-in state.

`Start-GeminiPool.ps1` passes `--user-data-dir` together with `--disable-features=...` (disabling Chrome Device Bound Session Credentials inside that isolated profile) so extracted web session cookies remain usable by the local gateway instead of being bound strictly to Chrome's internal hardware key.

**Capture steps (takes ~15 seconds):**
1. Sign in to the target Google account at `https://gemini.google.com/app` in the isolated Chrome window.
2. Open DevTools (`Network` tab — opened automatically), filter by **`Doc`**, and press **`F5`** to reload.
3. Click the newest `app` document request, find its **`Cookie`** request header (must contain `__Secure-1PSID`), and copy the value.
4. Switch back to the `gpool` terminal and press **`Enter`**.
   - The script reads the clipboard silently with **zero plaintext echo**, immediately clears the clipboard, and encrypts the cookie into `.sessions\<alias>.sec` using Windows DPAPI (readable only by your current Windows user).

---

## Connecting OpenCode

1. Copy your locally generated Bearer token silently to the clipboard:
   ```powershell
   .\Start-GeminiPool.ps1 -CopyToken
   ```
   *(Or run `.\Start-GeminiPool.ps1 -ShowToken` if you want to view it directly.)*

2. Add the `gemini-web` provider to `~/.config/opencode/opencode.json` and replace `<YOUR_GPOOL_TOKEN>` with your copied token:

```json
{
  "model": "gemini-web/gemini-4-hydrogen",
  "small_model": "gemini-web/gemini-neon",
  "providers": {
    "gemini-web": {
      "name": "Gemini Web",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:48963/v1",
        "apiKey": "<YOUR_GPOOL_TOKEN>",
        "timeout": false,
        "headerTimeout": false,
        "chunkTimeout": false
      },
      "models": {
        "gemini-4-hydrogen": { "name": "Hydrogen Fast (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-4-hydrogen-deep": { "name": "Hydrogen Deep Think (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-neon": { "name": "Neon (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-carbon": { "name": "Carbon Queued (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } }
      }
    }
  }
}
```

> [!TIP]
> **OpenCode 1.x users**: The `provider` + `npm: "@ai-sdk/openai-compatible"` + `options.baseURL` / `options.apiKey` schema is equally compatible with the same `http://127.0.0.1:48963/v1` endpoint and Bearer token.

3. Verify the running gateway with `curl`:
   ```powershell
   curl.exe -s http://127.0.0.1:48963/v1/models -H "Authorization: Bearer <YOUR_GPOOL_TOKEN>"
   ```

---

## TUI Dashboard Hotkeys

| Key | Action |
| --- | --- |
| `1`–`4` / `Tab` / `←` `→` | Switch between Overview, Account Pool, Live Logs, and Settings views |
| `↑` / `↓` (`k` / `j`) | Move selection cursor (accounts / settings) or scroll request logs |
| `Enter` / `Space` | Hot-switch to the selected account or toggle the selected setting |
| `F1` | Open Settings & Hotkey Help |
| `F2` / `A` | Add a new account or refresh an existing slot's Cookie via isolated Chrome |
| `F3` / `F4` | Jump to Account Pool (`F3`) or Live Request Logs (`F4`) |
| `F5` / `L` | Toggle staggered multi-account load balancing |
| `F6` / `F` | Toggle automatic failover on rate limits / quota exhaustion |
| `F9` / `R` | Refresh live 5-hour / weekly web quota for the active account |
| `C` | Clear in-memory UI request log display |
| `Q` / `Ctrl+C` | Gracefully stop the gateway |

---

## Offline Verification & Tests

All checks run completely offline (no Google credentials or external network calls required):

```powershell
.\.venv\Scripts\python.exe -B -m app --offline-probe
.\.venv\Scripts\pytest.exe -q
.\.venv\Scripts\python.exe scripts\check_sanitized.py
```

Optional private checks: list your own identifiers and local proxy ports in an untracked `.sanitize-blocklist` file at the repo root (git-ignored; one `sha256:<first 16 hex of SHA-256 of the lowercase word>` or `port:<number>` per line). Without it the gate prints a `[SKIP]` notice and runs only the generic checks.

---

## License & Upstream Acknowledgements

- This repository as a whole is licensed under **GNU AGPL-3.0-or-later** (`AGPL-3.0-or-later`) — see [`LICENSE`](LICENSE).
- Gateway core originally adapted from [`Avasz/gemini-web-to-openai-proxy`](https://github.com/Avasz/gemini-web-to-openai-proxy) (`Copyright (c) 2026 avasz`, MIT License).
- Vendored client (`vendor/gemini_webapi/`) derived from [`HanaokaYuzu/Gemini-API`](https://github.com/HanaokaYuzu/Gemini-API) (`UZQueen`, `AGPL-3.0-or-later`), modified for strict endpoint allowlisting, zero disk cache, explicit proxy opt-in, and offline fixture testing.
- Full upstream notices and AGPL-3.0 §5(a) modification details are documented in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
