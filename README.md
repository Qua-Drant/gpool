# gpool — Gemini Web Multi-Account Local Gateway

**English** | [简体中文](README.zh-CN.md)

`gpool` is a single-process Windows local loopback gateway (`127.0.0.1:48963`) that exposes Google Gemini Web sessions as an OpenAI-compatible API (`/v1/models`, `/v1/chat/completions`, `/v1/status`, `/v1/diag`), with multi-account load balancing, automatic failover, Windows DPAPI credential encryption, and an interactive TrueColor terminal dashboard.

![gpool Terminal Dashboard](docs/assets/tui-overview.png)

*Sanitized preview rendered directly from `app/tui/views.py` using fictional account slots (`main` / `work` / `backup`). Solid `█` segments show used quota; hollow `░` segments show remaining headroom.*

> [!CAUTION]
> **Unofficial Tool & Terms of Service Disclaimer**
> `gpool` is an independent, unofficial community project and is **not** affiliated with or endorsed by Google. Automating web sessions, pooling multiple accounts, or disabling Device Bound Session Credentials (DBSC) inside an isolated Chrome profile may violate Google's Terms of Service and can result in rate limits, verification challenges, or account suspension. **Use strictly at your own risk.**

> [!IMPORTANT]
> **Windows 10 / 11 Only**
> Requires **Windows 10/11**, `PowerShell 5.1+` or `7+`, `Python 3.11+`, and `Google Chrome` (falls back to the same-engine `Microsoft Edge` when Chrome is not installed). Credential storage relies on current-user Windows DPAPI (`ConvertTo-SecureString` / `ConvertFrom-SecureString`) and the interactive TUI reads native Win32 console input (`CONIN$`). macOS and Linux are not supported.

---

## 5-Minute Quick Start

### 1. Clone & Launch with One Command

```powershell
git clone https://github.com/Qua-Drant/gpool.git
cd gpool
.\gpool
```

`.\gpool` (`gpool.cmd`, also double-clickable) runs `Start-GeminiPool.ps1` with `-ExecutionPolicy Bypass` for that process only, so you never need to change your machine's execution policy. When `.venv` is missing it bootstraps itself by calling `.\scripts\setup.ps1`, which creates `.venv`, removes any legacy standalone `gemini-webapi` distribution if present, and performs a single-step editable install of `gpool` runtime dependencies (directly mapping `app` and the hardened local `.\vendor\gemini_webapi`). Contributors who want to run `pytest` should use `.\scripts\setup.ps1 -Dev` to also install the `dev` test dependencies. *(Manual equivalent: `python -m venv .venv`, then `.\.venv\Scripts\python.exe -m pip install -e ".[dev]"`.)*

> [!NOTE]
> `.venv\Scripts\gpool.exe` is an internal entry point that only accepts a session payload piped in by the launcher. Started by hand in a terminal it prints a short hint and exits with code `2` instead of waiting on a blank screen; always start `gpool` with `.\gpool` (or `.\Start-GeminiPool.ps1`).

### 2. First Launch: Sign In, Close the Window, Done (no DevTools copying, no clipboard, Edge fallback)

```powershell
.\gpool
```

**Proxy reuse**: `gpool` connects directly by default. On the first run (no account saved yet), if no proxy environment variable or saved proxy is set and Windows has a system proxy enabled, `gpool` reads it (read-only) and asks `[Y/n]` whether to save it as the upstream proxy in `.sessions\config.json`. Answering `N` is remembered so you are not asked again. If a later start fails with `ExitCode=11` (upstream connection failure), the same question is asked once and the gateway retries automatically one time after you accept. You can also set or clear the saved proxy at any time with `.\gpool -Proxy http://127.0.0.1:<PROXY_PORT>` or `.\gpool -Proxy direct`.

On first launch, `gpool` generates a random 64-hex local API token (encrypted with DPAPI to `.sessions\.token.sec`, never printed by default) and opens an **isolated browser profile** (Google Chrome first, falling back to the same-engine Microsoft Edge when Chrome is not installed; `chrome-profile/` for `main`, `profiles/<alias>/` for additional slots; your daily browser profile is untouched, and DBSC is disabled only inside that isolated profile). It takes three steps:

