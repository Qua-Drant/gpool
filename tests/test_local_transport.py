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
