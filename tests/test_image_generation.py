"""Offline tests for /v1/images/generations and the isolated generated-image fetch chain.

Fixture shapes follow the recorded live chain (all hops HTTP 200/302, JPEG at 2048x2048 for =s2048 and =s0,
only __Secure-1PSID present on the probed account, about 1.5 s settle after an upload):
  Hop 0 https://lh3.googleusercontent.com/gg-dl/...      (no cookie)  -> 302
  Hop 1 https://work.fife.usercontent.google.com/rd-gg-dl/... (allowlisted cookies, host-only) -> 302
  Hop 2 https://lh3.googleusercontent.com/rd-gg-dl/...   (no cookie)  -> 200 image/jpeg
Variants without a recorded source (relative Location, 303, PNG/WebP finals, HTML challenge bodies, text/plain
bodies, chunked bodies without Content-Length) are all exercised. Every request goes to a loopback fixture.
"""

from __future__ import annotations

import ast
import asyncio
import base64
from http.cookiejar import Cookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import struct
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from curl_cffi.requests import Cookies
from curl_cffi.requests.cookies import CurlMorsel
import httpx
import pytest

from app import image_generation, openai_api
from app.gemini_service import GeminiService, SessionState
from app.main import create_app
from app.pool import AccountPool
from gemini_webapi.constants import COOKIE_1PSID as PSID, COOKIE_1PSIDTS as PSIDTS, GRPC, Endpoint
from gemini_webapi.exceptions import (
    APIError,
    ImageGenerationError,
    AuthError,
    ServerVerificationRequired,
    TemporarilyBlockedError,
    UsageLimitExceededError,
)
from gemini_webapi.types.image import GeneratedImage, Image, WebImage
from gemini_webapi.utils import image_fetch
from gemini_webapi.utils.image_fetch import (
    FIFE_HOST,
    FetchedImage,
    ImageFetchCookieRewrite,
    ImageFetchError,
    ImageFetchRateLimited,
    ImageGenerationResult,
    apply_size_suffix,
    build_relay_cookie_jar,
    fetch_generated_image,
    image_dimensions,
    resolve_location,
    validate_image_url,
)
from gemini_webapi.utils.local_transport import _ALLOWED

REPO_ROOT = Path(__file__).resolve().parent.parent
TOKEN = "f" * 64


def _jpeg(width: int = 2048, height: int = 2048, pad: int = 64) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof + b"\x00" * pad + b"\xff\xd9"


def _png(width: int = 512, height: int = 512) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00" * 40


def _webp(width: int = 300, height: int = 200) -> bytes:
    body = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little")
    body += (height - 1).to_bytes(3, "little")
    data = b"WEBP" + body + b"\x00" * 32
    return b"RIFF" + struct.pack("<I", len(data)) + data


JPEG_2048 = _jpeg()
PNG_REF = _png(256, 256)


# --------------------------------------------------------------------------------------------------
# Loopback fixture: Gemini control endpoints + image chain on one port
# --------------------------------------------------------------------------------------------------


class _Upstream:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.events: list[tuple] = []
        self.gets: list[dict] = []
        self.routes: dict[str, dict] = {}
        self.generate_requests: list[dict] = []
        self.delete_cids: list[str] = []
        self.uploads: list[dict] = []
        self.counter = 0
        self.reply_text = (
            "Here is your image.\n\nhttp://googleusercontent.com/image_generation_content/0\n\n_1155\n\n"
        )
        self.image_url = "https://lh3.googleusercontent.com/gg-dl/tok0"
        self.include_image = True
        self.include_web_image = False
        self.hold_get: dict[str, float] = {}
        self.get_entered = threading.Event()

    def route(self, path: str, status: int = 200, headers: list | None = None, body: bytes = b"", **kw) -> None:
        self.routes[path] = {"status": status, "headers": list(headers or []), "body": body, **kw}

    def happy_chain(self, token: str = "tok0", final: bytes = JPEG_2048, ctype: str = "image/jpeg") -> None:
        self.route(
            f"/gg-dl/{token}=s2048",
            302,
            [("Location", f"https://{FIFE_HOST}/rd-gg-dl/{token}-fife=s2048")],
        )
        self.route(
            f"/rd-gg-dl/{token}-fife=s2048",
            302,
            [("Location", f"https://lh3.googleusercontent.com/rd-gg-dl/{token}-final=s2048")],
        )
        self.route(
            f"/rd-gg-dl/{token}-final=s2048",
            200,
            [("Content-Type", ctype), ("Content-Length", str(len(final)))],
            final,
        )


def _frame(parts: list) -> str:
    payload = json.dumps(parts)
    return f"{len(payload) + 1}\n{payload}\n"


def _model_row(model_id: str, slug: str, display: str, mode: int) -> list:
    row = [None] * 18
    row[0] = model_id
    row[1] = slug
    row[2] = ""
    row[9] = mode
    row[10] = slug
    row[11] = display
    row[12] = f"{display} fixture"
    row[13] = 2
    row[14] = [[None, None, None, [None, None, None, None, None, None, None, None, None, mode]]]
    return row


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # pragma: no cover
        return

    def _send(self, status: int, body: bytes, headers: list | None = None, ctype: str | None = None) -> None:
        try:
            self.send_response(status)
            if ctype:
                self.send_header("Content-Type", ctype)
            for k, v in headers or []:
                self.send_header(k, v)
            if not any(k.lower() == "content-length" for k, _ in headers or []):
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if body:
                self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        up: _Upstream = self.server.upstream
        parsed = urlsplit(self.path)
        if parsed.path == "/app":
            body = (
                '<html><script>window.WIZ_global_data={"SNlM0e":"fixture_token",'
                '"cfb2h":"fixture_bl","FdrFJe":"fixture_sid"};</script></html>'
            ).encode()
            self._send(200, body, ctype="text/html; charset=utf-8")
            return
        record = {
            "path": parsed.path,
            "cookie": self.headers.get("Cookie"),
            "cookies_all": self.headers.get_all("Cookie") or [],
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "t": time.monotonic(),
        }
        with up.lock:
            up.gets.append(record)
            up.events.append(("get", parsed.path))
        up.get_entered.set()
        hold = up.hold_get.get(parsed.path, 0.0)
        if hold:
            time.sleep(hold)
        spec = up.routes.get(parsed.path)
        if spec is None:
            self._send(404, b"missing", ctype="text/plain")
            return
        trickle = spec.get("trickle")
        if trickle:
            try:
                self.send_response(spec["status"])
                for k, v in spec["headers"]:
                    self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(spec["body"][:16])
                self.wfile.flush()
                for _ in range(int(trickle * 10)):
                    time.sleep(0.1)
                    self.wfile.write(b"\x00")
                    self.wfile.flush()
            except OSError:
                pass
            return
        chunked = spec.get("chunked_total")
        if chunked:
            try:
                self.send_response(spec["status"])
                for k, v in spec["headers"]:
                    self.send_header(k, v)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                first = spec["body"]
                sent = 0
                block = first + b"\x00" * (65536 - len(first))
                while sent < chunked:
                    piece = block if sent == 0 else b"\x00" * 65536
                    self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                    sent += len(piece)
                self.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass
            return
        self._send(spec["status"], spec["body"], spec["headers"])

    def do_POST(self):
        up: _Upstream = self.server.upstream
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b""
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        if parsed.path == "/upload":
            with up.lock:
                up.counter += 1
                up.uploads.append({"cookie": self.headers.get("Cookie"), "t": time.monotonic()})
                up.events.append(("upload",))
                handle = f"/contrib_service/fixture/handle_{up.counter}"
            self._send(200, handle.encode(), ctype="text/plain")
            return
        if parsed.path == "/_/BardChatUi/data/batchexecute":
            rpcids = (query.get("rpcids") or [""])[0]
            form = parse_qs(raw.decode())
            freq = (form.get("f.req") or [""])[0]
            rpcs = json.loads(freq)[0] if freq else []
            if rpcids == GRPC.GET_USER_STATUS:
                part = [None] * 18
                part[14] = 1000
                part[15] = [
                    _model_row("m_hydrogen", "hydrogen", "Gemini 4 Hydrogen", 1),
                    _model_row("m_neon", "neon", "Gemini 4 Neon", 3),
                ]
                part[16] = [8]
                part[17] = []
                env = [["wrb.fr", GRPC.GET_USER_STATUS, json.dumps(part)]]
                self._send(200, (")]}'\n\n" + json.dumps(env)).encode(), ctype="application/json")
                return
            if GRPC.DELETE_CONVERSATION in rpcids.split(","):
                cids = [str(json.loads(r[1])[0]) for r in rpcs if r and r[0] == GRPC.DELETE_CONVERSATION]
                with up.lock:
                    up.delete_cids.extend(cids)
                    for cid in cids:
                        up.events.append(("delete", cid))
                env = [["wrb.fr", GRPC.DELETE_CONVERSATION, "null"]]
                self._send(200, (")]}'\n\n" + json.dumps(env)).encode(), ctype="application/json")
                return
            self._send(200, b")]}'\n\n[]", ctype="application/json")
            return
        if parsed.path != urlsplit(Endpoint.GENERATE).path:
            self._send(404, b"")
            return
        form = parse_qs(raw.decode())
        inner = json.loads(json.loads(form["f.req"][0])[1])
        with up.lock:
            up.counter += 1
            cid = f"c_img_{up.counter}"
            up.generate_requests.append({"inner": inner, "t": time.monotonic(), "cid": cid})
            up.events.append(("generate", cid))
        candidate = [None] * 13
        candidate[0] = "rc_" + cid
        candidate[1] = [up.reply_text]
        candidate[8] = [2]
        rich: list = [None] * 8
        if up.include_image:
            rich[7] = [[[[None, None, None, [None, None, "watermarked_img_1.jpg", up.image_url]], ["img_0"]]]]
        if up.include_web_image:
            rich[1] = [[["https://example.org/web.jpg"]]]
        candidate[12] = rich
        inner_out = [None, [cid, "r_" + cid], None, None, [candidate]]
        body = ")]}'\n\n" + _frame([["wrb.fr", None, json.dumps(inner_out)]])
        ctx = [None] * 26
        ctx[25] = "ctx"
        body += _frame([["wrb.fr", None, json.dumps(ctx)]])
        self._send(200, body.encode(), ctype="application/json; charset=utf-8")


