# Third-Party Notices & Upstream Licensing

`gpool` as a combined work is licensed under the **GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`)** (see [`LICENSE`](LICENSE)), in accordance with AGPL-3.0 §5(c). It incorporates and modifies code from the following upstream open-source projects, whose original copyright and license notices are preserved below.

---

## 1. `Avasz/gemini-web-to-openai-proxy` (MIT License)

- **Repository**: <https://github.com/Avasz/gemini-web-to-openai-proxy>
- **Author**: `avasz`
- **Original License**: MIT License
- **Affected Paths**: `app/` (local OpenAI-compatible gateway core, extended in `gpool` with multi-account pooling, TUI dashboard, prompt sanitization, and OpenCode integration)

### Original MIT License Text

```text
MIT License

Copyright (c) 2026 avasz

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 2. `HanaokaYuzu/Gemini-API` (`gemini-webapi`, `AGPL-3.0-or-later`)

- **Repository**: <https://github.com/HanaokaYuzu/Gemini-API>
- **Author**: `UZQueen`
- **Original License**: GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`); full text included in [`LICENSE`](LICENSE) and [`vendor/LICENSE`](vendor/LICENSE).
- **Affected Paths**: `vendor/gemini_webapi/`

### Summary of Modifications (AGPL-3.0 §5(a) — 2026-12-09 to 2026-12-14)

Modified by `Qua-Drant` on **2026-12-09**, **2026-12-10**, **2026-12-11**, **2026-12-12**, **2026-12-13**, and **2026-12-14** for `gpool`:

#### 2026-12-09 — Transport Hardening, Credential Isolation & Fail-Closed Stubs
1. **Restricted Endpoint Allowlist & Verification Guards** (`vendor/gemini_webapi/utils/local_transport.py`, `vendor/gemini_webapi/exceptions.py`):
   - Added `SessionTransport` restricting upstream requests to a fixed allowlist (`Endpoint.INIT`, `Endpoint.BATCH_EXEC`, `Endpoint.GENERATE`, `Endpoint.ROTATE_COOKIES`).
   - Added HTTP/HTML verification challenge detection (`check_response`, `check_stream_fragment`) and `MissingSessionError` / `ServerVerificationRequired` exception types.
2. **Explicit Proxy Opt-In & Loopback Offline Fixture Support** (`vendor/gemini_webapi/utils/local_transport.py`, `vendor/gemini_webapi/utils/get_access_token.py`, `vendor/gemini_webapi/client.py`):
   - Defaults to direct upstream connections with zero automatic local port probing; proxies are only used when explicitly configured via `GPOOL_PROXY`, `HTTPS_PROXY`, or `HTTP_PROXY`, rejecting runtime proxy/TLS-verification overrides with `PermissionError`.
   - Added loopback `fixture_port` routing for deterministic offline testing without contacting external Google endpoints.
3. **Zero Disk Cookie Cache, Disabled Browser Extraction & Disabled Media/File I/O** (`vendor/gemini_webapi/utils/rotate_1psidts.py`, `vendor/gemini_webapi/utils/load_browser_cookies.py`, `vendor/gemini_webapi/utils/upload_file.py`, `vendor/gemini_webapi/types/image.py`, `vendor/gemini_webapi/types/video.py`, `vendor/gemini_webapi/client.py`):
   - Disabled all on-disk cookie cache read/write/migration helpers (`save_cookies`, `get_cookie_cache_dir`, `clear_cookies_cache`, etc.) and kept cookie rotation strictly in memory.
   - Disabled `load_browser_cookies`, `upload_file`, non-text generation (`files`/`gem`/`deep_research`), and all `Image`/`Video`/`GeneratedMedia` download/save methods with fail-closed `PermissionError` stubs.
4. **Optional `__Secure-1PSIDTS`, Extra Host Cookies & Stream Cleanup** (`vendor/gemini_webapi/client.py`, `vendor/gemini_webapi/utils/get_access_token.py`, `vendor/gemini_webapi/utils/local_transport.py`):
   - Allowed initialization with `__Secure-1PSID` when `__Secure-1PSIDTS` is absent, added in-memory `extra_cookies` injection scoped to Google domains, and hardened credential clearing on `close()`.

#### 2026-12-10 — Model Policy Parsing, Numeric Error Preservation & Lossless Streaming Fast Paths
5. **Chat Model Policy Parsing** (`vendor/gemini_webapi/types/availablemodel.py`, `vendor/gemini_webapi/client.py`):
   - Added `part_body[24]` chat policy parsing (`parse_policy`, `policy_flags_for`, `row_flags_of`) and `locked` / `row_flags` / `policy_flags` fields on `AvailableModel` so models offered only as upgrades or omitted from the chat surface are marked unavailable.
6. **Numeric Error Code Preservation & Version Tag** (`vendor/gemini_webapi/exceptions.py`, `vendor/gemini_webapi/client.py`, `vendor/pyproject.toml`):
   - Added optional numeric `error_code` on `APIError` and tagged vendored distribution metadata as `0.0.post2+gpool`.
7. **Lossless Streaming & Parsing Hot-Path Optimization** (`vendor/gemini_webapi/utils/parsing.py`, `vendor/gemini_webapi/types/candidate.py`, `vendor/gemini_webapi/client.py`, `vendor/gemini_webapi/utils/local_transport.py`):
   - Added C-level UTF-16 scanning fast paths and delayed cursor compaction to `StreamingFrameParser` while preserving exact UTF-16 code-unit frame boundaries.
   - Added `IncrementalHtmlUnescaper`, `&` precheck in `Candidate.decode_html`, `model_construct` fast path, and `_parse_candidate` short-circuits.

#### 2026-12-11 — Error Cards, Tool Flags, Temporary-Session Isolation & Thorough Slimming
8. **Error-Card Detection & Model Tool Flags** (`vendor/gemini_webapi/client.py`, `vendor/gemini_webapi/constants.py`, `vendor/gemini_webapi/types/candidate.py`, `vendor/gemini_webapi/types/modeloutput.py`):
   - Added `is_error_card` detection and `error_card` flag/property on `Candidate` / `ModelOutput`.
   - Added `TOOL_FLAG_INDEX = 49` and `MODEL_TOOL_FLAGS = {3: 40, 8: 40}` for 4 Neon and 4 Carbon generation requests.
9. **Temporary-Session Memory Isolation & `GzXR5e` Cleanup** (`vendor/gemini_webapi/constants.py`, `vendor/gemini_webapi/client.py`):
   - Aligned temporary-chat memory-isolation flags (`inner[68] = 2`, model header `[7] = 1` via `build_model_header(..., temporary=True)`).
   - Added bounded asynchronous `GRPC.DELETE_CONVERSATION` (`GzXR5e`) cleanup on `_generate` exit (via `aclosing` / `finally`, cancelled and drained on `close()`) for temporary requests carrying `49=40`.
10. **Strict Per-Instance `extra_cookies` & Lightweight `stream_diag`** (`vendor/gemini_webapi/utils/local_transport.py`, `vendor/gemini_webapi/client.py`):
    - Retired legacy global `_EXTRA_COOKIES` helpers in favor of strict per-instance `SessionTransport._extra_cookies` isolation (cleared on `close()`).
    - Added optional `stream_diag` dict output for lightweight `stream_exit` reporting without `ChatSession`.
11. **Stage 2B Thorough Slimming & Zero-Dependency Logging** (`vendor/gemini_webapi/`, `vendor/pyproject.toml`):
    - Removed unused mixins (`components/chat_mixin.py`, `components/gem_mixin.py`, `components/research_mixin.py`, `components/__init__.py`), unused types/helpers (`types/chathistory.py`, `types/chatinfo.py`, `types/gem.py`, `types/research.py`, `types/researchresult.py`, `utils/decorators.py`, `utils/research.py`), `ChatSession` / `start_chat`, deprecated `Model` enum / `warn_deprecated_model` / `_resolve_enum_model`, unused `GRPC`/`Field`/upload helpers (`_generate_random_name`, `parse_file_name`), unreachable `_generate` branches (`auto_close`/`auto_refresh`/watchdog/`_quota_reset_hint`/`_recent_chats`/`deep_research`/`gem`/`files` body), and legacy `compute_deltas` / `get_delta_by_fp_len` delta computation, while preserving all 18 fail-closed `PermissionError` stubs.
    - Replaced third-party `loguru` in `vendor/gemini_webapi/utils/logger.py` with a zero-dependency stdlib `logging` wrapper defaulting to `NullHandler` (`propagate=False`) and removed `loguru` from `pyproject.toml` and `vendor/pyproject.toml`.
12. **Zero-Disk In-Memory Image Input Upload** (`vendor/gemini_webapi/constants.py`, `vendor/gemini_webapi/utils/local_transport.py`, `vendor/gemini_webapi/utils/upload_file.py`, `vendor/gemini_webapi/utils/__init__.py`, `vendor/gemini_webapi/client.py`):
    - Re-enabled `Endpoint.UPLOAD` (`https://content-push.googleapis.com/upload`) and `Headers.UPLOAD` (`X-Tenant-Id: bard-storage`) in `_ALLOWED` exclusively for `POST` requests over a dedicated cookieless `AsyncSession` (zero `.google.com` cookie forwarding, `Cookie` headers stripped, `discard_cookies=True`, and `fixture_port` loopback rewriting for offline testing), plus `multipart` pass-through in `SessionTransport.request`.
    - Added pure-memory `upload_file_bytes` using `curl_cffi.CurlMime` with guaranteed `close()` cleanup, strict `SessionTransport` / proxy-override guards, and HTTP 200 non-empty handle verification while keeping path-based `upload_file(...)` fail-closed with `PermissionError`.
    - Added optional pure-bytes `images` parameter to `GeminiClient.generate_content`, `generate_content_stream`, and `_generate` to upload per-account images on demand and populate `StreamGenerate` `req_file_data` while keeping `files`/`gem`/`deep_research` fail-closed and preserving PR #23 temporary-session isolation and `GzXR5e` cleanup.

