# Modified 2026-12-09 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Added restricted endpoint allowlist, interactive verification detection,
# explicit GPOOL_PROXY/HTTPS_PROXY/HTTP_PROXY opt-in (direct by default, no local port probing),
# per-instance in-memory extra cookie injection, and loopback fixture_port support for offline testing.
# Modified 2026-12-11: retired legacy single-account global _EXTRA_COOKIES helpers in favor of strict
# per-instance SessionTransport._extra_cookies isolation; allowlisted POST Endpoint.UPLOAD via a
# cookieless upload session with multipart forwarding and fixture_port loopback rewriting.
# Modified 2026-12-12: decode bytes/bytearray header keys via latin-1 when stripping Cookie on Endpoint.UPLOAD.
"""Allow only fixed authenticated endpoints over explicit proxy, direct transport, or synthetic fixture."""

from __future__ import annotations

from collections.abc import Mapping
import os
import re
from urllib.parse import urlsplit

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession, Response

from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS, Endpoint
from gemini_webapi.exceptions import (
    APIError,
    AuthError,
    ServerVerificationRequired,
    TemporarilyBlockedError,
)

_ALLOWED = {
    Endpoint.INIT: "GET",
    Endpoint.BATCH_EXEC: "POST",
    Endpoint.GENERATE: "POST",
    Endpoint.ROTATE_COOKIES: "POST",
    Endpoint.UPLOAD: "POST",
}
_VERIFICATION = re.compile(
    r"/sorry/|/signin/v\d+/challenge|/challenge/recaptcha|"
    r"<(?:form|iframe)[^>]{0,512}(?:consent\.google|accounts\.google|recaptcha)|"
    r"<title>\s*(?:sign in|before you continue|verify|unusual traffic|security check|"
    r"just a moment|attention required|captcha|human verification)|"
    r'class\s*=\s*["\x27][^"\x27]{0,128}g-recaptcha|id\s*=\s*["\x27]captcha',
    re.I,
)
_HTML_START = re.compile(r"^\s*<(?:!doctype\s+html|html|head|body|form)\b", re.I)

_GEMINI_HOST_COOKIES = frozenset({"OSID", "__Secure-OSID", "OTZ", "COMPASS"})
_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})


def _is_cookie_header_name(key: object) -> bool:
    name = key.decode("latin-1") if isinstance(key, (bytes, bytearray)) else str(key)
    return name.strip().lower() == "cookie"