@pytest.fixture()
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.upstream = _Upstream()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _source_cookies(psidts: str = "") -> Cookies:
    jar = Cookies()
    jar.set("__Secure-1PSID", "psid-value", domain=".google.com", secure=True)
    jar.set("__Secure-1PSIDTS", psidts, domain=".google.com", secure=True)
    jar.set("SAPISID", "sapisid-value", domain=".google.com", secure=True)
    jar.set("__Secure-1PSIDCC", "cc-value", domain=".google.com", secure=True)
    jar.set("OSID", "osid-value", domain="gemini.google.com", secure=True)
    jar.jar.set_cookie(Cookie(0, "__Host-GAPS", "host-value", None, False, "gemini.google.com", False, False,
                              "/", True, True, None, True, None, None, {}))
    return jar


def _transport(port: int | None, cookies: Cookies | None = None):
    return SimpleNamespace(fixture_port=port, local_proxy=None, cookies=cookies or _source_cookies())


async def _fetch(server, url: str = "https://lh3.googleusercontent.com/gg-dl/tok0", **kw) -> FetchedImage:
    cookies = kw.pop("cookies", None) or _source_cookies()
    return await fetch_generated_image(
        url, transport=_transport(server.server_address[1], cookies), source_cookies=cookies, **kw
    )


# --------------------------------------------------------------------------------------------------
# 1. Host-only cookie jar, allowlist, URL/Location validation, size suffix, dimensions, DNS guard
# --------------------------------------------------------------------------------------------------


def test_relay_jar_is_true_host_only_and_allowlisted():
    jar, names = build_relay_cookie_jar(_source_cookies(psidts="ts-value"))
    assert names == ("__Secure-1PSID", "__Secure-1PSIDTS")
    lines = [CurlMorsel.from_cookiejar_cookie(c).to_curl_format() for c in jar.jar]
    assert len(lines) == 2
    for line in lines:
        assert line.startswith("work.fife.usercontent.google.com\tFALSE\t/\tTRUE\t")
    joined = "\n".join(lines)
    for banned in ("SAPISID", "1PSIDCC", "OSID", "__Host-"):
        assert banned not in joined
    assert not any(line.startswith(".") for line in lines)

    # Empty __Secure-1PSIDTS is omitted (recorded minimal set: __Secure-1PSID alone).
    jar2, names2 = build_relay_cookie_jar(_source_cookies(psidts=""))
    assert names2 == ("__Secure-1PSID",)
    assert [c.name for c in jar2.jar] == ["__Secure-1PSID"]

    # Cookies scoped to another host never qualify, even with an allowlisted name.
    other = Cookies()
    other.set("__Secure-1PSID", "x", domain="gemini.google.com", secure=True)
    assert build_relay_cookie_jar(other)[1] == ()


def test_library_set_domain_is_not_host_only_regression_note():
    # The library helper marks a domain cookie as include-subdomains; the fetcher must not rely on it.
    jar = Cookies()
    jar.set("__Secure-1PSID", "v", domain=FIFE_HOST, secure=True)
    line = CurlMorsel.from_cookiejar_cookie(next(iter(jar.jar))).to_curl_format()
    assert "\tTRUE\t/\tTRUE\t" in line


@pytest.mark.parametrize(
    "url",
    [
        "http://lh3.googleusercontent.com/gg-dl/x",
        "ftp://lh3.googleusercontent.com/gg-dl/x",
        "//lh3.googleusercontent.com/gg-dl/x",
        "https://user@lh3.googleusercontent.com/gg-dl/x",
        "https://user:pw@lh3.googleusercontent.com/gg-dl/x",
        "https://lh3.googleusercontent.com@evil.example/gg-dl/x",
        "https://lh3.googleusercontent.com:8443/gg-dl/x",
        "https://lh3.googleusercontent.com:/gg-dl/x",
        "https://lh3.googleusercontent.com./gg-dl/x",
        "https://127.0.0.1/gg-dl/x",
        "https://[::1]/gg-dl/x",
        "https://2130706433/gg-dl/x",
        "https://lh3.googleusercontent.com\\@evil/gg-dl/x",
        "https://lh3.googleusercontent.com/gg-dl/x\r\nX: y",
        "https://lh3.googleusercontent.com/gg-dl/x y",
        "https://lh3.googleusercontent.com/gg-dl/\x00x",
        "https://lh3.googleusercontent.com/gg-dl/../x",
        "https://lh3.googleusercontent.com/gg-dl/%2e%2e/x",
        "https://lh3.googleusercontent.com/gg-dl/x#frag",
        "https://lh3.googleusercontent.cöm/gg-dl/x",
        "https://xn--lh3-xyz.googleusercontent.com/gg-dl/x",
        "https:///gg-dl/x",
        "",
        None,
    ],
)
def test_url_validation_rejects_variants(url):
    with pytest.raises(ImageFetchError) as info:
        validate_image_url(url)
    assert "googleusercontent" not in str(info.value) and "evil" not in str(info.value)


def test_url_validation_accepts_plain_https_and_resolves_locations():
    parts = validate_image_url("https://lh3.googleusercontent.com:443/gg-dl/abc=s2048")
    assert parts.hostname == "lh3.googleusercontent.com"
    nxt = resolve_location("/rd-gg-dl/abc", parts)
    assert nxt.hostname == "lh3.googleusercontent.com" and nxt.path == "/rd-gg-dl/abc"
    for bad in ("//evil.example/rd-gg-dl/x", "/rd-gg-dl/../x", "rd-gg-dl/x", "", None, "/a\\b", "/x y"):
        with pytest.raises(ImageFetchError):
            resolve_location(bad, parts)