1. Sign in to your Google account in the isolated browser window and make sure the Gemini chat page (`https://gemini.google.com/app`) is open.
2. **Close that browser window** (or press **`Enter`** in the `gpool` terminal to close it for you; **`M`** switches to manual clipboard paste; **`Esc`** cancels).
3. About a second later the terminal shows `[已自动导入并加密保存]` (auto-imported and encrypted) — the cookie is DPAPI-encrypted to `.sessions\<alias>.sec`.

> [!NOTE]
> **How it works**: the sign-in window starts without any debugging or automation flags (no DevTools panel, no "this browser or app may not be secure" block). When an upstream proxy is resolved (environment / `-Proxy` / `.sessions\config.json`) it is passed to that window via `--proxy-server` (`socks5h://` becomes the browser-compatible `socks5://`). After the window closes, `gpool` starts the same browser headless on an offline `about:blank` page against the same isolated profile, reads the Google-domain cookies over a one-off local debugging port on `127.0.0.1` only (no `Origin` header, cross-origin access stays disabled), hands the result to the launcher through an in-memory pipe and stops the headless process. No plaintext cookie ever touches the disk or the clipboard. If it reports that no signed-in session was found (window closed too early), press `Enter` to reopen the window and finish signing in; the existing `.sec` file is left untouched on cancel or failure.

<details>
<summary>Manual clipboard fallback (<code>-ManualCookie</code>)</summary>

If automatic import is unavailable (for example, browser remote debugging is disabled by enterprise policy), `gpool` switches to manual mode automatically; you can also choose it explicitly with `.\gpool -ManualCookie` (combinable with `-Add` / `-Refresh`). Manual mode opens the same isolated browser with DevTools:

1. In the **Network** tab, filter by **`Doc`** and press **`F5`**.
2. Right-click the newest `app` request -> **Copy as cURL (bash)** (or copy its **`Cookie`** request header value, which must include `__Secure-1PSID`).
3. Return to the `gpool` terminal and press **`Enter`** — the clipboard is read with zero console echo, cleared, and DPAPI-encrypted to `.sessions\<alias>.sec`.

</details>

To add extra slots later, run `.\gpool -Add work` or press **`F2`** inside the TUI. After your first account is saved, `gpool` also reminds you once to run `.\gpool -SetupOpenCode` from a second terminal when OpenCode is detected on this machine (the model list is read from the running gateway, so it cannot be written before the gateway starts).

### 3. Verify Connectivity (with Local Token)

Open a second PowerShell window in the repo folder and test the running loopback API:

```powershell
# Retrieve your local Bearer token into a shell variable
$token = .\Start-GeminiPool.ps1 -ShowToken

# Check available models (curl.exe)
curl.exe -s http://127.0.0.1:48963/v1/models -H "Authorization: Bearer $token"

# Check pool status & send a quick non-streaming chat completion (PowerShell)
$headers = @{ Authorization = "Bearer $token" }
Invoke-RestMethod -Uri "http://127.0.0.1:48963/v1/status" -Headers $headers | Select-Object status, active_alias, active_accounts, total_accounts

$body = @{
    model    = "gemini-helium"
    stream   = $false
    messages = @(@{ role = "user"; content = "Reply with OK only." })
} | ConvertTo-Json -Depth 4
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:48963/v1/chat/completions" -Headers $headers -ContentType "application/json" -Body $body
```

### 4. Connect OpenCode and Other Clients

**One command (recommended):**

```powershell
.\gpool -SetupOpenCode
```

Run it while the gateway is running (in a second terminal). It reads the live model ids from `GET http://127.0.0.1:<port>/v1/models` and merges only the `providers."gemini-web"` entry into `~/.config/opencode/opencode.json`: base URL, your local token, disabled timeouts, and an entry for every live model the file does not list yet (top-level `model` / `small_model` are set to the first live model only when they are missing). Existing model entries, every other provider and custom field are kept as-is; entries that are no longer in `/v1/models` are listed but never removed. The previous file is backed up to `opencode.json.bak` before writing (restore it to undo), nothing is written when the result would be unchanged, the result is written as UTF-8 without BOM, and the token is never printed. If `/v1/models` cannot be read (gateway not running, wrong port or token, non-JSON or empty list) or the existing file is not a valid JSON object, nothing is changed and the command stops with an error. Set `GPOOL_OPENCODE_CONFIG` to target a different file.

