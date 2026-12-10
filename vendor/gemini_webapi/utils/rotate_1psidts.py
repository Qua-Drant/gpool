# Modified 2026-12-09 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Disabled all on-disk cookie cache read/write/migration helpers and
# restricted cookie rotation to in-memory SessionTransport instances.
"""Rotate the existing cookie jar in memory and deny all disk-cache APIs."""

from curl_cffi.requests import Cookies

from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS, Endpoint, Headers
from gemini_webapi.exceptions import AuthError, MissingSessionError

from .local_transport import SessionTransport, check_response


def extract_cookie_value(cookies: Cookies, name: str) -> str | None:
    return next((cookie.value for cookie in cookies.jar
                 if cookie.name == name and not cookie.is_expired()), None)


def _deny_cache(*args, **kwargs):
    raise PermissionError("Reading, writing, deleting, or migrating cookie caches is disabled.")


get_cookie_cache_dir = _deny_cache
get_cookies_cache_path = _deny_cache
migrate_legacy_cache = _deny_cache
clear_cookies_cache = _deny_cache
save_cookies = _deny_cache


async def rotate_1psidts(
    client: SessionTransport, base_psid: str | None = None, verbose: bool = False
) -> str:
    if not isinstance(client, SessionTransport):
        raise PermissionError("Cookie rotation requires the restricted session transport.")
    if not all(extract_cookie_value(client.cookies, name) for name in (COOKIE_1PSID, COOKIE_1PSIDTS)):
        raise MissingSessionError("Both Google session cookies are required.")
    response = await client.post(
        Endpoint.ROTATE_COOKIES,
        headers=Headers.ROTATE_COOKIES.value,
        data='[000,"-0000000000000000000"]',
    )
    check_response(response)
    updated = extract_cookie_value(response.cookies, COOKIE_1PSIDTS)
    current = extract_cookie_value(client.cookies, COOKIE_1PSIDTS)
    if not updated or updated != current:
        raise AuthError("Google did not return a valid cookie rotation.")
    return current