def test_size_suffix_allowlist():
    base = "https://lh3.googleusercontent.com/gg-dl/abc"
    assert apply_size_suffix(base, "=s2048").endswith("abc=s2048")
    assert apply_size_suffix(base, "") == base
    assert apply_size_suffix(base, "=s0").endswith("=s0")
    assert apply_size_suffix(base, "=s512").endswith("=s512")
    with pytest.raises(ValueError):
        apply_size_suffix(base, "=s4096")
    with pytest.raises(ValueError):
        apply_size_suffix(base, "-rw")
    for bad in (base + "?a=1", base + "#x", base + "=s512"):
        with pytest.raises(ImageFetchError):
            apply_size_suffix(bad, "=s2048")


def test_image_dimensions_and_magic():
    assert image_dimensions(JPEG_2048, "image/jpeg") == (2048, 2048)
    assert image_dimensions(_jpeg(512, 384), "image/jpeg") == (512, 384)
    assert image_dimensions(_png(640, 480), "image/png") == (640, 480)
    assert image_dimensions(_webp(300, 200), "image/webp") == (300, 200)
    assert image_dimensions(b"\xff\xd8\xff\x00", "image/jpeg") is None
    assert image_fetch.magic_matches(JPEG_2048, "image/jpeg")
    assert not image_fetch.magic_matches(JPEG_2048, "image/png")


@pytest.mark.parametrize("addr", ["127.0.0.1", "10.1.2.3", "192.168.1.1", "169.254.1.1", "::1", "fe80::1",
                                  "0.0.0.0", "::ffff:127.0.0.1", "224.0.0.1"])
async def test_direct_mode_dns_guard_blocks_internal_addresses(monkeypatch, addr):
    async def fake_getaddrinfo(self, host, port, **kw):
        return [(2, 1, 6, "", (addr, port))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", fake_getaddrinfo, raising=True)
    with pytest.raises(ImageFetchError):
        await image_fetch.resolve_public_address("lh3.googleusercontent.com")
    # Production transport (no fixture port) never reaches a loopback answer.
    with pytest.raises(ImageFetchError) as info:
        await fetch_generated_image(
            "https://lh3.googleusercontent.com/gg-dl/abc",
            transport=SimpleNamespace(fixture_port=None, local_proxy=None, cookies=_source_cookies()),
        )
    assert "googleusercontent" not in str(info.value)


async def test_direct_mode_dns_guard_accepts_public(monkeypatch):
    async def fake_getaddrinfo(self, host, port, **kw):
        return [(2, 1, 6, "", ("142.250.1.1", port))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", fake_getaddrinfo, raising=True)
    assert await image_fetch.resolve_public_address("lh3.googleusercontent.com") == "142.250.1.1"


def test_image_repr_is_redacted():
    url = "https://lh3.googleusercontent.com/gg-dl/SECRETTOKEN=s2048"
    for cls in (Image, WebImage, GeneratedImage):
        img = cls(url=url, alt="watermarked_img_1.jpg")
        for text in (repr(img), str(img)):
            assert "SECRETTOKEN" not in text and "gg-dl" not in text
            assert "host='lh3.googleusercontent.com'" in text and f"url_len={len(url)}" in text


async def test_image_save_stays_disabled():
    img = GeneratedImage(url="https://lh3.googleusercontent.com/gg-dl/x")
    with pytest.raises(PermissionError):
        await img.save()
    with pytest.raises(PermissionError):
        await img._perform_save(None, Path("."), "x", False)
    with pytest.raises(PermissionError):
        await Image(url="https://lh3.googleusercontent.com/gg-dl/x").save()


# --------------------------------------------------------------------------------------------------
# 2. Fixture chain: success, cookie scope, Set-Cookie, SSRF, redirects, challenges, status mapping, limits
# --------------------------------------------------------------------------------------------------


async def test_chain_success_sends_cookie_once_host_only_and_only_image_headers(upstream):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    cookies = _source_cookies(psidts="")
    before = sorted((c.name, c.domain, c.value) for c in cookies.jar)
    img = await _fetch(upstream, cookies=cookies)
    assert (img.mime_type, img.width, img.height, len(img.data)) == ("image/jpeg", 2048, 2048, len(JPEG_2048))
    assert img.hops == 2 and img.cookie_names == ("__Secure-1PSID",)
    assert [g["path"] for g in up.gets] == [
        "/gg-dl/tok0=s2048",
        "/rd-gg-dl/tok0-fife=s2048",
        "/rd-gg-dl/tok0-final=s2048",
    ]
    assert up.gets[0]["cookie"] is None and up.gets[2]["cookie"] is None
    assert up.gets[1]["cookies_all"] == [f"{PSID}=psid-value"]
    for g in up.gets:
        h = g["headers"]
        assert h.get("accept") == image_fetch.IMAGE_ACCEPT
        assert "x-same-domain" not in h and "origin" not in h and "content-type" not in h
    assert up.gets[1]["headers"].get("referer") == "https://gemini.google.com/"
    assert "referer" not in up.gets[0]["headers"] and "referer" not in up.gets[2]["headers"]
    assert sorted((c.name, c.domain, c.value) for c in cookies.jar) == before
    assert "tok0" not in repr(img) and "psid" not in repr(img)


async def test_chain_sends_both_allowlisted_cookies_when_present(upstream):
    upstream.upstream.happy_chain()
    img = await _fetch(upstream, cookies=_source_cookies(psidts="ts-value"))
    assert img.cookie_names == ("__Secure-1PSID", "__Secure-1PSIDTS")
    assert upstream.upstream.gets[1]["cookies_all"] == [f"{PSID}=psid-value; {PSIDTS}=ts-value"]


@pytest.mark.parametrize("suffix,path", [("", "/gg-dl/tok0"), ("=s512", "/gg-dl/tok0=s512"), ("=s0", "/gg-dl/tok0=s0")])
async def test_chain_size_suffix_reaches_hop0(upstream, suffix, path):
    up: _Upstream = upstream.upstream
    up.route(path, 200, [("Content-Type", "image/jpeg")], _jpeg(512, 512))
    img = await _fetch(upstream, size_suffix=suffix)
    assert img.hops == 0 and img.cookie_names == () and up.gets[0]["cookie"] is None


async def test_hop0_direct_png_and_webp_accepted(upstream):
    up: _Upstream = upstream.upstream
    up.route("/gg-dl/tok0=s2048", 200, [("Content-Type", "image/png")], _png(64, 32))
    img = await _fetch(upstream)
    assert (img.mime_type, img.width, img.height) == ("image/png", 64, 32)
    up.route("/gg-dl/tok0=s2048", 200, [("Content-Type", "image/webp; charset=binary")], _webp(10, 20))
    img = await _fetch(upstream)
    assert (img.mime_type, img.width, img.height) == ("image/webp", 10, 20)


async def test_relative_location_and_303_variants(upstream):
    up: _Upstream = upstream.upstream
    up.route("/gg-dl/tok0=s2048", 303, [("Location", f"https://{FIFE_HOST}/rd-gg-dl/f1")])
    up.route("/rd-gg-dl/f1", 302, [("Location", "https://lh5.googleusercontent.com/rd-gg-dl/final")])
    up.route("/rd-gg-dl/final", 200, [("Content-Type", "image/jpeg")], JPEG_2048)
    assert (await _fetch(upstream)).hops == 2
    # A relative Location from the relay stays on the relay host: rejected as a self-redirect.
    up.gets.clear()
    up.route("/rd-gg-dl/f1", 302, [("Location", "/rd-gg-dl/final")])
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)
    assert len(up.gets) == 2


async def test_set_cookie_for_auth_cookie_aborts_and_never_writes_back(upstream):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.routes["/rd-gg-dl/tok0-fife=s2048"]["headers"].append(
        ("Set-Cookie", f"{PSIDTS}=rotated; Domain=.google.com; Path=/; Secure")
    )
    cookies = _source_cookies()
    with pytest.raises(ImageFetchCookieRewrite) as info:
        await _fetch(upstream, cookies=cookies)
    assert "rotated" not in str(info.value)
    assert [c.value for c in cookies.jar if c.name == "__Secure-1PSIDTS"] == [""]
    assert len(up.gets) == 2


async def test_other_set_cookie_is_discarded_not_written_back(upstream):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    for path in list(up.routes):
        up.routes[path]["headers"].append(("Set-Cookie", "NID=planted; Domain=.google.com; Path=/; Secure"))
    cookies = _source_cookies()
    await _fetch(upstream, cookies=cookies)
    assert "NID" not in {c.name for c in cookies.jar}
    assert all("NID" not in (g["cookie"] or "") for g in up.gets)


@pytest.mark.parametrize(
    "location",
    [
        "http://work.fife.usercontent.google.com/rd-gg-dl/x",
        "https://evil.example/rd-gg-dl/x",
        "https://127.0.0.1/rd-gg-dl/x",
        "https://[::1]/rd-gg-dl/x",
        "//work.fife.usercontent.google.com/rd-gg-dl/x",
        "https://u@work.fife.usercontent.google.com/rd-gg-dl/x",
        "https://work.fife.usercontent.google.com:444/rd-gg-dl/x",
        "https://work.fife.usercontent.google.com./rd-gg-dl/x",
        "https://work.fife.usercontent.google.com/other/x",
        "https://other.fife.usercontent.google.com/rd-gg-dl/x",
        "https://lh3.googleusercontent.com/rd-gg-dl/skip-relay",
        "https://lh3.googleusercontent.com/gg-dl/loop",
        "https://work.fife.usercontent.google.com/rd-gg-dl/../x",
        "https://work.fife.usercontent.google.com\\rd-gg-dl/x",
    ],
)
async def test_hop0_location_variants_rejected_before_any_cookie(upstream, location):
    up: _Upstream = upstream.upstream
    up.route("/gg-dl/tok0=s2048", 302, [("Location", location)])
    with pytest.raises(ImageFetchError) as info:
        await _fetch(upstream)
    assert len(up.gets) == 1 and up.gets[0]["cookie"] is None
    assert "evil" not in str(info.value) and "fife" not in str(info.value)


async def test_relay_self_redirect_never_sends_cookie_twice(upstream):
    up: _Upstream = upstream.upstream
    up.route("/gg-dl/tok0=s2048", 302, [("Location", f"https://{FIFE_HOST}/rd-gg-dl/a")])
    up.route("/rd-gg-dl/a", 302, [("Location", f"https://{FIFE_HOST}/rd-gg-dl/b")])
    up.route("/rd-gg-dl/b", 200, [("Content-Type", "image/jpeg")], JPEG_2048)
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)
    assert len(up.gets) == 2
    assert sum(1 for g in up.gets if g["cookie"]) == 1


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_final_hop_redirect_rejected(upstream, status):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.route("/rd-gg-dl/tok0-final=s2048", status, [("Location", "https://lh3.googleusercontent.com/rd-gg-dl/z")])
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)
    assert len(up.gets) == 3