#### 2026-12-12 — Cookieless Upload Validation Hardening & Timeout/Header Cleanup
13. **Cookieless Upload Response Validation, Timeout Catching & Bytes Cookie Stripping** (`vendor/gemini_webapi/utils/upload_file.py`, `vendor/gemini_webapi/utils/local_transport.py`, `vendor/gemini_webapi/client.py`):
    - Replaced generic `check_response(response)` in `upload_file_bytes` with dedicated cookieless upload validation: `HTTP 429` raises `TemporarilyBlockedError`, all other non-`200` statuses raise `APIError(..., status_code=status)` (never `ServerVerificationRequired` or `AuthError`), and `HTTP 200` accepts plain-text handles even under `Content-Type: text/html; charset=UTF-8` while rejecting `_HTML_START`/`_VERIFICATION` bodies, empty handles, or handles containing internal `\r`, `\n`, `\x00`, or `<` with `APIError(..., status_code=200)`.
    - Updated `upload_file_bytes`, `GeminiClient._generate`, and `GeminiClient._batch_execute` to catch `curl_cffi.requests.exceptions.Timeout` instead of unused `ReadTimeout`.
    - Hardened `Endpoint.UPLOAD` header filtering in `SessionTransport.request` to decode `(bytes, bytearray)` header keys via `latin-1` before `.strip().lower()` `Cookie` comparison.

