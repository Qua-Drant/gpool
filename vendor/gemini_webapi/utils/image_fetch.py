# Added 2026-12-13 by Qua-Drant for gpool (new file in a work derived from HanaokaYuzu/Gemini-API by UZQueen,
# GNU AGPL-3.0). AGPL-3.0 §5(a) summary: isolated in-memory download of one generated image over a pinned
# three-hop chain (lh[3-6].googleusercontent.com/gg-dl -> work.fife.usercontent.google.com/rd-gg-dl ->
# lh[3-6].googleusercontent.com/rd-gg-dl) using short-lived cookieless AsyncSession objects, a positive
# host-only cookie allowlist for the single relay hop, per-hop URL validation, bounded streaming, magic-byte
# checks, and credential-free error mapping that never reuses the restricted SessionTransport endpoints.
# Modified 2026-12-14: image_dimensions stops at the JPEG end-of-image marker and rejects sides above 65535.
"""Bounded, isolated download of a Gemini generated image (never written to disk)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from http.cookiejar import Cookie
import ipaddress
import re
import socket
import time
from typing import Any
from urllib.parse import SplitResult, urljoin, urlsplit

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession, Cookies

from ..constants import COOKIE_1PSID, COOKIE_1PSIDTS
from ..exceptions import APIError, AuthError, ServerVerificationRequired, TemporarilyBlockedError
from .local_transport import _HTML_START, _VERIFICATION
from .logger import logger

FIFE_HOST = "work.fife.usercontent.google.com"
_LH_HOST_RE = re.compile(r"^lh[3-6]\.googleusercontent\.com$", re.ASCII)
_HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$", re.ASCII)
HOP0_PATH_PREFIX = "/gg-dl/"
RELAY_PATH_PREFIX = "/rd-gg-dl/"
MAX_HOPS = 2
HOP_TIMEOUT_S = 20.0
CHAIN_TIMEOUT_S = 30.0
MAX_IMAGE_BYTES = 16 * 1024 * 1024
MIN_IMAGE_BYTES = 32
CHALLENGE_PEEK_BYTES = 4096
MAX_URL_LEN = 8192
SIZE_SUFFIXES: tuple[str, ...] = ("", "=s512", "=s2048", "=s0")
DEFAULT_SIZE_SUFFIX = "=s2048"
# Positive allowlist: only these cookies, and only their non-empty values, ever reach the relay hop.
RELAY_COOKIE_ALLOWLIST: tuple[str, ...] = (COOKIE_1PSID, COOKIE_1PSIDTS)
IMAGE_ACCEPT = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
RELAY_REFERER = "https://gemini.google.com/"
ALLOWED_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_HOP_REDIRECTS = frozenset({302, 303})
_CHALLENGE_HOSTS = frozenset({"accounts.google.com", "consent.google.com"})
_CHALLENGE_PATH_RE = re.compile(r"/sorry/|/signin|/challenge|/ServiceLogin|/AccountChooser", re.I)
_BAD_URL_CHARS_RE = re.compile(r"[\x00-\x20\x7f\\]")
_ENCODED_TRAVERSAL_RE = re.compile(r"%(?:2e|2f|5c|00)", re.I)
_PROXY_CURL_OPTS = {CurlOpt.NOPROXY: b"127.0.0.1,localhost"}


class ImageFetchError(APIError):
    """Ordinary generated-image download failure; never a session or credential fault."""


class ImageFetchRateLimited(TemporarilyBlockedError):
    """The image host rate-limited the download (HTTP 429)."""


class ImageFetchCookieRewrite(ImageFetchError):
    """The relay hop tried to set an authentication cookie; the download was aborted."""


@dataclass(frozen=True, slots=True)
class FetchedImage:
    """Validated image bytes held in memory only."""

    data: bytes
    mime_type: str
    width: int
    height: int
    hops: int
    cookie_names: tuple[str, ...]

    def __repr__(self) -> str:
        return (
            f"FetchedImage(mime_type={self.mime_type!r}, size={len(self.data)}, "
            f"width={self.width}, height={self.height}, hops={self.hops})"
        )


@dataclass(frozen=True, slots=True)
class ImageGenerationResult:
    """One generated image plus the reply text that accompanied it."""

    image: FetchedImage
    text: str

    def __repr__(self) -> str:
        return f"ImageGenerationResult(image={self.image!r}, text_len={len(self.text)})"


@dataclass(frozen=True, slots=True)
class _HopSpec:
    host_re: re.Pattern[str] | None
    host: str
    path_prefix: str
    send_cookies: bool


_HOPS: tuple[_HopSpec, ...] = (
    _HopSpec(_LH_HOST_RE, "", HOP0_PATH_PREFIX, False),
    _HopSpec(None, FIFE_HOST, RELAY_PATH_PREFIX, True),
    _HopSpec(_LH_HOST_RE, "", RELAY_PATH_PREFIX, False),
)


def _fail(message: str, status_code: int | None = None) -> ImageFetchError:
    return ImageFetchError(message, status_code=status_code)


def validate_image_url(url: Any) -> SplitResult:
    """Reject anything but a plain absolute https URL on a DNS host name with the default port."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LEN:
        raise _fail("The generated image link is invalid.")
    if not url.isascii() or _BAD_URL_CHARS_RE.search(url):
        raise _fail("The generated image link is invalid.")
    if url.startswith("//") or "@" in url:
        raise _fail("The generated image link is invalid.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise _fail("The generated image link is invalid.") from None
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        raise _fail("The generated image link is invalid.")
    if port not in (None, 443) or parts.fragment or "#" in url:
        raise _fail("The generated image link is invalid.")
    netloc = parts.netloc
    if ":" in netloc and not netloc.endswith(":443"):
        raise _fail("The generated image link is invalid.")
    host = parts.hostname or ""
    if not host or "[" in netloc or host.endswith(".") or ".." in host or not _HOSTNAME_RE.fullmatch(host):
        raise _fail("The generated image link is invalid.")
    if host.startswith("xn--") or ".xn--" in host:
        raise _fail("The generated image link is invalid.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise _fail("The generated image link is invalid.")
    if host.replace(".", "").isdigit():
        raise _fail("The generated image link is invalid.")
    path = parts.path
    if not path.startswith("/") or path.startswith("//") or _ENCODED_TRAVERSAL_RE.search(path):
        raise _fail("The generated image link is invalid.")
    if any(seg in (".", "..") for seg in path.split("/")):
        raise _fail("The generated image link is invalid.")
    return parts


def apply_size_suffix(url: str, size_suffix: str) -> str:
    """Append a fixed size suffix to a bare generated-image link."""
    if size_suffix not in SIZE_SUFFIXES:
        raise ValueError("Unsupported image size suffix.")
    if not isinstance(url, str) or "?" in url or "#" in url or "=s" in url:
        raise _fail("The generated image link is invalid.")
    return url + size_suffix


def _matches_hop(parts: SplitResult, spec: _HopSpec) -> bool:
    host = parts.hostname or ""
    host_ok = bool(spec.host_re.fullmatch(host)) if spec.host_re is not None else host == spec.host
    return host_ok and parts.path.startswith(spec.path_prefix) and len(parts.path) > len(spec.path_prefix)


def _is_challenge_location(location: str, base: str) -> bool:
    try:
        target = urlsplit(urljoin(base, location))
    except ValueError:
        return False
    host = (target.hostname or "").lower().rstrip(".")
    return host in _CHALLENGE_HOSTS or bool(_CHALLENGE_PATH_RE.search(target.path or ""))


def resolve_location(location: Any, current: SplitResult) -> SplitResult:
    """Resolve and re-validate a Location header (absolute https, or a single-slash relative path)."""
    if not isinstance(location, str) or not location:
        raise _fail("The image host returned an invalid redirect.")
    if location.startswith("/"):
        if location.startswith("//"):
            raise _fail("The image host returned an invalid redirect.")
        if _BAD_URL_CHARS_RE.search(location) or not location.isascii() or "@" in location:
            raise _fail("The image host returned an invalid redirect.")
        raw_path = location.split("?", 1)[0].split("#", 1)[0]
        if _ENCODED_TRAVERSAL_RE.search(raw_path) or any(seg in (".", "..") for seg in raw_path.split("/")):
            raise _fail("The image host returned an invalid redirect.")
        joined = urljoin(f"https://{current.netloc}/", location)
        return validate_image_url(joined)
    return validate_image_url(location)


def _source_cookie_values(source: Any) -> list[tuple[str, str]]:
    """Read only allowlisted, non-empty, unexpired .google.com cookies (read-only, newest jar state)."""
    jar = getattr(source, "jar", source)
    picked: dict[str, str] = {}
    for cookie in list(jar or ()):
        name = getattr(cookie, "name", None)
        if name not in RELAY_COOKIE_ALLOWLIST:
            continue
        value = getattr(cookie, "value", None)
        if not isinstance(value, str) or not value:
            continue
        expired = getattr(cookie, "is_expired", None)
        if callable(expired) and expired():
            continue
        domain = str(getattr(cookie, "domain", "") or "").lower()
        if domain.lstrip(".") != "google.com":
            continue
        if name not in picked or domain.startswith("."):
            picked[name] = value
    return [(name, picked[name]) for name in RELAY_COOKIE_ALLOWLIST if name in picked]


def build_relay_cookie_jar(source: Any) -> tuple[Cookies, tuple[str, ...]]:
    """Build a one-shot jar holding the allowlisted cookies as true host-only, secure cookies."""
    jar = Cookies()
    names: list[str] = []
    for name, value in _source_cookie_values(source):
        jar.jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=FIFE_HOST,
                domain_specified=False,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
                rfc2109=False,
            )
        )
        names.append(name)
    return jar, tuple(names)