@pytest.mark.parametrize("status", [301, 307, 308])
async def test_unexpected_redirect_codes_rejected_on_hop0(upstream, status):
    up: _Upstream = upstream.upstream
    up.route("/gg-dl/tok0=s2048", status, [("Location", f"https://{FIFE_HOST}/rd-gg-dl/a")])
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)
    assert len(up.gets) == 1


@pytest.mark.parametrize(
    "location",
    [
        "https://accounts.google.com/ServiceLogin?continue=x",
        "https://consent.google.com/ml?continue=x",
        "https://www.google.com/sorry/index?continue=x",
        "https://lh3.googleusercontent.com/signin/v2/challenge",
        "https://accounts.google.com/AccountChooser",
        "/challenge/recaptcha",
    ],
)
async def test_challenge_redirects_raise_verification(upstream, location):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.routes["/rd-gg-dl/tok0-fife=s2048"]["headers"] = [("Location", location)]
    with pytest.raises(ServerVerificationRequired) as info:
        await _fetch(upstream)
    assert "accounts" not in str(info.value) and "continue" not in str(info.value)


@pytest.mark.parametrize(
    "ctype,body",
    [
        ("text/html; charset=utf-8", b"<html><head><title>Sign in</title></head><body>x</body></html>"),
        ("text/html", b"<html><form action='https://accounts.google.com/x'></form></html>"),
        ("text/plain", b"see /sorry/index for details"),
        ("text/html", b"<html><div class='g-recaptcha'></div></html>"),
    ],
)
@pytest.mark.parametrize("status", [200, 403])
async def test_challenge_bodies_raise_verification(upstream, ctype, body, status):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.route("/rd-gg-dl/tok0-final=s2048", status, [("Content-Type", ctype)], body)
    with pytest.raises(ServerVerificationRequired):
        await _fetch(upstream)


@pytest.mark.parametrize(
    "status,exc_type",
    [
        (401, AuthError),
        (403, ImageFetchError),
        (404, ImageFetchError),
        (410, ImageFetchError),
        (500, ImageFetchError),
        (502, ImageFetchError),
        (503, ImageFetchError),
        (429, ImageFetchRateLimited),
    ],
)
@pytest.mark.parametrize("ctype", ["text/plain", "text/html"])
async def test_status_mapping(upstream, status, exc_type, ctype):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.route("/rd-gg-dl/tok0-final=s2048", status, [("Content-Type", ctype)], b"<html>error page</html>")
    with pytest.raises(exc_type) as info:
        await _fetch(upstream)
    assert not isinstance(info.value, ServerVerificationRequired)
    if exc_type is ImageFetchError:
        assert info.value.status_code == status
    assert info.value.__cause__ is None and info.value.__suppress_context__


async def test_relay_hop_200_is_rejected(upstream):
    up: _Upstream = upstream.upstream
    up.route("/gg-dl/tok0=s2048", 302, [("Location", f"https://{FIFE_HOST}/rd-gg-dl/a")])
    up.route("/rd-gg-dl/a", 200, [("Content-Type", "image/jpeg")], JPEG_2048)
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)


@pytest.mark.parametrize(
    "ctype,body",
    [
        ("image/png", JPEG_2048),
        ("image/jpeg", _png()),
        ("image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'>" + b" " * 64 + b"</svg>"),
        ("text/html", b"<html><body>" + b"x" * 64 + b"</body></html>"),
        ("application/octet-stream", JPEG_2048),
        ("", JPEG_2048),
        ("image/jpeg", b"\xff\xd8\xff" + b"\x00" * 10),
        ("image/gif", b"GIF89a" + b"\x00" * 64),
        ("image/jpeg", b"\xff\xd8\xff\xe0" + b"\x00" * 64),
    ],
)
async def test_magic_and_content_type_mismatch_rejected(upstream, ctype, body):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    headers = [("Content-Type", ctype)] if ctype else []
    up.route("/rd-gg-dl/tok0-final=s2048", 200, headers, body)
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)


@pytest.mark.parametrize("length", [str(16 * 1024 * 1024 + 1), "abc", "-1", "1e9"])
async def test_content_length_limit_and_parse(upstream, length):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.route(
        "/rd-gg-dl/tok0-final=s2048",
        200,
        [("Content-Type", "image/jpeg"), ("Content-Length", length)],
        b"",
    )
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)


async def test_streamed_body_over_16_mib_aborts(upstream):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.route(
        "/rd-gg-dl/tok0-final=s2048",
        200,
        [("Content-Type", "image/jpeg")],
        JPEG_2048,
        chunked_total=16 * 1024 * 1024 + 65536,
    )
    with pytest.raises(ImageFetchError) as info:
        await _fetch(upstream)
    assert "size limit" in str(info.value)


async def test_trickle_body_hits_hop_timeout(upstream, monkeypatch):
    monkeypatch.setattr(image_fetch, "HOP_TIMEOUT_S", 0.6)
    monkeypatch.setattr(image_fetch, "CHAIN_TIMEOUT_S", 1.5)
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.route("/rd-gg-dl/tok0-final=s2048", 200, [("Content-Type", "image/jpeg")], JPEG_2048, trickle=3.0)
    t0 = time.monotonic()
    with pytest.raises(ImageFetchError) as info:
        await _fetch(upstream)
    assert time.monotonic() - t0 < 2.5
    assert info.value.status_code == 504