def _detect_local_proxy() -> str | None:
    """Return an explicitly configured proxy URL from env, or None for direct connection."""
    for env_key in ("GPOOL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        raw = (os.environ.get(env_key) or "").strip().rstrip("/")
        if not raw:
            continue
        parsed = urlsplit(raw)
        if parsed.scheme.lower() in _ALLOWED_PROXY_SCHEMES and parsed.hostname:
            return raw
    return None


def check_response(response: Response, *, init: bool = False, stream: bool = False) -> None:
    status = response.status_code
    if 300 <= status < 400 or status == 403:
        raise ServerVerificationRequired("Google requires verification or denied access.")
    if status == 401:
        raise AuthError("The Google session has expired.")
    if status == 429:
        raise TemporarilyBlockedError("Google rate-limited the request.")
    if not 200 <= status < 300:
        raise APIError("Google returned an unexpected HTTP status.", status_code=status)

    content_type = response.headers.get("content-type", "").lower()
    if not init and "text/html" in content_type:
        raise ServerVerificationRequired("Google returned an interactive verification page.")
    if not stream and (
        _VERIFICATION.search(response.text) or (not init and _HTML_START.match(response.text))
    ):
        raise ServerVerificationRequired("Google returned an interactive verification page.")


def check_stream_fragment(fragment: str) -> None:
    if not fragment or fragment[0] not in "\ufeff \t\r\n<":
        return
    prefix = fragment.lstrip("\ufeff \t\r\n")
    if not prefix or prefix[0] != "<":
        return
    if _HTML_START.match(prefix) or _VERIFICATION.search(prefix):
        raise ServerVerificationRequired("Google returned an interactive verification page.")


class SessionTransport(AsyncSession):
    """Async HTTP/2 transport restricted to Gemini endpoints."""

    def __init__(
        self,
        *,
        fixture_port: int | None = None,
        impersonate=None,
        extra_cookies: dict[str, str] | None = None,
    ):
        if fixture_port is not None and (type(fixture_port) is not int or not 1024 <= fixture_port <= 65535):
            raise ValueError("Invalid loopback fixture port.")
        self.fixture_port = fixture_port
        local_proxy = None if fixture_port is not None else _detect_local_proxy()
        self.local_proxy = local_proxy
        self._extra_cookies: dict[str, str] = (
            {
                k: v
                for k, v in extra_cookies.items()
                if k and v and k not in (COOKIE_1PSID, COOKIE_1PSIDTS)
            }
            if extra_cookies
            else {}
        )
        curl_opts = (
            {CurlOpt.PROXY: b"", CurlOpt.NOPROXY: b"*"}
            if local_proxy is None
            else {CurlOpt.NOPROXY: b"127.0.0.1,localhost"}
        )
        self._curl_opts = curl_opts
        self._upload_session: AsyncSession | None = None
        super().__init__(
            impersonate="chrome" if fixture_port is None else None,
            proxy=local_proxy,
            verify=True,
            trust_env=False,
            allow_redirects=False,
            retry=0,
            curl_options=curl_opts,
        )

    def _get_upload_session(self) -> AsyncSession:
        """Lazily create a dedicated cookieless session for content-push uploads."""
        if self._upload_session is None:
            self._upload_session = AsyncSession(
                impersonate="chrome" if self.fixture_port is None else None,
                proxy=self.local_proxy,
                verify=True,
                trust_env=False,
                allow_redirects=False,
                retry=0,
                curl_options=self._curl_opts,
            )
        return self._upload_session

    async def close(self) -> None:
        upload_session, self._upload_session = self._upload_session, None
        try:
            if upload_session is not None:
                upload_session.cookies.clear()
                await upload_session.close()
        finally:
            await super().close()

    async def request(
        self,
        method,
        url,
        *,
        headers=None,
        params=None,
        data=None,
        multipart=None,
        stream=False,
    ):
        if _ALLOWED.get(url) != method:
            raise PermissionError("The upstream endpoint is disabled.")
        if not any(c.name == COOKIE_1PSID and c.value and not c.is_expired() for c in self.cookies.jar):
            raise AuthError("The authenticated Google __Secure-1PSID cookie is unavailable.")

        if url == Endpoint.UPLOAD:
            self._check_session_closed()
            target_url = (
                f"http://127.0.0.1:{self.fixture_port}{urlsplit(url).path}"
                if self.fixture_port is not None
                else url
            )
            if isinstance(headers, Mapping):
                upload_headers = {k: v for k, v in headers.items() if not _is_cookie_header_name(k)}
            elif headers:
                upload_headers = [(k, v) for k, v in headers if not _is_cookie_header_name(k)]
            else:
                upload_headers = None
            upload_session = self._get_upload_session()
            return await upload_session.request(
                method,
                target_url,
                headers=upload_headers,
                params=params,
                data=data,
                multipart=multipart,
                stream=stream,
                timeout=self.timeout,
                discard_cookies=True,
            )

        extras = self._extra_cookies
        if self.fixture_port is None and extras:
            existing = {c.name for c in self.cookies.jar}
            for _k, _v in extras.items():
                if _k not in existing and _v:
                    _dom = (
                        "gemini.google.com"
                        if (_k in _GEMINI_HOST_COOKIES or _k.startswith("__Host-"))
                        else ".google.com"
                    )
                    self.cookies.set(_k, _v, domain=_dom, secure=True)

        if self.fixture_port is not None:
            url = f"http://127.0.0.1:{self.fixture_port}{urlsplit(url).path}"
            auth = {c.name: c.value for c in self.cookies.jar if c.name in (COOKIE_1PSID, COOKIE_1PSIDTS)}
            headers = {**(headers or {}), "Cookie": "; ".join(f"{k}={v}" for k, v in auth.items())}

        response = await super().request(
            method, url, headers=headers, params=params, data=data, multipart=multipart, stream=stream
        )
        if self.fixture_port is not None:
            for cookie in response.cookies.jar:
                if cookie.name in (COOKIE_1PSID, COOKIE_1PSIDTS):
                    for current in list(self.cookies.jar):
                        if current.name == cookie.name and current.domain != ".google.com":
                            self.cookies.delete(current.name, domain=current.domain, path=current.path)
                    self.cookies.set(cookie.name, cookie.value, domain=".google.com", secure=True)
        return response
