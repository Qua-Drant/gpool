"""Tests for vendored gemini_webapi transport: direct-by-default, explicit proxy env, and isolation."""

from __future__ import annotations

import socket

import pytest

from gemini_webapi.utils import (
    get_cookies_cache_path,
    load_browser_cookies,
    local_transport,
    save_cookies,
)

_PROXY_ENV_KEYS = ("GPOOL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")


def _clear_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _PROXY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_default_direct_without_probing_any_socket(monkeypatch: pytest.MonkeyPatch):
    _clear_proxy_env(monkeypatch)

    def _forbid_connect(*args, **kwargs):
        raise AssertionError("Transport must not probe local ports by default")

    monkeypatch.setattr(socket, "create_connection", _forbid_connect)

    assert local_transport._detect_local_proxy() is None
    transport = local_transport.SessionTransport()
    try:
        assert transport.local_proxy is None
    finally:
        # Close synchronously via underlying curl session cleanup if needed
        assert transport.fixture_port is None


def test_explicit_gpool_proxy_and_precedence(monkeypatch: pytest.MonkeyPatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:18082")
    assert local_transport._detect_local_proxy() == "http://127.0.0.1:18082"

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18081")
    assert local_transport._detect_local_proxy() == "http://127.0.0.1:18081"

    monkeypatch.setenv("GPOOL_PROXY", "http://127.0.0.1:18080")
    assert local_transport._detect_local_proxy() == "http://127.0.0.1:18080"

    transport = local_transport.SessionTransport()
    assert transport.local_proxy == "http://127.0.0.1:18080"

    # Fixture port always stays direct on loopback even when proxy env is set
    fixture_transport = local_transport.SessionTransport(fixture_port=19000)
    assert fixture_transport.local_proxy is None


def test_invalid_proxy_scheme_ignored(monkeypatch: pytest.MonkeyPatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("GPOOL_PROXY", "ftp://127.0.0.1:2121")
    assert local_transport._detect_local_proxy() is None


def test_disk_cookie_cache_and_browser_cookie_loading_disabled():
    with pytest.raises(PermissionError):
        load_browser_cookies()
    with pytest.raises(PermissionError):
        save_cookies({})
    with pytest.raises(PermissionError):
        get_cookies_cache_path()


def test_per_instance_extra_cookies_isolation_and_global_helpers_retired():
    from pathlib import Path
    from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS

    for retired in (
        "_EXTRA_COOKIES",
        "_EXTRA_COOKIES_VERSION",
        "set_extra_cookies",
        "get_extra_cookies",
        "get_extra_cookies_version",
    ):
        assert not hasattr(local_transport, retired)

    t1 = local_transport.SessionTransport(
        extra_cookies={"OSID": "osid-a", COOKIE_1PSID: "ignored", COOKIE_1PSIDTS: "ignored"}
    )
    t2 = local_transport.SessionTransport(extra_cookies={"__Secure-OSID": "osid-b"})
    t3 = local_transport.SessionTransport()

    assert t1._extra_cookies == {"OSID": "osid-a"}
    assert t2._extra_cookies == {"__Secure-OSID": "osid-b"}
    assert t3._extra_cookies == {}

    head = "\n".join(Path(local_transport.__file__).read_text(encoding="utf-8").splitlines()[:8])
    assert "AGPL-3.0 §5(a)" in head
    assert "2026-12-11" in head


async def test_service_trip_and_failed_authorize_clear_extra_cookies_in_memory(monkeypatch):
    from gemini_webapi import GeminiClient
    from gemini_webapi.exceptions import AuthError

    from app.errors import FAILED
    from app.gemini_service import GeminiService, SessionState

    svc = GeminiService(fixture_port=None, alias="s1-trip")
    transport = local_transport.SessionTransport(
        extra_cookies={"OSID": "osid-trip-secret", "__Secure-OSID": "sec-osid-trip-secret"}
    )
    client = GeminiClient("psid-trip", "ts-trip")
    client.client = transport
    client.access_token = "tok-trip"
    svc.client = client
    svc.state = SessionState.ACTIVE
    svc._extra_cookies = {"OSID": "osid-trip-secret", "__Secure-OSID": "sec-osid-trip-secret"}
    svc.refresh_secret_cache()
    assert "osid-trip-secret" in svc.get_guard_secrets()
    assert "sec-osid-trip-secret" in svc.get_guard_secrets()

    await svc._trip(FAILED, published=False)

    assert svc.state is SessionState.TRIPPED
    assert svc.client is None
    assert svc._extra_cookies == {}
    assert svc._secret_cache == ()
    assert svc._secret_cache_key == (None, None, (), (None, None))
    assert transport._extra_cookies == {}

    # Failed authorize() must also leave no extra cookies lingering on the tripped service.
    async def _fail_init(self, *args, **kwargs):
        raise AuthError("expired")

    monkeypatch.setattr(GeminiClient, "init", _fail_init)
    svc2 = GeminiService(fixture_port=None, alias="s1-auth-fail")
    code = await svc2.authorize(
        "psid-fail",
        "ts-fail",
        extra_cookies={"OSID": "osid-auth-fail", "__Secure-OSID": "sec-osid-auth-fail"},
    )
    assert code == "session_expired"
    assert svc2.state is SessionState.TRIPPED
    assert svc2._extra_cookies == {}
    assert svc2._secret_cache_key == (None, None, (), (None, None))