**Other OpenAI-compatible clients:** open the dashboard settings view (`[4]`), select **Copy client params** (`复制客户端接入参数`) and press **`Enter`**; `Base URL: http://127.0.0.1:<port>/v1` and `API Key: <token>` are copied to the clipboard without the token ever being shown on screen.

> [!IMPORTANT]
> Always enter `127.0.0.1` in clients, not `localhost`: `gpool` listens on IPv4 loopback only and strictly checks the `Host` header, so `localhost` (which may resolve to `::1`) fails to connect or is rejected.

**Manual setup:**

1. Copy your local token silently to the clipboard:
   ```powershell
   .\gpool -CopyToken
   ```
2. Add the `gemini-web` provider to `~/.config/opencode/opencode.json`, paste your token into `<YOUR_GPOOL_TOKEN>`, and list the model ids your accounts expose in `GET /v1/models` (the ids below are an example):

```json
{
  "model": "gemini-web/gemini-helium",
  "small_model": "gemini-web/gemini-auto",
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
        "gemini-auto": { "name": "Auto (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-helium": { "name": "Helium (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-neon": { "name": "Neon (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } },
        "gemini-carbon": { "name": "Carbon (Web)", "capabilities": { "tools": true }, "limit": { "context": 48000, "output": 16384 } }
      }
    }
  }
}
```

> [!TIP]
> **OpenCode 1.x**: The `provider` + `npm: "@ai-sdk/openai-compatible"` + `options.baseURL` / `options.apiKey` format works identically against `http://127.0.0.1:48963/v1`.
> **Optional `$PROFILE` alias**: `function gpool { & "<path-to-gpool>\gpool.cmd" @args }`

---

## Operations Cheat Sheet

### Startup Script Parameters (`Start-GeminiPool.ps1`)

| Parameter | Description |
| --- | --- |
| `-Account <alias>` | Start with a specific saved slot active (default: `main`). |
| `-Add <alias>` | Open the isolated browser to enroll a new slot (`[A-Za-z0-9_-]{1,20}`, Windows device names disallowed); sign in and close the window to import automatically. |
| `-Refresh` | Re-capture cookies for `-Account` (or `main`) via the isolated browser (close the window to import automatically). |
| `-ManualCookie` | Use manual clipboard capture instead (opens the isolated browser with DevTools; copy the `app` request as cURL or its Cookie value, then press Enter). Combinable with `-Add` / `-Refresh`; also used automatically when automatic import is unavailable. |
| `-CopyToken` | Copy the local 64-hex API token silently to the clipboard and exit (zero console echo). |
| `-ShowToken` | Print the local 64-hex API token to stdout and exit. |
| `-NoTui` | Disable the interactive TUI and run in plain-text log mode. |
| `-Port <1024..65535>` | Override the local loopback port. Precedence: explicit `-Port` > valid `port` in `.sessions\config.json` > default `48963`. |
| `-Proxy <url\|direct>` | Save an upstream proxy (`http`, `https`, `socks5`, `socks5h`, e.g. `http://127.0.0.1:<PROXY_PORT>`) to `.sessions\config.json` and use it for this run; `direct` (or `none`) clears the saved proxy. Proxy precedence: process `GPOOL_PROXY` / `HTTPS_PROXY` / `HTTP_PROXY` > saved `proxy` > direct. |
| `-SetupOpenCode` | Sync the `gemini-web` provider and the running gateway's `/v1/models` list into the OpenCode config (backup `.bak`, existing entries and other providers kept, token never printed), then exit. |
| `-Remove <alias>` | Remove an account slot. By default both `.sessions\<alias>.sec` and the slot's isolated browser profile (`chrome-profile\` for `main`, `profiles\<alias>\` otherwise) are deleted; the launcher then exits without starting the gateway. Mutually exclusive with `-Add` / `-Refresh` / `-ManualCookie` / `-SetupOpenCode` and the other actions. |
| `-KeepProfile` | Only with `-Remove`: delete the credentials but keep the isolated browser profile (its sign-in survives, so `-Add <alias>` can restore the slot quickly). |
| `-Yes` (alias `-Force`) | Only with `-Remove`: skip the typed-alias confirmation for non-interactive scripts; every other safety check still runs. |