def _addr_is_public(raw: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    )


async def resolve_public_address(host: str) -> str:
    """Direct mode only: resolve the host and refuse private, loopback, link-local or reserved answers."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise _fail("The image host could not be resolved.") from None
    addrs = [info[4][0] for info in infos if info and len(info) > 4 and info[4]]
    if not addrs or not all(_addr_is_public(a) for a in addrs):
        raise _fail("The image host resolved to a disallowed address.")
    return addrs[0]


def _content_length(headers: Any) -> int | None:
    raw = headers.get("content-length")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text.isdigit() or len(text) > 12:
        raise _fail("The image host returned an invalid length.")
    value = int(text)
    if value > MAX_IMAGE_BYTES:
        raise _fail("The generated image exceeds the size limit.")
    return value


def _set_cookie_names(headers: Any) -> tuple[str, ...]:
    getter = getattr(headers, "get_list", None)
    values = getter("set-cookie") if callable(getter) else [headers.get("set-cookie")]
    names: list[str] = []
    for item in values or ():
        if not item:
            continue
        names.append(str(item).split("=", 1)[0].strip())
    return tuple(names)


def _main_type(headers: Any) -> str:
    return str(headers.get("content-type") or "").split(";", 1)[0].strip().lower()


MAX_IMAGE_SIDE = 65535


def image_dimensions(data: bytes, mime_type: str) -> tuple[int, int] | None:
    """Read width and height from PNG IHDR, JPEG SOFn, or WebP VP8/VP8L/VP8X headers; None above 65535 a side."""
    dims = _raw_image_dimensions(data, mime_type)
    if dims is None or dims[0] > MAX_IMAGE_SIDE or dims[1] > MAX_IMAGE_SIDE:
        return None
    return dims


def _raw_image_dimensions(data: bytes, mime_type: str) -> tuple[int, int] | None:
    try:
        if mime_type == "image/png":
            if len(data) >= 24 and data[12:16] == b"IHDR":
                return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
            return None
        if mime_type == "image/webp":
            chunk = data[12:16]
            if chunk == b"VP8 " and len(data) >= 30:
                return (
                    int.from_bytes(data[26:28], "little") & 0x3FFF,
                    int.from_bytes(data[28:30], "little") & 0x3FFF,
                )
            if chunk == b"VP8L" and len(data) >= 25:
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if chunk == b"VP8X" and len(data) >= 30:
                return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
            return None
        if mime_type == "image/jpeg":
            i, n = 2, len(data)
            while i + 4 <= n:
                if data[i] != 0xFF:
                    return None
                marker = data[i + 1]
                if marker == 0xFF:
                    i += 1
                    continue
                if marker == 0xD9:
                    return None
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg_len = int.from_bytes(data[i + 2 : i + 4], "big")
                if seg_len < 2:
                    return None
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if i + 9 > n:
                        return None
                    height = int.from_bytes(data[i + 5 : i + 7], "big")
                    width = int.from_bytes(data[i + 7 : i + 9], "big")
                    return width, height
                i += 2 + seg_len
            return None
    except (IndexError, ValueError):
        return None
    return None


def magic_matches(data: bytes, mime_type: str) -> bool:
    if mime_type == "image/png":
        return len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n"
    if mime_type == "image/jpeg":
        return len(data) >= 3 and data[:3] == b"\xff\xd8\xff"
    if mime_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


async def _peek(response: Any, limit: int) -> bytes:
    buf = bytearray()
    async for chunk in response.aiter_content():
        if not chunk:
            continue
        buf.extend(chunk[: limit - len(buf)])
        if len(buf) >= limit:
            break
    return bytes(buf)


async def _raise_for_body(response: Any, status: int) -> None:
    """Classify a non-image body: verification challenge or an ordinary failure."""
    main_type = _main_type(response.headers)
    if main_type.startswith("image/") and main_type in ALLOWED_IMAGE_TYPES:
        return
    peek = await _peek(response, CHALLENGE_PEEK_BYTES)
    text = peek.decode("utf-8", errors="replace")
    if _VERIFICATION.search(text):
        raise ServerVerificationRequired("Google requires verification or denied access.")
    if status == 200 and _HTML_START.match(text):
        raise _fail("The image host returned a web page instead of an image.", status)


async def _read_image(response: Any) -> tuple[bytes, str]:
    main_type = _main_type(response.headers)
    if main_type not in ALLOWED_IMAGE_TYPES:
        await _raise_for_body(response, 200)
        raise _fail("The image host returned an unsupported content type.", 200)
    _content_length(response.headers)
    buf = bytearray()
    async for chunk in response.aiter_content():
        if not chunk:
            continue
        if len(buf) + len(chunk) > MAX_IMAGE_BYTES:
            raise _fail("The generated image exceeds the size limit.")
        buf.extend(chunk)
    data = bytes(buf)
    if len(data) < MIN_IMAGE_BYTES or not magic_matches(data, main_type):
        raise _fail("The generated image bytes do not match the declared type.", 200)
    return data, main_type


def _proxy_settings(transport: Any) -> tuple[str | None, int | None]:
    fixture_port = getattr(transport, "fixture_port", None)
    if fixture_port is not None and (type(fixture_port) is not int or not 1024 <= fixture_port <= 65535):
        raise _fail("The image download transport is invalid.")
    proxy = None if fixture_port is not None else getattr(transport, "local_proxy", None)
    if proxy is not None and not isinstance(proxy, str):
        raise _fail("The image download transport is invalid.")
    return proxy, fixture_port


def _new_hop_session(*, proxy: str | None, fixture_port: int | None, curl_opts: dict) -> AsyncSession:
    return AsyncSession(
        impersonate="chrome" if fixture_port is None else None,
        proxy=proxy,
        verify=True,
        trust_env=False,
        allow_redirects=False,
        max_redirects=0,
        retry=0,
        discard_cookies=True,
        curl_options=curl_opts,
    )


def _jar_is_empty(session: AsyncSession) -> bool:
    return len(list(session.cookies.jar)) == 0


async def _send_hop(
    *,
    hop: int,
    parts: SplitResult,
    source_cookies: Any,
    proxy: str | None,
    fixture_port: int | None,
    cookie_budget: list[int],
) -> tuple[int, str | None, FetchedImage | None, tuple[str, ...]]:
    """Run one hop; return (status, next location, final image or None, cookie names actually sent)."""
    spec = _HOPS[hop]
    host = parts.hostname or ""
    headers: dict[str, str] = {"Accept": IMAGE_ACCEPT}
    jar: Cookies | None = None
    sent_names: tuple[str, ...] = ()
    if spec.send_cookies:
        if cookie_budget[0] <= 0:
            raise _fail("The image download chain was rejected.")
        cookie_budget[0] -= 1
        jar, sent_names = build_relay_cookie_jar(source_cookies)
        headers["Referer"] = RELAY_REFERER

    if fixture_port is not None:
        target = f"http://127.0.0.1:{fixture_port}{parts.path}" + (f"?{parts.query}" if parts.query else "")
        if jar is not None and sent_names:
            pairs = [(c.name, c.value) for c in jar.jar if c.domain == FIFE_HOST and not c.domain_specified]
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in pairs)
        jar = None
        curl_opts: dict = {CurlOpt.PROXY: b"", CurlOpt.NOPROXY: b"*"}
    elif proxy is None:
        address = await resolve_public_address(host)
        pinned = f"[{address}]" if ":" in address else address
        curl_opts = {CurlOpt.PROXY: b"", CurlOpt.NOPROXY: b"*", CurlOpt.RESOLVE: [f"{host}:443:{pinned}"]}
        target = parts.geturl()
    else:
        curl_opts = dict(_PROXY_CURL_OPTS)
        target = parts.geturl()

    session = _new_hop_session(proxy=proxy, fixture_port=fixture_port, curl_opts=curl_opts)
    response = None
    try:
        if not _jar_is_empty(session):
            raise _fail("The image download session was not isolated.")
        response = await session.request(
            "GET",
            target,
            headers=headers,
            cookies=jar if (jar is not None and sent_names) else None,
            stream=True,
            allow_redirects=False,
            max_redirects=0,
            discard_cookies=True,
            timeout=HOP_TIMEOUT_S,
        )
        if not _jar_is_empty(session):
            raise _fail("The image download session was not isolated.")
        status = int(response.status_code)
        set_cookie_names = _set_cookie_names(response.headers)
        logger.debug(
            f"Image fetch hop={hop} status={status} sent_cookies={list(sent_names)} "
            f"set_cookie_names={list(set_cookie_names)}"
        )
        if any(name in RELAY_COOKIE_ALLOWLIST for name in set_cookie_names):
            logger.warning(f"Image fetch hop={hop} tried to set cookies: {list(set_cookie_names)}")
            raise ImageFetchCookieRewrite("The image host tried to replace an authentication cookie.", status_code=status)

        if status in _REDIRECT_STATUSES:
            location = response.headers.get("location")
            if isinstance(location, str) and _is_challenge_location(location, f"https://{parts.netloc}/"):
                raise ServerVerificationRequired("Google requires verification or denied access.")
            if hop >= MAX_HOPS or status not in _HOP_REDIRECTS:
                raise _fail("The image host returned an unexpected redirect.", status)
            return status, location if isinstance(location, str) else None, None, sent_names
        if status == 401:
            raise AuthError("The Google session has expired.")
        if status == 429:
            raise ImageFetchRateLimited("The image host rate-limited the download.")
        if status != 200:
            await _raise_for_body(response, status)
            raise _fail("The image host returned an unexpected HTTP status.", status)
        if hop == 1:
            await _raise_for_body(response, status)
            raise _fail("The image download chain was rejected.", status)
        data, mime_type = await _read_image(response)
        dims = image_dimensions(data, mime_type)
        if dims is None or dims[0] <= 0 or dims[1] <= 0:
            raise _fail("The generated image header is malformed.", 200)
        image = FetchedImage(
            data=data, mime_type=mime_type, width=dims[0], height=dims[1], hops=hop, cookie_names=()
        )
        return status, None, image, sent_names
    finally:
        try:
            if response is not None:
                await response.aclose()
        except Exception:
            pass
        try:
            session.cookies.clear()
        finally:
            await session.close()


async def _fetch_chain(url: str, *, transport: Any, source_cookies: Any, size_suffix: str) -> FetchedImage:
    proxy, fixture_port = _proxy_settings(transport)
    if not _matches_hop(validate_image_url(url), _HOPS[0]):
        raise _fail("The generated image link is not on an allowed host.")
    parts = validate_image_url(apply_size_suffix(url, size_suffix))
    cookie_budget = [1]
    sent_total: tuple[str, ...] = ()
    deadline = time.monotonic() + CHAIN_TIMEOUT_S
    for hop in range(MAX_HOPS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _fail("The image download timed out.", 504)
        status, location, image, sent = await asyncio.wait_for(
            _send_hop(
                hop=hop,
                parts=parts,
                source_cookies=source_cookies,
                proxy=proxy,
                fixture_port=fixture_port,
                cookie_budget=cookie_budget,
            ),
            timeout=min(HOP_TIMEOUT_S, remaining),
        )
        sent_total = sent_total + sent
        if image is not None:
            return FetchedImage(
                data=image.data,
                mime_type=image.mime_type,
                width=image.width,
                height=image.height,
                hops=hop,
                cookie_names=sent_total,
            )
        next_parts = resolve_location(location, parts)
        if hop + 1 > MAX_HOPS or not _matches_hop(next_parts, _HOPS[hop + 1]):
            raise _fail("The image host redirected outside the allowed chain.", status)
        parts = next_parts
    raise _fail("The image download chain was rejected.")


async def fetch_generated_image(
    url: str,
    *,
    transport: Any,
    source_cookies: Any = None,
    size_suffix: str = DEFAULT_SIZE_SUFFIX,
) -> FetchedImage:
    """Download one generated image into memory over the pinned chain; errors carry no URL or credential."""
    if size_suffix not in SIZE_SUFFIXES:
        raise ValueError("Unsupported image size suffix.")
    cookies = source_cookies if source_cookies is not None else getattr(transport, "cookies", None)
    try:
        async with asyncio.timeout(CHAIN_TIMEOUT_S):
            return await _fetch_chain(url, transport=transport, source_cookies=cookies, size_suffix=size_suffix)
    except asyncio.CancelledError:
        raise
    except ImageFetchCookieRewrite as exc:
        raise ImageFetchCookieRewrite(str(exc), status_code=exc.status_code) from None
    except ImageFetchError as exc:
        raise ImageFetchError(str(exc), status_code=exc.status_code) from None
    except ImageFetchRateLimited:
        raise ImageFetchRateLimited("The image host rate-limited the download.") from None
    except ServerVerificationRequired:
        raise ServerVerificationRequired("Google requires verification or denied access.") from None
    except AuthError:
        raise AuthError("The Google session has expired.") from None
    except TimeoutError:
        raise ImageFetchError("The image download timed out.", status_code=504) from None
    except Exception:
        raise ImageFetchError("The image download failed.") from None