async def test_chain_deadline_bounds_slow_hops(upstream, monkeypatch):
    monkeypatch.setattr(image_fetch, "HOP_TIMEOUT_S", 0.8)
    monkeypatch.setattr(image_fetch, "CHAIN_TIMEOUT_S", 1.0)
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.hold_get["/gg-dl/tok0=s2048"] = 0.6
    up.hold_get["/rd-gg-dl/tok0-fife=s2048"] = 0.6
    t0 = time.monotonic()
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)
    assert time.monotonic() - t0 < 2.0


async def test_hop_sessions_are_isolated_closed_and_empty(upstream, monkeypatch):
    created = []
    real = image_fetch._new_hop_session

    def spy(**kw):
        session = real(**kw)
        created.append(session)
        return session

    monkeypatch.setattr(image_fetch, "_new_hop_session", spy)
    up: _Upstream = upstream.upstream
    up.happy_chain()
    for path in list(up.routes):
        up.routes[path]["headers"].append(("Set-Cookie", "NID=planted; Path=/"))
    await _fetch(upstream)
    assert len(created) == 3
    for s in created:
        assert len(list(s.cookies.jar)) == 0 and s._closed
        assert s.allow_redirects is False and s.max_redirects == 0 and s.discard_cookies is True


async def test_preloaded_hop_session_is_refused(upstream, monkeypatch):
    real = image_fetch._new_hop_session

    def dirty(**kw):
        session = real(**kw)
        session.cookies.set("leak", "v", domain="127.0.0.1")
        return session

    monkeypatch.setattr(image_fetch, "_new_hop_session", dirty)
    upstream.upstream.happy_chain()
    with pytest.raises(ImageFetchError):
        await _fetch(upstream)
    assert upstream.upstream.gets == []


async def test_initial_url_must_be_hop0_shape(upstream):
    for url in (
        f"https://{FIFE_HOST}/rd-gg-dl/x",
        "https://lh3.googleusercontent.com/rd-gg-dl/x",
        "https://lh7.googleusercontent.com/gg-dl/x",
        "https://lh3.googleusercontent.com/gg-dl/",
        "https://lh3.googleusercontent.com/gg-dl/x?sig=1",
    ):
        with pytest.raises(ImageFetchError):
            await _fetch(upstream, url=url)
    assert upstream.upstream.gets == []


# --------------------------------------------------------------------------------------------------
# 3. GeminiClient.generate_image + GeminiService: generated_images only, delete after fetch, cancellation
# --------------------------------------------------------------------------------------------------


@pytest.fixture()
async def service(upstream):
    svc = GeminiService(fixture_port=upstream.server_address[1], alias="main")
    assert await svc.authorize("fixture_psid", "") == "active"
    try:
        yield svc
    finally:
        await svc.close()