`.sessions\config.json` stores only non-sensitive preferences (`proxy`, `port`, `proxy_prompt_dismissed`), never tokens or cookies; symlinks/reparse points and files over 64 KB are refused.

**Removing an account slot** (`.\gpool -Remove work`, or `Delete` / `F8` in the dashboard):

- In an interactive console the paths to be deleted are listed and you must **type the full slot alias** to confirm; an empty Enter or any other input cancels with no change. Non-interactive consoles must pass `-Yes`.
- `-Remove` refuses while the gateway port is online: remove the slot from the running dashboard with `Delete` / `F8`, or stop the gateway with `Q` first.
- Credentials (plus any `.renew_target` / `.remove_target` naming the alias) are deleted first so the slot leaves the pool, then the browser profile. A symlink/junction at the gpool folder itself, `.sessions`, the credential file, `profiles` or anywhere inside the profile tree refuses the whole removal, and deletion never follows links.
- If the slot's isolated browser is still running it is closed gracefully (your everyday browser is never touched); if the profile stays locked it is not force-deleted. You get "credentials removed, profile kept because it is in use"; close the window and re-run `-Remove <alias>` to clean the residue (this also cleans orphaned profiles without credentials).
- `.sessions\.token.sec`, `.sessions\config.json`, other slots and manual backups `<alias>.sec.bak-*` are never touched (same-alias backups are only listed). If `GPOOL_RESERVED_ACCOUNTS`, `GPOOL_ACCOUNT_MIN_INTERVAL_S`, `GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES` or `GPOOL_IMAGE_ACCOUNT_ORDER` still name the removed alias, a one-time reminder is printed; `$PROFILE` and `opencode.json` are never edited.
- Exit codes: `0` removed; `1` refused, cancelled or the credential could not be deleted (no change); `2` invalid arguments or non-interactive without `-Yes`; `3` credentials removed but the browser profile could not be deleted.

Setup script (`scripts\setup.ps1`): `-Dev` also installs the `dev` test dependencies (needed for `pytest`); `-Recreate` rebuilds `.venv`; `-Python <path>` picks the base interpreter.

### Loopback API Endpoints & Models

All endpoints bind strictly to `127.0.0.1`, enforce `Host: 127.0.0.1:<port>`, and require `Authorization: Bearer <64-hex-token>`:

| Endpoint | Purpose |
| --- | --- |
| `GET /v1/models` | Lists models currently available under the default pool's web chat policy. |
| `POST /v1/chat/completions` | OpenAI-compatible chat completions (SSE streaming, `reasoning_content`, tool calls, `<1ms` local title fast-path). |
| `GET /a/<scope>/v1/models` | Lists models available for a pinned account (`/a/work/v1/models`) or comma-separated sub-pool (`/a/work,backup/v1/models`). |
| `POST /a/<scope>/v1/chat/completions` | Account-pinned or sub-pool-isolated chat completions (standard OpenAI `base_url` compatible; never mutates global active slot or fails over outside `<scope>`). |
| `GET /v1/status` | Live in-memory pool snapshot (active slot, quotas, P95 latency, health, queue depth, recent logs). |
| `GET /v1/diag` | Redacted in-memory diagnostics for the last 15 requests (including `route_scope`, `queue_wait_ms`, `paced_ms`, `retry_after_s`), plus the last 50 canned-refusal and error-card samples (`recent_refusals`: `started_at` date and time, account, model, lengths, `error_card`, retry flags and `refusal_rules` only, never prompt or reply text). `refusal_rules` names the rule behind each canned reply: `error_card`, or a rule group plus its position in `app/generation.py`, such as `zh_stem:2`. |

