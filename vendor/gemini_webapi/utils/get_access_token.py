# Modified 2026-12-09 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Restricted initialization to operator-supplied in-memory cookies via
# SessionTransport with optional __Secure-1PSIDTS, extra_cookies, and loopback fixture_port support.
"""Single authenticated initialization with operator-supplied in-memory cookies."""

import re
from typing import NamedTuple

from curl_cffi.requests import BrowserTypeLiteral, Cookies, Response

from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS, Endpoint, Headers
from gemini_webapi.exceptions import AuthError, MissingSessionError

from .local_transport import SessionTransport, check_response
from .rotate_1psidts import extract_cookie_value


class InitSession(NamedTuple):
    access_token: str
    build_label: str | None
    session_id: str | None
    language: str | None
    push_id: str | None
    client: SessionTransport


_DOMAIN_NAME = "google.com"
_COOKIE_DOMAIN = f".{_DOMAIN_NAME}"
_COOKIE_PATH = "/"

_ACCESS_TOKEN_RE = re.compile(r'"SNlM0e":\s*"(.*?)"')
_BUILD_LABEL_RE = re.compile(r'"cfb2h":\s*"(.*?)"')
_SESSION_ID_RE = re.compile(r'"FdrFJe":\s*"(.*?)"')
_LANGUAGE_RE = re.compile(r'"TuX5cc":\s*"(.*?)"')
_PUSH_ID_RE = re.compile(r'"qKIAYe":\s*"(.*?)"')


def _to_jar(base_cookies: dict | Cookies) -> Cookies:
    """Normalize user provided cookies into a `Cookies` jar, dropping expired/empty ones."""
    jar = Cookies()
    if isinstance(base_cookies, Cookies):
        for cookie in base_cookies.jar:
            if cookie.value and not cookie.is_expired():
                jar.set(
                    str(cookie.name),
                    str(cookie.value),
                    domain=cookie.domain,
                    path=cookie.path,
                    secure=cookie.secure,
                )
    else:
        for name, value in base_cookies.items():
            if value:
                jar.set(
                    name,
                    value,
                    domain=_COOKIE_DOMAIN,
                    path=_COOKIE_PATH,
                    secure=True,
                )

    return jar


def _extract_payload(
    response: Response,
) -> tuple[str | None, str | None, str | None, str | None, str | None] | None:
    """Extract init values from an init response, or `None` if the page carries none of them."""
    access_token = _ACCESS_TOKEN_RE.search(response.text)
    build_label = _BUILD_LABEL_RE.search(response.text)
    session_id = _SESSION_ID_RE.search(response.text)
    language = _LANGUAGE_RE.search(response.text)
    push_id = _PUSH_ID_RE.search(response.text)
    if not (access_token or build_label or session_id or language or push_id):
        return None

    return (
        access_token.group(1) if access_token else None,
        build_label.group(1) if build_label else None,
        session_id.group(1) if session_id else None,
        language.group(1) if language else None,
        push_id.group(1) if push_id else None,
    )


async def get_access_token(
    base_cookies: dict | Cookies,
    proxy: str | None = None,
    verbose: bool = False,
    impersonate: BrowserTypeLiteral | None = None,
    verify: bool = True,
    *,
    fixture_port: int | None = None,
    extra_cookies: dict[str, str] | None = None,
) -> InitSession:
    if proxy is not None or verify is not True:
        raise PermissionError("Proxy overrides and disabled TLS verification are forbidden.")
    jar = _to_jar(base_cookies)
    if not extract_cookie_value(jar, COOKIE_1PSID):
        raise MissingSessionError("Google __Secure-1PSID session cookie is required.")

    client = SessionTransport(
        fixture_port=fixture_port,
        impersonate=impersonate,
        extra_cookies=extra_cookies,
    )
    try:
        client.cookies.update(jar)
        response = await client.get(Endpoint.INIT, headers=Headers.GEMINI.value)
        check_response(response, init=True)
        payload = _extract_payload(response)
        if not payload or not payload[0]:
            raise AuthError("Google did not return an authenticated session.")
        return InitSession(*payload, client=client)
    except BaseException:
        client.cookies.clear()
        await client.close()
        raise