async def _wait(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


@pytest.mark.parametrize("model,expect_68", [("gemini-4-hydrogen", 1), ("gemini-4-neon", 2)])
async def test_generate_image_deletes_chat_after_fetch(upstream, service, model, expect_68):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    async with service.operation(generate=True) as (client, _):
        result = await client.generate_image("draw a cat", model=model)
    assert isinstance(result, ImageGenerationResult)
    assert result.image.width == 2048 and result.image.mime_type == "image/jpeg"
    gen = up.generate_requests[0]
    assert gen["inner"][45] == 1 and gen["inner"][68] == expect_68
    assert up.delete_cids == [gen["cid"]]
    kinds = [e[0] for e in up.events]
    assert kinds.index("delete") > max(i for i, k in enumerate(kinds) if k == "get")
    assert client._temp_cleanup_tasks == {}
    # Only the gateway's own allowlisted cookie reached the relay hop (fixture session has no 1PSIDTS).
    assert up.gets[1]["cookies_all"] == [f"{PSID}=fixture_psid"]
    assert service.state is SessionState.ACTIVE


async def test_generate_image_ignores_web_images(upstream, service):
    up: _Upstream = upstream.upstream
    up.include_image = False
    up.include_web_image = True
    async with service.operation(generate=True) as (client, _):
        with pytest.raises(APIError) as info:
            await client.generate_image("draw", model="gemini-4-hydrogen")
    assert "no generated image" in str(info.value)
    assert up.gets == []
    assert up.delete_cids == [up.generate_requests[0]["cid"]]


async def test_generate_image_cancel_during_fetch_still_deletes(upstream, service):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.hold_get["/rd-gg-dl/tok0-final=s2048"] = 1.5

    async def run():
        async with service.operation(generate=True) as (client, _):
            return await client.generate_image("draw", model="gemini-4-neon")

    task = asyncio.create_task(run())
    assert await _wait(lambda: any(g["path"].endswith("final=s2048") for g in up.gets))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _wait(lambda: len(up.delete_cids) == 1)
    assert up.delete_cids == [up.generate_requests[0]["cid"]]


@pytest.mark.parametrize("status", [403, 404, 500])
async def test_fetch_failure_still_deletes_and_keeps_session(upstream, service, status):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.route("/rd-gg-dl/tok0-final=s2048", status, [("Content-Type", "text/plain")], b"no")
    async with service.operation(generate=True) as (client, _):
        with pytest.raises(ImageFetchError):
            await client.generate_image("draw", model="gemini-4-hydrogen")
    assert up.delete_cids == [up.generate_requests[0]["cid"]]
    assert service.state is SessionState.ACTIVE


async def test_reference_images_upload_cookieless_then_settle(upstream, service):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    async with service.operation(generate=True) as (client, _):
        await client.generate_image(
            "edit", model="gemini-4-hydrogen", images=[(PNG_REF, "image/png")], upload_settle_s=0.3
        )
    assert len(up.uploads) == 1 and up.uploads[0]["cookie"] is None
    gap = up.generate_requests[0]["t"] - up.uploads[0]["t"]
    assert gap >= 0.28
    req_files = up.generate_requests[0]["inner"][0][3]
    assert req_files and req_files[0][0][0].startswith("/contrib_service/")


# --------------------------------------------------------------------------------------------------
# 4. HTTP route: contract, validation, error mapping with unchanged account state, order and lock
# --------------------------------------------------------------------------------------------------


def _client_for(service):
    app = create_app(token=TOKEN, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {TOKEN}"}
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963", timeout=30), headers


async def test_route_success_contract(upstream, service, monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_UPLOAD_SETTLE_S", "0")
    up: _Upstream = upstream.upstream
    up.happy_chain()
    client, headers = _client_for(service)
    async with client:
        resp = await client.post("/v1/images/generations", json={"prompt": "a cat"}, headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.headers["cache-control"] == "no-store"
        body = resp.json()
        assert set(body) == {"created", "data", "text"}
        item = body["data"][0]
        assert base64.b64decode(item["b64_json"]) == JPEG_2048
        assert (item["mime_type"], item["width"], item["height"], item["bytes"]) == (
            "image/jpeg", 2048, 2048, len(JPEG_2048))
        assert body["text"] == "Here is your image."
        assert "googleusercontent" not in resp.text and "gg-dl" not in resp.text and "_1155" not in resp.text
        diag = (await client.get("/v1/diag", headers=headers)).json()
    assert up.generate_requests[0]["inner"][45] == 1
    assert up.delete_cids == [up.generate_requests[0]["cid"]]
    dump = json.dumps(diag)
    assert "tok0" not in dump and "a cat" not in dump and "fixture_psid" not in dump


async def test_route_scoped_and_reference_images(upstream, service, monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_UPLOAD_SETTLE_S", "0.05")
    up: _Upstream = upstream.upstream
    up.happy_chain()
    data_url = "data:image/png;base64," + base64.b64encode(PNG_REF).decode()
    client, headers = _client_for(service)
    async with client:
        resp = await client.post(
            "/a/main/v1/images/generations",
            json={"prompt": "edit", "images": [data_url, data_url], "size": "s2048", "n": 1,
                  "response_format": "b64_json"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        missing = await client.post("/a/nobody/v1/images/generations", json={"prompt": "x"}, headers=headers)
        assert missing.status_code == 404
    assert len(up.uploads) == 2 and all(u["cookie"] is None for u in up.uploads)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"prompt": ""},
        {"prompt": "   "},
        {"prompt": 3},
        {"prompt": "x", "size": "s1024"},
        {"prompt": "x", "size": 2048},
        {"prompt": "x", "response_format": "url"},
        {"prompt": "x", "response_format": "png"},
        {"prompt": "x", "n": 2},
        {"prompt": "x", "n": True},
        {"prompt": "x", "model": "bad model!"},
        {"prompt": "x", "images": "data:image/png;base64,AAAA"},
        {"prompt": "x", "images": ["https://example.org/a.png"]},
        {"prompt": "x", "images": ["data:image/svg+xml;base64,PHN2Zz4="]},
        {"prompt": "x", "images": ["data:image/png;base64," + base64.b64encode(PNG_REF).decode()] * 5},
        {"prompt": "x", "images": ["data:image/png;base64," + base64.b64encode(JPEG_2048).decode()]},
    ],
)
async def test_route_rejects_invalid_requests(upstream, service, body):
    client, headers = _client_for(service)
    async with client:
        resp = await client.post("/v1/images/generations", json=body, headers=headers)
    assert resp.status_code == 400, resp.text
    err = resp.json()["error"]
    assert set(err) >= {"message", "type", "code"}
    assert upstream.upstream.generate_requests == []


async def test_route_requires_bearer(upstream, service):
    client, headers = _client_for(service)
    async with client:
        resp = await client.post(
            "/v1/images/generations", json={"prompt": "x"}, headers={"Host": headers["Host"]}
        )
    assert resp.status_code == 401


@pytest.mark.parametrize(
    "status,expected,code",
    [
        (403, 502, "image_fetch_failed"),
        (404, 502, "image_fetch_failed"),
        (500, 502, "image_fetch_failed"),
        (503, 502, "image_fetch_failed"),
        (429, 429, "image_rate_limited"),
    ],
)
async def test_route_fetch_errors_keep_account_state(upstream, service, status, expected, code, monkeypatch):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.route("/rd-gg-dl/tok0-final=s2048", status, [("Content-Type", "text/plain")], b"nope")
    before = (service.state, service.error, service.cooldown_until, service.failed_requests)
    client, headers = _client_for(service)
    async with client:
        resp = await client.post("/v1/images/generations", json={"prompt": "x"}, headers=headers)
    assert resp.status_code == expected
    err = resp.json()["error"]
    assert err["code"] == code and "http" not in err["message"]
    assert (service.state, service.error, service.cooldown_until, service.failed_requests) == before
    assert up.delete_cids == [up.generate_requests[0]["cid"]]


async def test_route_no_image_maps_to_502_without_trip(upstream, service):
    up: _Upstream = upstream.upstream
    up.include_image = False
    client, headers = _client_for(service)
    async with client:
        resp = await client.post("/v1/images/generations", json={"prompt": "x"}, headers=headers)
    assert resp.status_code == 502 and resp.json()["error"]["code"] == "no_image_generated"
    assert service.state is SessionState.ACTIVE


async def test_route_challenge_trips_like_verification(upstream, service):
    up: _Upstream = upstream.upstream
    up.happy_chain()
    up.routes["/rd-gg-dl/tok0-fife=s2048"]["headers"] = [("Location", "https://accounts.google.com/ServiceLogin")]
    client, headers = _client_for(service)
    async with client:
        resp = await client.post("/v1/images/generations", json={"prompt": "x"}, headers=headers)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "server_verification_required"
    assert service.state is SessionState.TRIPPED


# ---- pool: account order, scope, single attempt per slot, lock = 1 ----


class _ImgClient:
    def __init__(self, alias: str, log: list, script: list | None = None, delay: float = 0.0) -> None:
        self.alias = alias
        self.log = log
        self.script = list(script or [])
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self.client = None
        self.cookies = Cookies()
        self.access_token = "tok"
        self._models = [SimpleNamespace(model_name=image_generation.DEFAULT_IMAGE_MODEL, is_available=True, locked=False, capacity=2)]

    def list_models(self):
        return list(self._models)

    def resolve_model(self, name: str):
        for m in self._models:
            if m.model_name == name:
                return m
        raise ValueError("unknown model")

    async def close(self) -> None:
        return None

    async def generate_image(self, prompt, *, model, images, size_suffix, upload_settle_s):
        self.log.append(self.alias)
        self.active += 1
        _ImgClient.global_active += 1
        _ImgClient.global_max = max(_ImgClient.global_max, _ImgClient.global_active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            step = self.script.pop(0) if self.script else None
            if isinstance(step, BaseException):
                raise step
            img = FetchedImage(JPEG_2048, "image/jpeg", 2048, 2048, 2, ("__Secure-1PSID",))
            return ImageGenerationResult(image=img, text=f"from {self.alias}")
        finally:
            self.active -= 1
            _ImgClient.global_active -= 1


_ImgClient.global_active = 0
_ImgClient.global_max = 0


def _pool(aliases, scripts=None, reserved=(), delay=0.0):
    pool = AccountPool(fixture_port=None, reserved_accounts=reserved, port=48963)
    log: list = []
    now = time.monotonic()
    for alias in aliases:
        slot = pool.add_slot(alias, f"psid-{alias}", "", {})
        slot.service.client = _ImgClient(alias, log, (scripts or {}).get(alias), delay)
        slot.service.state = SessionState.ACTIVE
        slot.service.rotate_at = now + 3600
        slot.service._detect_tier()
    return pool, log


async def _post(pool, path="/v1/images/generations", body=None):
    client, headers = _client_for(pool)
    async with client:
        return await client.post(path, json=body or {"prompt": "x"}, headers=headers)


async def test_pool_order_env_is_priority_and_allowlist(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "ultra, main,alt1")
    pool, log = _pool(["main", "alt1", "alt2", "ultra"], reserved=("ultra",))
    resp = await _post(pool)
    assert resp.status_code == 200 and resp.json()["text"] == "from ultra"
    assert log == ["ultra"]

    pool, log = _pool(
        ["main", "alt1", "alt2", "ultra"],
        scripts={"ultra": [UsageLimitExceededError("limit")], "main": [TemporarilyBlockedError("429")]},
        reserved=("ultra",),
    )
    resp = await _post(pool)
    assert resp.status_code == 200 and resp.json()["text"] == "from alt1"
    assert log == ["ultra", "main", "alt1"]

    pool, log = _pool(
        ["main", "alt1", "alt2", "ultra"],
        scripts={a: [UsageLimitExceededError("limit")] for a in ("ultra", "main", "alt1")},
        reserved=("ultra",),
    )
    resp = await _post(pool)
    assert resp.status_code == 429
    assert log == ["ultra", "main", "alt1"]  # alt2 is not listed: never used, every slot tried once


async def test_pool_default_order_skips_reserved(monkeypatch):
    monkeypatch.delenv("GPOOL_IMAGE_ACCOUNT_ORDER", raising=False)
    pool, log = _pool(["ultra", "main", "alt1"], scripts={"main": [UsageLimitExceededError("x")]}, reserved=("ultra",))
    resp = await _post(pool)
    assert resp.status_code == 200 and log == ["main", "alt1"]


async def test_pool_scope_is_strict(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "ultra,main,alt1")
    pool, log = _pool(["main", "alt1", "ultra"], scripts={"alt1": [UsageLimitExceededError("x")]}, reserved=("ultra",))
    resp = await _post(pool, "/a/alt1/v1/images/generations")
    assert resp.status_code == 429 and log == ["alt1"]
    pool, log = _pool(["main", "alt1", "ultra"], reserved=("ultra",))
    resp = await _post(pool, "/a/main,alt1/v1/images/generations")
    assert resp.status_code == 200 and log == ["main"]
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main")
    pool, log = _pool(["main", "alt1"])
    resp = await _post(pool, "/a/alt1/v1/images/generations")
    assert resp.status_code == 503 and log == []


async def test_pool_fetch_fault_does_not_fail_over_or_change_state(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main,alt1")
    pool, log = _pool(["main", "alt1"], scripts={"main": [ImageFetchError("x", status_code=403)]})
    snap = {s.alias: (s.service.state, s.service.cooldown_until, s.consecutive_upstream_errors) for s in pool.slots}
    resp = await _post(pool)
    assert resp.status_code == 502 and log == ["main"]
    assert {s.alias: (s.service.state, s.service.cooldown_until, s.consecutive_upstream_errors)
            for s in pool.slots} == snap
    pool, log = _pool(["main", "alt1"], scripts={"main": [ImageFetchRateLimited("x")]})
    resp = await _post(pool)
    assert resp.status_code == 429 and log == ["main"]
    assert pool.get_slot("main").service.state is SessionState.ACTIVE


async def test_pool_lock_serializes_generation(monkeypatch):
    monkeypatch.delenv("GPOOL_IMAGE_ACCOUNT_ORDER", raising=False)
    _ImgClient.global_active = 0
    _ImgClient.global_max = 0
    pool, log = _pool(["main", "alt1"], delay=0.2)
    app = create_app(token=TOKEN, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963", timeout=30) as client:
        results = await asyncio.gather(
            *[client.post("/v1/images/generations", json={"prompt": "x"}, headers=headers) for _ in range(3)]
        )
    assert [r.status_code for r in results] == [200, 200, 200]
    assert _ImgClient.global_max == 1 and len(log) == 3


async def test_image_route_does_not_use_coalescer(monkeypatch):
    pool, log = _pool(["main"])
    app = create_app(token=TOKEN, service=pool)
    called = []
    monkeypatch.setattr(type(app.state.coalescer), "submit", lambda *a, **k: called.append(1), raising=False)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as client:
        resp = await client.post("/v1/images/generations", json={"prompt": "x"}, headers=headers)
    assert resp.status_code == 200 and called == []


# ---- R1 review fixes: fault cooldown before failover, skip cooling slots, request history ----


async def test_failover_cools_limited_account_so_next_request_skips_it(monkeypatch):
    """Counterexample 1: ultra hits its usage limit; the second request must not hit ultra again."""
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "ultra,main")
    pool, log = _pool(["main", "ultra"], scripts={"ultra": [UsageLimitExceededError("limit")]}, reserved=("ultra",))
    first = await _post(pool)
    second = await _post(pool)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["text"] == "from main" and second.json()["text"] == "from main"
    assert log == ["ultra", "main", "main"]
    ultra = pool.get_slot("ultra")
    assert ultra.service.cooldown_until - time.monotonic() > 250.0
    assert ultra.service.state is SessionState.ACTIVE
    assert pool.get_slot("main").service.cooldown_until <= time.monotonic()


@pytest.mark.parametrize(
    ("exc", "min_cool", "max_cool"),
    [
        (TemporarilyBlockedError("429"), 40.0, 46.0),
        (UsageLimitExceededError("limit"), 290.0, 301.0),
    ],
)
async def test_failover_records_fault_with_chat_semantics(monkeypatch, exc, min_cool, max_cool):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main,alt1")
    pool, log = _pool(["main", "alt1"], scripts={"main": [exc]})
    resp = await _post(pool)
    assert resp.status_code == 200 and log == ["main", "alt1"]
    remaining = pool.get_slot("main").service.cooldown_until - time.monotonic()
    assert min_cool < remaining <= max_cool
    assert pool.get_slot("alt1").service.cooldown_until <= time.monotonic()


async def test_failover_on_overload_uses_upstream_overloaded_backoff(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main,alt1")
    pool, log = _pool(["main", "alt1"], scripts={"main": [APIError("busy", status_code=503)]})
    resp = await _post(pool)
    assert resp.status_code == 200 and log == ["main", "alt1"]
    main = pool.get_slot("main")
    assert main.consecutive_503 == 1
    assert main.service.cooldown_until > time.monotonic()
    assert main.needs_renew is False


async def test_upstream_error_is_counted_like_chat_and_fails_over_once_cooling(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main,alt1")
    pool, log = _pool(["main", "alt1"], scripts={"main": [APIError("x", status_code=500)]})
    resp = await _post(pool)
    # Below the chat path's consecutive-error threshold: counted, no cooldown, no replay on another account.
    assert resp.status_code == 502 and log == ["main"]
    main = pool.get_slot("main")
    assert main.consecutive_upstream_errors == 1
    assert main.service.cooldown_until <= time.monotonic()
    main.consecutive_upstream_errors = 2
    main.service.client.script = [APIError("x", status_code=500)]
    resp = await _post(pool)
    assert resp.status_code == 200 and log == ["main", "main", "alt1"]
    assert main.service.cooldown_until > time.monotonic()


async def test_short_cooldown_on_first_candidate_goes_straight_to_idle_slot(monkeypatch):
    """Counterexample 2: ultra cools for a few seconds, main is idle; the request uses main without waiting."""
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "ultra,main")
    pool, log = _pool(["main", "ultra"], reserved=("ultra",))
    pool.get_slot("ultra").service.cooldown_until = time.monotonic() + 2.0
    started = time.monotonic()
    resp = await _post(pool)
    elapsed = time.monotonic() - started
    assert resp.status_code == 200 and resp.json()["text"] == "from main"
    assert log == ["main"] and elapsed < 1.0


async def test_cooling_first_candidate_is_still_tried_after_healthy_ones_fail(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "ultra,main")
    pool, log = _pool(["main", "ultra"], scripts={"main": [TemporarilyBlockedError("429")]}, reserved=("ultra",))
    pool.get_slot("ultra").service.cooldown_until = time.monotonic() + 0.3
    resp = await _post(pool)
    assert resp.status_code == 200 and resp.json()["text"] == "from ultra"
    assert log == ["main", "ultra"]


async def test_all_candidates_cooling_waits_for_the_earliest(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "ultra,main")
    pool, log = _pool(["main", "ultra"], reserved=("ultra",))
    now = time.monotonic()
    pool.get_slot("ultra").service.cooldown_until = now + 30.0
    pool.get_slot("main").service.cooldown_until = now + 0.3
    started = time.monotonic()
    resp = await _post(pool)
    assert resp.status_code == 200 and log == ["main"]
    assert 0.2 < time.monotonic() - started < 5.0


async def test_all_candidates_cooling_past_budget_returns_429(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "ultra,main")
    pool, log = _pool(["main", "ultra"], reserved=("ultra",))
    now = time.monotonic()
    pool.get_slot("ultra").service.cooldown_until = now + 300.0
    pool.get_slot("main").service.cooldown_until = now + 300.0
    started = time.monotonic()
    resp = await _post(pool)
    assert resp.status_code == 429 and log == []
    assert time.monotonic() - started < 5.0


async def test_single_candidate_still_queues_through_short_cooldown(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "ultra,main")
    pool, log = _pool(["main", "ultra"], reserved=("ultra",))
    pool.get_slot("main").service.cooldown_until = time.monotonic() + 0.3
    started = time.monotonic()
    resp = await _post(pool, "/a/main/v1/images/generations")
    assert resp.status_code == 200 and log == ["main"]
    assert time.monotonic() - started >= 0.25


async def test_fetch_faults_leave_fault_bookkeeping_untouched(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main,alt1")
    for exc in (ImageFetchError("x", status_code=403), ImageFetchRateLimited("x"), ImageFetchCookieRewrite("x")):
        pool, log = _pool(["main", "alt1"], scripts={"main": [exc]})
        main = pool.get_slot("main")
        before = (main.service.cooldown_until, main.consecutive_503, main.consecutive_upstream_errors,
                  main.error_epoch, main.last_error, main.needs_renew, main.service.cooldown_reason)
        resp = await _post(pool)
        assert resp.status_code in (429, 502) and log == ["main"]
        assert (main.service.cooldown_until, main.consecutive_503, main.consecutive_upstream_errors,
                main.error_epoch, main.last_error, main.needs_renew, main.service.cooldown_reason) == before


_SECRET_PROMPT = "SECRET-PROMPT-7f3a draw a lighthouse"


async def test_request_history_records_sanitized_image_entry(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main")
    pool, log = _pool(["main"])
    ref = "data:image/png;base64," + base64.b64encode(_png(64, 64)).decode()
    before_total = pool.total_requests
    resp = await _post(pool, body={"prompt": _SECRET_PROMPT, "images": [ref]})
    assert resp.status_code == 200
    assert pool.total_requests == before_total + 1 and pool.in_flight == {}
    entries = [e for e in pool.event_log if e["path"] == "/v1/images/generations"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["account"] == "main" and entry["model"] == image_generation.DEFAULT_IMAGE_MODEL
    assert entry["status_code"] == 200 and entry["total_s"] is not None
    dumped = json.dumps(list(pool.event_log), ensure_ascii=False, default=str)
    for leak in ("SECRET-PROMPT", "lighthouse", "googleusercontent", "https://", "base64", "b64",
                 resp.json()["data"][0]["b64_json"][:32], ref[22:54]):
        assert leak not in dumped
    assert f"{len(JPEG_2048)}" in entry["note"] and "1" in entry["note"]


async def test_request_history_records_failures_and_clears_in_flight(monkeypatch):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main")
    pool, log = _pool(["main"], scripts={"main": [ImageGenerationError("none")]})
    before_failed = pool.failed_requests
    resp = await _post(pool, body={"prompt": _SECRET_PROMPT})
    assert resp.status_code == 502
    assert pool.failed_requests == before_failed + 1 and pool.in_flight == {}
    entry = [e for e in pool.event_log if e["path"] == "/v1/images/generations"][-1]
    assert entry["status_code"] == 502
    assert "SECRET-PROMPT" not in json.dumps(list(pool.event_log), ensure_ascii=False, default=str)


def test_jpeg_dimensions_stop_at_end_of_image_marker():
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, 300, 400, 1) + b"\x01\x11\x00"
    assert image_dimensions(b"\xff\xd8\xff\xd9\x00\x02" + sof + b"\x00" * 40, "image/jpeg") is None
    assert image_dimensions(_jpeg(400, 300), "image/jpeg") == (400, 300)


def test_image_dimensions_reject_sizes_above_65535():
    assert image_dimensions(_png(70_000, 64), "image/png") is None
    assert image_dimensions(_png(64, 70_000), "image/png") is None
    assert image_dimensions(_webp(70_000, 64), "image/webp") is None
    assert image_dimensions(_png(65_535, 64), "image/png") == (65_535, 64)


# --------------------------------------------------------------------------------------------------
# 5. Static guards: isolation from SessionTransport, forbidden options, AGPL notices
# --------------------------------------------------------------------------------------------------


def test_transport_allowlist_unchanged_and_no_image_hosts():
    assert _ALLOWED == {
        Endpoint.INIT: "GET",
        Endpoint.BATCH_EXEC: "POST",
        Endpoint.GENERATE: "POST",
        Endpoint.ROTATE_COOKIES: "POST",
        Endpoint.UPLOAD: "POST",
    }
    src = (REPO_ROOT / "vendor/gemini_webapi/utils/local_transport.py").read_text(encoding="utf-8")
    for host in ("googleusercontent", "fife", "gg-dl"):
        assert host not in src


_GUARDED = (
    "vendor/gemini_webapi/utils/image_fetch.py",
    "vendor/gemini_webapi/client.py",
    "vendor/gemini_webapi/types/image.py",
    "app/image_generation.py",
    "app/openai_api.py",
)


@pytest.mark.parametrize("rel", _GUARDED)
def test_no_redirect_following_or_tls_bypass(rel):
    tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg in ("allow_redirects", "verify", "trust_env"):
            bad = {"allow_redirects": True, "verify": False, "trust_env": True}[node.arg]
            assert not (isinstance(node.value, ast.Constant) and node.value.value is bad), (
                f"{rel}:{node.value.lineno} sets {node.arg}={bad}"
            )


@pytest.mark.parametrize("rel", ("vendor/gemini_webapi/utils/image_fetch.py", "app/image_generation.py"))
def test_fetch_path_never_reads_host_cookies(rel):
    src = (REPO_ROOT / rel).read_text(encoding="utf-8")
    assert "_GEMINI_HOST_COOKIES" not in src and "__Host-" not in src
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value not in ("OSID", "SAPISID", "__Secure-1PSIDCC", "X-Same-Domain", "Origin")


def test_fetch_module_has_no_app_import_and_session_options():
    src = (REPO_ROOT / "vendor/gemini_webapi/utils/image_fetch.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("app")
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("app") for a in node.names)
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "AsyncSession"]
    assert len(calls) == 1
    kw = {k.arg: k.value for k in calls[0].keywords}
    assert kw["allow_redirects"].value is False and kw["verify"].value is True and kw["trust_env"].value is False
    assert kw["max_redirects"].value == 0 and kw["retry"].value == 0 and kw["discard_cookies"].value is True
    req = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "request"]
    assert len(req) == 1
    rkw = {k.arg: k.value for k in req[0].keywords}
    assert rkw["discard_cookies"].value is True and rkw["allow_redirects"].value is False
    assert rkw["stream"].value is True


def test_generate_image_reads_generated_images_only():
    tree = ast.parse((REPO_ROOT / "vendor/gemini_webapi/client.py").read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "generate_image")
    attrs = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
    assert "generated_images" in attrs
    assert not attrs & {"web_images", "generated_videos", "generated_media", "images", "videos", "media"}
    gen_call = next(
        n for n in ast.walk(fn) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "_generate"
    )
    kws = {k.arg: k.value for k in gen_call.keywords}
    assert kws["temporary"].value is True and isinstance(kws["cleanup_sink"], ast.Name)


def test_agpl_notices_for_2026_12_13():
    for rel in (
        "vendor/gemini_webapi/utils/image_fetch.py",
        "vendor/gemini_webapi/client.py",
        "vendor/gemini_webapi/types/image.py",
    ):
        head = "\n".join((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()[:15])
        assert "2026-12-13" in head and ("AGPL-3.0 §5(a)" in head or "AGPL-3.0" in head), rel
    notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "2026-12-13" in notices and "image_fetch.py" in notices


_NO_ACCESS_REPLY = (
    "Normally I can help with things like this, but I don't seem to have access to that content. "
    "You can try again or ask me for something else."
)


@pytest.mark.parametrize(
    ("text", "category"),
    [
        (_NO_ACCESS_REPLY, "no_access_to_content"),
        ("I'm unable to fulfill this request.", "canned_refusal"),
        ("\n\n_1156\n\n", "placeholder_only"),
        ("", "empty"),
        ("Here is a description of a red circle instead.", "other_text"),
    ],
)
async def test_no_image_502_records_sanitized_reply_category(monkeypatch, text, category):
    monkeypatch.setenv("GPOOL_IMAGE_ACCOUNT_ORDER", "main")
    err = ImageGenerationError("Gemini returned no generated image.")
    err.reply_text = text
    pool, log = _pool(["main"], scripts={"main": [err]})
    app = create_app(token=TOKEN, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as client:
        resp = await client.post("/v1/images/generations", json={"prompt": _SECRET_PROMPT}, headers=headers)
    assert resp.status_code == 502 and resp.json()["error"]["code"] == "no_image_generated"
    assert text[:20] not in resp.text or not text
    diag = [d for d in openai_api._DIAG_LOG if d.get("kind") == "image"][-1]
    assert diag["no_image_reply"] == category and diag["no_image_text_chars"] == len(text)
    dumped = json.dumps([list(openai_api._DIAG_LOG), list(pool.event_log)], ensure_ascii=False, default=str)
    assert "SECRET-PROMPT" not in dumped
    if text.strip() and category != "placeholder_only":
        assert text[:24] not in dumped
    entry = [e for e in pool.event_log if e["path"] == "/v1/images/generations"][-1]
    assert category in entry["note"]


def test_vendor_no_image_error_carries_reply_text_without_message_leak():
    src = (REPO_ROOT / "vendor/gemini_webapi/client.py").read_text(encoding="utf-8")
    assert "reply_text" in src
    err = ImageGenerationError("Gemini returned no generated image.")
    assert str(err) == "Gemini returned no generated image."