- **Model names & reasoning suffix**: Models are discovered dynamically per account (commonly `gemini-auto`, `gemini-helium`, `gemini-neon`, `gemini-carbon`; `auto` / `default` fall back to `gemini-auto`). Model ids are always ASCII: discovery asks Google for English labels, and a label Google still localizes is mapped to its English name (for example `氦` → `gemini-helium`, `自动` → `gemini-auto`) or, if unknown, named `gemini-mode<N>` after its model mode; `gemini-mode<N>` also selects whichever model serves mode N (the image endpoint defaults to `gemini-mode1`). The retired `gemini-4-hydrogen` name (and `gemini-4-hydrogen-deep`) still resolves, to the model now serving the same mode (`gemini-helium`), and replies report the served model id. Fast native thinking is the default; append **`-deep`** (e.g. `gemini-helium-deep`) to opt into extended Deep Think mode.
- **Scoped account / sub-pool routing**: Any standard OpenAI client that only configures `base_url` + `api_key` + `model` can pin traffic to a single slot (`http://127.0.0.1:48963/a/work/v1`) or a comma-separated sub-pool (`http://127.0.0.1:48963/a/work,backup/v1`). Clients that support custom headers may alternatively pass `X-GPool-Account: work` or `work,backup` against `/v1/...` (conflicting path and header scopes are rejected with `400`). To keep dedicated batch slots out of default `/v1/...` load balancing, set `GPOOL_RESERVED_ACCOUNTS` (for example `GPOOL_RESERVED_ACCOUNTS=backup`).
- **Single-account route back-pressure**: A route pinned to one slot cannot fail over, so non-streaming requests on it answer `429` with `Retry-After` (at most `60`s) when the slot is busy, cooling, past its queue wait (capped at `60`s), or when upstream reports overload or error `1095` (`account_busy` / `upstream_busy`). Upstream pressure halves that slot's concurrency for pinned traffic (`4 -> 2 -> 1`, then a short pause using the `503` backoff, capped at `60`s); every 3 consecutive successes add one step back. Requests arriving during a pause wait in the queue when it ends within their budget.
- **Sub-pool back-pressure**: Non-streaming requests on a multi-account sub-pool (`/a/work,backup/v1`) try every slot in it at most once on failover-eligible errors, preferring slots with no upstream error since their last success over slots that only just left a cooldown. Repeated upstream `1095` on one slot cools it for `45 -> 180 -> 600 -> 1800`s, reset by one success. A busy sub-pool, a wait past the queue budget (capped at `60`s), or a sub-pool whose slots all reported overload or `1095` answers `429` with `Retry-After` in `1..60`s, never `502` / `503`. On any scoped non-streaming route an error card or canned error reply that survives the usual retry moves to another slot or answers `429`; it is never returned with `200`.
- **Background batch traffic**: Scoped non-streaming requests are treated as background batch traffic. They wait at least `GPOOL_BATCH_MIN_INTERVAL_S` after a slot's previous dispatch (on top of the slot's own interval) and leave a shared slot to interactive requests (default `/v1/...` and every streaming request) queued for it. Interactive requests ignore the batch interval.
- **Micro-batch coalescing**: Concurrent scoped non-streaming requests without tools or images that arrive within `GPOOL_BATCH_COALESCE_MS` for the same scope and model are merged into one upstream generation when they share at least 80% of their prompt lines: prompts ending with a JSON array `[{"id": <int>, "input": "<text>", ...}]` (the reply is split back by id), and single-text prompts whose last user message holds an instruction header ending in a `...:` line, at the first such line where the prompt reaches 200 characters, followed by one short passage (each request gets its own plain-text output). Prompt lines a request does not share travel with its own items as `context`; when the header/passage boundary is uncertain the requests are not merged. A lone request is sent unchanged. A merged reply that cannot be split exactly is never returned: each request still connected is then generated on its own.
- **Estimated token `usage`**: Both non-streaming responses (including the `<1ms` local title fast-path) and streaming responses return conservative locally estimated `usage` (`prompt_tokens`, `completion_tokens`, `total_tokens = prompt_tokens + completion_tokens`, covering visible text, `reasoning_content`, and serialized `tool_calls`). In streaming mode, `usage` is attached to the final chunk carrying `finish_reason` by default; pass `stream_options: {"include_usage": false}` to omit it.

### TUI 4 Views & Hotkeys

Canvas scales cleanly across `84×24` to `148×46` with DEC 2026 synchronized rendering, QuickEdit auto-disabled during run (restored on exit so clicks never freeze output), and animations active only while requests are routing:

