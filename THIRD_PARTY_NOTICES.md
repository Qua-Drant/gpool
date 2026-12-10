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

### Summary of Modifications (AGPL-3.0 §5(a) — 2026-12-09)

Modified by `Qua-Drant` on **2026-12-09** for `gpool`:

1. **Restricted Endpoint Allowlist & Verification Guards** (`vendor/gemini_webapi/utils/local_transport.py`, `vendor/gemini_webapi/exceptions.py`):
   - Added `SessionTransport` restricting upstream requests to a fixed allowlist (`Endpoint.INIT`, `Endpoint.BATCH_EXEC`, `Endpoint.GENERATE`, `Endpoint.ROTATE_COOKIES`).
   - Added HTTP/HTML verification challenge detection (`check_response`, `check_stream_fragment`) and `MissingSessionError` / `ServerVerificationRequired` exception types.
2. **Explicit Proxy Opt-In & Loopback Offline Fixture Support** (`vendor/gemini_webapi/utils/local_transport.py`, `vendor/gemini_webapi/utils/get_access_token.py`, `vendor/gemini_webapi/client.py`):
   - Defaults to direct upstream connections with zero automatic local port probing; proxies are only used when explicitly configured via `GPOOL_PROXY`, `HTTPS_PROXY`, or `HTTP_PROXY`.
   - Added loopback `fixture_port` routing for deterministic offline testing without contacting external Google endpoints.
3. **Zero Disk Cookie Cache & Disabled Browser Cookie Extraction** (`vendor/gemini_webapi/utils/rotate_1psidts.py`, `vendor/gemini_webapi/utils/load_browser_cookies.py`):
   - Disabled all on-disk cookie cache read/write/migration helpers (`save_cookies`, `get_cookie_cache_dir`, `clear_cookies_cache`, etc.) and kept cookie rotation strictly in memory.
   - Disabled `load_browser_cookies` so the gateway never reads browser profiles directly.
4. **Optional `__Secure-1PSIDTS`, Extra Host Cookies & Stream Cleanup** (`vendor/gemini_webapi/client.py`, `vendor/gemini_webapi/utils/get_access_token.py`, `vendor/gemini_webapi/utils/local_transport.py`):
   - Allowed initialization with `__Secure-1PSID` when `__Secure-1PSIDTS` is absent, added optional in-memory `extra_cookies` injection scoped to Google domains, and hardened credential clearing on `close()`.