#### 2026-12-13 — Controlled Image Generation With Isolated In-Memory Image Fetch
14. **Pinned Three-Hop Generated-Image Fetch** (new file `vendor/gemini_webapi/utils/image_fetch.py`):
    - Added `fetch_generated_image`, which downloads one generated image into memory over a fixed chain (`lh[3-6].googleusercontent.com/gg-dl/` → `work.fife.usercontent.google.com/rd-gg-dl/` → `lh[3-6].googleusercontent.com/rd-gg-dl/`, at most two redirects) using a new short-lived `AsyncSession` per hop (`allow_redirects=False`, `max_redirects=0`, `retry=0`, `verify=True`, `trust_env=False`, `discard_cookies=True`, empty-jar assertions before and after each hop, cleared and closed in `finally`), never through `SessionTransport` and without changing `_ALLOWED`.
    - Only the relay hop carries cookies: a positive allowlist (`__Secure-1PSID`, `__Secure-1PSIDTS`, non-empty values read from the live client jar) written as true host-only, secure cookies for `work.fife.usercontent.google.com`; `Set-Cookie` is never written back and an attempt to set either allowlisted cookie aborts the download.
    - Added per-hop URL/`Location` validation (https only; no userinfo, `@`, backslash, control or whitespace characters, non-default ports, IP literals, trailing dots, non-ASCII/IDNA hosts, protocol-relative or dot-segment paths), a fixed size-suffix allowlist (`""`, `=s512`, `=s2048`, `=s0`), direct-mode DNS checks against private/loopback/link-local/reserved answers, a 20 s per-hop and 30 s per-chain deadline, a 16 MiB cap, PNG/JPEG/WebP magic and `Content-Type` agreement, and credential-free error mapping (challenge → `ServerVerificationRequired`, `401` → `AuthError`, `429` → `TemporarilyBlockedError` subclass, other statuses → `APIError` subclass).
15. **Image Generation Entry Point & Redacted Image Repr** (`vendor/gemini_webapi/client.py`, `vendor/gemini_webapi/types/image.py`):
    - Added `GeminiClient.generate_image`, which runs a temporary-chat generation, reads only `candidate.generated_images`, fetches the bytes before any cleanup, and then deletes the temporary chat (`GzXR5e`) in `finally` under `asyncio.shield` with the existing 10 s bound for any returned `cid`; added private `_generate` options (`cleanup_sink`, `upload_settle_s`) whose defaults keep existing chat calls unchanged.
    - `Image.__repr__` / `__str__` now print only the link host and length; `save` / `_perform_save` remain fail-closed `PermissionError` stubs.

#### 2026-12-14 — Image Generation Review Fixes
16. **Image Header Bounds & No-Image Reply Category** (`vendor/gemini_webapi/utils/image_fetch.py`, `vendor/gemini_webapi/client.py`):
    - `image_dimensions` stops at the JPEG end-of-image marker (`0xFFD9`) and rejects any width or height above 65535.
    - When a reply carries no generated image, `generate_image` attaches the reply text to `ImageGenerationError` in memory only (the exception message stays fixed) so the gateway can record a sanitized reply category and length.