- **`[1]` Overview (`总览`)** — 3D logo, account pool with 5h usage bars, live telemetry & 60s Braille waveform, and live request stream.
- **`[2]` Account Pool (`账号池`)** — Expanded dual-window (`5h` + `weekly`) quota bars, reset timestamps, and viewport scrolling.
- **`[3]` Live Logs (`日志`)** — Scrollable in-memory stream (up to 40 recent entries + active `LIVE` rows).
- **`[4]` Settings (`设置`)** — Interactive toggles for scheduling, failover, quota sync, account renewal, **copy client params** (Base URL + API key to the clipboard, `Enter` only, token never shown), **remove account slot** (`Enter` only), and hotkey reference.

| Key | Action |
| --- | --- |
| `1`–`4` / `Tab` / `←` `→` | Switch between Overview, Account Pool, Live Logs, and Settings |
| `↑` / `↓` (`k` / `j`) | Move selection cursor (Account Pool / Settings) or scroll Live Logs |
| `PgUp` / `PgDn` / `Home` / `End` | Page scroll or jump to newest/oldest entry in Live Logs (`[3]`) |
| `Enter` | Hot-switch to selected account (`[1]`/`[2]`) or run selected setting (`[4]`) |
| `Space` | Hot-switch selected account (`[1]`/`[2]`) or toggle switches in `[4]` *(does not trigger the account renewal, copy client params or remove account slot items)* |
| `Esc` | Cancel pending exit confirmation, or return to Overview (`[1]`) |
| `F1` | Jump to Settings & Hotkey Help (`[4]`) |
| `F2` / `A` | Add a new account or renew the currently selected slot via the isolated browser *(double-press within 3s if streaming)* |
| `Delete` / `F8` | Remove the highlighted slot from `[1]`/`[2]`: the gateway stops, the launcher lets you pick the slot, full clean by default or `K` to keep the browser profile, then type the alias to confirm *(double-press within 3s if streaming, `Esc` cancels; removing the active slot switches to the first remaining one, removing the last slot exits cleanly)* |
| `F3` / `F4` | Jump to Account Pool (`[2]`) or Live Logs (`[3]`) |
| `F5` / `L` | Toggle staggered multi-account load balancing |
| `F6` / `F` | Toggle automatic failover on 429 / quota limits |
| `F9` / `R` | Refresh live 5-hour / weekly web quota for the active account |
| `C` | Clear in-memory UI request log display |
| `Q` / `Ctrl+C` | Gracefully stop the gateway *(`Q` asks for 3s confirmation while streaming; `Ctrl+C` exits immediately)* |

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `GPOOL_TOKEN` | *(DPAPI file)* | Optional 64-char lowercase hex Bearer token override (takes precedence over `.sessions\.token.sec`). |
| `GPOOL_PROXY` / `HTTPS_PROXY` / `HTTP_PROXY` | *(direct)* | Optional upstream proxy URL (e.g. `http://127.0.0.1:<PROXY_PORT>`). Direct connection by default; never probes local ports. |
| `GPOOL_PREWARM_ACCOUNTS` | `1` | Conservative staggered background prewarm (`1.5s` stagger) of standby slots after startup. Set to `0` (`false`/`no`/`off`) to keep standby slots strictly lazy-on-demand. Keepalive stays at `180s`. |
| `GPOOL_ACCOUNT_CONCURRENCY` | `1` | Maximum concurrent upstream generations per account (`1..4`). Default `1` prevents burst-induced upstream `503` overload. |
| `GPOOL_MIN_INTERVAL_S` | `2.0` | Minimum dispatch interval in seconds between consecutive requests on the same account (`0..30`). |
| `GPOOL_PACING_JITTER_S` | `0.25` | Upper bound of random dispatch jitter in seconds (`0..5`) to desynchronize parallel bursts. |
| `GPOOL_POST_FINISH_GAP_S` | `0.5` | Minimum cool-off gap in seconds after a generation finishes before reusing the same slot (`0..10`). |
| `GPOOL_MAX_QUEUE_DEPTH` | `24` | Maximum queued requests per scope (`0..256`; default `/v1` always keeps dedicated headroom so scoped queues cannot starve it). |
| `GPOOL_QUEUE_TIMEOUT_S` | `90.0` | Maximum seconds a request may wait in the local queue before returning `503 gateway_queue_timeout` (`0..600`). |
| `GPOOL_503_BACKOFF_BASE_S` | `8.0` | Initial per-account exponential backoff seconds on upstream HTTP `503` (`1..120`, never marks `needs_renew`). |
| `GPOOL_503_BACKOFF_MAX_S` | `60.0` | Maximum per-account exponential backoff seconds on consecutive upstream HTTP `503` (`base..300`). |
| `GPOOL_LIMIT_CONCURRENCY` | `64` | Uvicorn concurrent HTTP connection limit (`16..512`). |
| `GPOOL_RETRYABLE_503` | `0` | Controls `x-should-retry` on non-streaming HTTP `503` responses (`0` = `false` + `Retry-After` to avoid SDK retry amplification; `1` = `true`). Streaming `503` failures are delivered as SSE error events after the initial `200 OK` header. |
| `GPOOL_RESERVED_ACCOUNTS` | *(unset)* | Comma-separated account aliases excluded from unscoped `/v1/...` scheduling and failover while remaining reachable via `/a/<scope>/v1` or `X-GPool-Account`. |
| `GPOOL_ACCOUNT_MIN_INTERVAL_S` | *(unset)* | Optional comma-separated per-account minimum dispatch interval overrides in seconds (`alias=seconds`, case-insensitive, e.g. `batch=35,work=0`; invalid, negative, or non-finite entries log a warning and are ignored). |
| `GPOOL_BATCH_MIN_INTERVAL_S` | `0` | Minimum seconds between a slot's previous dispatch and a background batch (scoped non-streaming) dispatch on it; the effective gap is the larger of this and the slot's own interval. Interactive traffic ignores it. Invalid, negative, or non-finite values log a warning and are ignored. Shown as `batch_min_interval_s` in `GET /v1/status`. |
| `GPOOL_BATCH_COALESCE_MS` | `250` | Micro-batch coalescing window in milliseconds for scoped non-streaming requests. Set `<= 0` to disable coalescing. |
| `GPOOL_BATCH_COALESCE_MAX_CHARS` | `12000` | Largest merged prompt in characters; a window that reaches it is dispatched at once. |
| `GPOOL_BATCH_COALESCE_MAX_ITEMS` | `48` | Largest number of merged items; a window that reaches it is dispatched at once. |
| `GPOOL_BATCH_TEXT_ANCHOR` | *(unset)* | Optional exact line (trailing blanks ignored) that ends the instruction header of single-text requests, for clients whose prompts wrap one instruction block inside another. When set, the header ends at the first such line in the last user message and everything after it is the passage; requests without that line are not coalesced as single-text. When unset, the header end is found heuristically. `GET /v1/status` reports only `batch_text_anchor_set`, never the line itself. |
| `GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES` | *(unset)* | Optional comma-separated per-account concurrency caps (`alias=1..4`, case-insensitive, e.g. `batch=1`; caps both standard routing and single-account adaptive recovery; invalid or non-positive entries log a warning and are ignored). |
| `GPOOL_TOOL_OUTPUT_KEEP_RECENT` | `3` | Number of most recent tool outputs kept verbatim when translating long conversations; earlier oversized tool outputs are head/tail-truncated. Set `<= 0` (e.g. `0`) to disable truncation. |
| `GPOOL_TOOL_OUTPUT_MAX_CHARS` | `3600` | Character threshold and cap for head/tail-truncating older tool outputs outside `GPOOL_TOOL_OUTPUT_KEEP_RECENT` (keeps up to 1500 head and 1500 tail chars plus an omission marker). Set `<= 0` to disable truncation. |
| `GPOOL_DIAG_PREVIEW` | `0` | Troubleshooting only: set to `1` and restart to add redacted `prompt_head` / `prompt_tail` previews (up to 220 characters each) to `recent_requests` in `GET /v1/diag`. By default no prompt text is kept. |
| `GPOOL_PROMPT_FILTER` | *(unset)* | Optional path to a local `.py` prompt filter plugin. |

<details>
<summary>Optional: Local Prompt Filter Plugin Hooks (<code>GPOOL_PROMPT_FILTER</code>)</summary>

Point `GPOOL_PROMPT_FILTER` to a trusted local `.py` file implementing any of these optional hooks (errors log one warning and pass text through unchanged; edits to the configured plugin file take effect automatically on the next request, and a restart is only needed when changing the `GPOOL_PROMPT_FILTER` path):

| Hook | Input | Return |
| --- | --- | --- |
| `mask_text(text)` | Text entering built-in local path masking | Masked text |
| `filter_section(section)` | Each system instruction section | Replacement text, or `None` to keep built-in cleaning |
| `filter_message(text, *, role, view)` | Each message before built-in cleaning (`view`: `full` / `latest` / `title`) | Filtered text |

</details>

### Offline Verification & Local Benchmark

All checks run completely offline with zero Google credentials or external network traffic:

```powershell
# 1. Offline loopback security & clean-shutdown probe
.\.venv\Scripts\python.exe -B -m app --offline-probe

# 2. Full unit & integration test suite (requires .\scripts\setup.ps1 -Dev)
.\.venv\Scripts\pytest.exe -q

# 3. Offline performance regression benchmark (streaming, 200 KB inbound, E2E)
.\.venv\Scripts\python.exe scripts\bench_local.py

# 4. Zero-leak repository sanitization gate
.\.venv\Scripts\python.exe scripts\check_sanitized.py
```

*(Optional: place an untracked `.sanitize-blocklist` at the repo root with `sha256:<first 16 hex of lowercase word>` or `port:<number>` lines to enforce personal identifier/port checks; without it, `check_sanitized.py` prints `[SKIP]` for private rules and runs generic checks.)*

---

## Troubleshooting

- **Expired cookie / `EXPIRED` or verification challenge**: Select the affected slot with `↑` / `↓` in the TUI and press **`F2`** (it pre-selects that slot automatically), or run `.\Start-GeminiPool.ps1 -Account <alias> -Refresh` to sign in again in the isolated browser; closing the window imports the new cookies automatically.
- **Model unavailable or skipped on a specific account**: `gpool` inspects each account's web chat policy rather than guessing from errors. If a model appears in the account list but has no chat policy entry (for example, a Plus slot without `gemini-neon` or a Pro slot without `gemini-carbon`), that slot marks the model locked and multi-account routing skips it automatically. Check `GET /v1/models` or switch to / add an account with access.
- **Upstream connection timeouts behind a local proxy**: `gpool` connects directly by default and never auto-probes local ports. Save your proxy once (or accept the system-proxy prompt), or set it for the current shell only:
  ```powershell
  .\gpool -Proxy http://127.0.0.1:<PROXY_PORT>
  # Or for the current shell only:
  $env:GPOOL_PROXY = "http://127.0.0.1:<PROXY_PORT>"
  .\gpool
  ```
- **`gpool.exe` shows a hint and exits with code `2`**: `.venv\Scripts\gpool.exe` is only for the launcher's piped session payload. Start with `.\gpool` instead.
- **Client cannot connect with `localhost`**: Use `http://127.0.0.1:<port>/v1` as the base URL.
- **Missing symbols or import errors after `git pull`**: When `vendor/gemini_webapi` or `pyproject.toml` changes, refresh the editable install (or rebuild `.venv`):
  ```powershell
  .\scripts\setup.ps1
  # Or for a clean rebuild:
  .\scripts\setup.ps1 -Recreate
  ```
- **Port already in use / token mismatch**: Close any existing `gpool` window or pass `-Port <1024..65535>`.

---

## Privacy, Security & Licensing

- **Privacy & Storage**: Every upstream request uses **temporary chat mode (`temporary=True`)** by default so local API traffic does not clutter your Google account conversation history. Cookie rotation, request logs, and `/v1/diag` telemetry remain strictly in memory with zero disk cache; saved tokens and cookies live only under `.sessions\` encrypted with current-user Windows DPAPI.
- **License**: This repository as a whole is licensed under **GNU AGPL-3.0-or-later** (`AGPL-3.0-or-later`) — see [`LICENSE`](LICENSE).
- **Upstream Acknowledgements**:
  - Gateway core adapted from [`Avasz/gemini-web-to-openai-proxy`](https://github.com/Avasz/gemini-web-to-openai-proxy) (`Copyright (c) 2026 avasz`, MIT License).
  - Vendored client (`vendor/gemini_webapi/`) derived from [`HanaokaYuzu/Gemini-API`](https://github.com/HanaokaYuzu/Gemini-API) (`UZQueen`, `AGPL-3.0-or-later`), modified for strict endpoint allowlisting, zero disk cache, explicit proxy opt-in, and offline fixture testing.
  - Full notices and AGPL-3.0 §5(a) modification details are recorded in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
