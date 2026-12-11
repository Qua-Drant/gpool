"""Offline regression tests for /a/{scope}/v1 path routing, X-GPool-Account header, and GPOOL_RESERVED_ACCOUNTS."""

from __future__ import annotations

import time
from types import SimpleNamespace

from gemini_webapi.exceptions import APIError, TemporarilyBlockedError
import httpx
import pytest

from app import generation
from app.errors import EXPIRED
from app.gemini_service import GeminiService, SessionState
from app.main import create_app
from app.pool import AccountPool

MODEL_COMMON = "gemini-4-hydrogen"
MODEL_PRO = "gemini-neon"
PRO_MODELS = (MODEL_COMMON, MODEL_PRO)
PLUS_MODELS = (MODEL_COMMON,)


class _FakeChat:
    def __init__(self, cid: str) -> None:
        self.cid = cid
        self.metadata = [cid] + [None] * 8 + [f"ctx-{cid}"]
        self.context_received = True
        self.stream_exit = "complete"


class _ScopedMockClient:
    def __init__(self, alias: str, models: tuple[str, ...], calls: list, *, script: list | None = None) -> None:
        self.alias = alias
        self.calls = calls
        self.script = list(script or [])
        self.access_token = f"tok-{alias}"
        self.cookies = httpx.Cookies()
        self.client = None
        self._models = [
            SimpleNamespace(model_name=m, is_available=True, locked=False, capacity=2 if len(models) > 1 else 4)
            for m in models
        ]

    def list_models(self):
        return list(self._models)

    def resolve_model(self, name: str):
        for m in self._models:
            if m.model_name == name:
                return m
        raise ValueError(f"unknown model {name}")

    def start_chat(self, *, model):
        return _FakeChat(f"{self.alias}-chat")

    async def close(self) -> None:
        return None

    def _next(self, prompt: str, chat):
        self.calls.append((self.alias, prompt, chat.cid if chat is not None else ""))
        if self.script:
            return self.script.pop(0)
        return [f"reply-from-{self.alias}"]

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None):
        step = self._next(prompt, chat)
        if isinstance(step, BaseException):
            raise step
        return SimpleNamespace(text=step[-1], thoughts="", images=[], videos=[], media=[])

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None):
        step = self._next(prompt, chat)
        if isinstance(step, BaseException):
            raise step
        for item in step:
            if isinstance(item, BaseException):
                raise item
            yield SimpleNamespace(text=item, thoughts="", images=[], videos=[], media=[])


def _make_pool(
    specs: list[tuple[str, tuple[str, ...], list | None]],
    *,
    load_balance: bool = True,
    auto_failover: bool = True,
    reserved_accounts: tuple[str, ...] = (),
    idle: tuple[str, ...] = (),
) -> tuple[AccountPool, list, dict[str, _ScopedMockClient]]:
    calls: list = []
    clients: dict[str, _ScopedMockClient] = {}
    pool = AccountPool(
        fixture_port=None,
        load_balance=load_balance,
        auto_failover=auto_failover,
        reserved_accounts=reserved_accounts,
        port=48963,
    )
    now = time.monotonic()
    for idx, (alias, models, script) in enumerate(specs):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        client = _ScopedMockClient(alias, models, calls, script=script)
        clients[alias] = client
        if alias not in idle:
            slot.service.client = client
            slot.service.state = SessionState.ACTIVE
            slot.service.rotate_at = now + 3600.0
            slot.service.last_used_at = now - (len(specs) - idx) * 20.0
            slot.service._detect_tier()
    return pool, calls, clients


def _http_client(service, token: str = "e" * 64):
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963"), headers


@pytest.fixture(autouse=True)
def _clean_chat_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


# ---- 1. Single-account path pinning: isolation, no failover leak, independent of global main ----

@pytest.mark.parametrize("stream", [False, True])
async def test_single_account_path_pins_traffic_and_never_mutates_active_alias(stream: bool):
    pool, calls, _ = _make_pool([
        ("main", PRO_MODELS, None),
        ("alt1", PRO_MODELS, None),
        ("alt2", PLUS_MODELS, None),
    ])
    pool.active_alias = "main"
    http, headers = _http_client(pool)

    async with http:
        for _ in range(3):
            resp = await http.post(
                "/a/alt2/v1/chat/completions",
                headers=headers,
                json={"model": MODEL_COMMON, "stream": stream, "messages": [{"role": "user", "content": "hello"}]},
            )
            assert resp.status_code == 200
            assert "reply-from-alt2" in resp.text

        diag = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert diag["account"] == "alt2"
        assert diag["route_scope"] == "alt2"
        assert diag["route_source"] == "path"

    assert [c[0] for c in calls] == ["alt2", "alt2", "alt2"]
    assert pool.active_alias == "main"
    last_log = list(pool.event_log)[-1]
    assert last_log["path"] == "/v1/chat/completions"
    assert "[alt2]" in last_log["note"]


async def test_single_account_path_does_not_failover_and_survives_global_main_expired():
    pool, calls, _ = _make_pool([
        ("main", PRO_MODELS, None),
        ("alt2", PLUS_MODELS, [TemporarilyBlockedError("429")]),
    ])
    # Expire global main slot completely.
    main_slot = pool.get_slot("main")
    main_slot.service.state = SessionState.TRIPPED
    main_slot.service.error = EXPIRED
    pool.active_alias = "main"

    http, headers = _http_client(pool)
    async with http:
        # /a/alt2/v1/models still works even while main is EXPIRED!
        m_resp = await http.get("/a/alt2/v1/models", headers=headers)
        assert m_resp.status_code == 200
        assert [m["id"] for m in m_resp.json()["data"]] == [MODEL_COMMON]

        # /a/alt2/v1/chat/completions hits alt2 (429), does NOT failover to main!
        c_resp = await http.post(
            "/a/alt2/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert c_resp.status_code == 429
    assert [c[0] for c in calls] == ["alt2"]
    assert pool.active_alias == "main"
    assert pool.failover_count == 0


async def test_single_account_path_lazily_activates_idle_slot(monkeypatch):
    pool, calls, clients = _make_pool(
        [("main", PRO_MODELS, None), ("alt2", PLUS_MODELS, None)],
        idle=("alt2",),
    )

    async def fake_ensure_active(alias: str, *, quiet: bool = False) -> str:
        slot = pool.get_slot(alias)
        slot.service.client = clients[alias]
        slot.service.state = SessionState.ACTIVE
        slot.service.rotate_at = time.monotonic() + 3600.0
        slot.service._detect_tier()
        return "active"

    monkeypatch.setattr(pool, "ensure_active", fake_ensure_active)

    http, headers = _http_client(pool)
    async with http:
        resp = await http.post(
            "/a/alt2/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "wake"}]},
        )
        assert resp.status_code == 200
        assert "reply-from-alt2" in resp.text
    assert [c[0] for c in calls] == ["alt2"]
    assert pool.active_alias == "main"


# ---- 2. Sub-pool routing (comma and %2C), model union, and scoped failover ----

@pytest.mark.parametrize("scope_segment", ["alt1,alt2", "alt1%2Calt2"])
async def test_subpool_balances_and_fails_over_strictly_inside_scope(scope_segment: str):
    pool, calls, _ = _make_pool([
        ("main", PRO_MODELS, None),
        ("alt1", PRO_MODELS, [APIError("503", status_code=503)]),
        ("alt2", PLUS_MODELS, None),
    ])
    pool.active_alias = "main"
    http, headers = _http_client(pool)

    async with http:
        # /models returns ordered deduplicated union of alt1 (PRO) + alt2 (PLUS)
        m_resp = await http.get(f"/a/{scope_segment}/v1/models", headers=headers)
        assert m_resp.status_code == 200
        assert [m["id"] for m in m_resp.json()["data"]] == [MODEL_COMMON, MODEL_PRO]

        # alt1 hits 503 -> fails over to alt2 inside sub-pool, never touches main
        pool.get_slot("alt1").service.last_used_at = 1.0
        pool.get_slot("alt2").service.last_used_at = 100.0
        resp = await http.post(
            f"/a/{scope_segment}/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "reply-from-alt2"

    assert [c[0] for c in calls] == ["alt1", "alt2"]
    assert "main" not in [c[0] for c in calls]
    assert pool.active_alias == "main"


# ---- 3. Multi-turn _CHAT_CACHE isolation across scopes ----

async def test_chat_cache_never_leaks_across_scopes():
    pool, calls, _ = _make_pool([
        ("main", PRO_MODELS, None),
        ("alt2", PRO_MODELS, None),
    ])
    http, headers = _http_client(pool)
    turn1 = [{"role": "user", "content": "turn one"}]
    turn2 = [
        {"role": "user", "content": "turn one"},
        {"role": "assistant", "content": "reply-from-main"},
        {"role": "user", "content": "turn two"},
    ]

    async with http:
        r1 = await http.post(
            "/a/main/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": turn1},
        )
        assert r1.status_code == 200
        assert any(alias == "main" for alias, _, _ in generation._CHAT_CACHE.keys())

        # Same prefix sent via /a/alt2/v1 must NEVER route to main or reuse main's cached chat!
        r2 = await http.post(
            "/a/alt2/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": turn2},
        )
        assert r2.status_code == 200
        assert r2.json()["choices"][0]["message"]["content"] == "reply-from-alt2"
        diag = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert diag["account"] == "alt2"
        assert diag["cache_hit"] is False

    assert [c[0] for c in calls] == ["main", "alt2"]


# ---- 4. Header X-GPool-Account, conflict rejection, auth-first, fail-closed validation ----

async def test_header_binding_conflict_and_fail_closed_validation():
    pool, calls, _ = _make_pool([
        ("main", PRO_MODELS, None),
        ("alt2", PLUS_MODELS, None),
    ])
    http, headers = _http_client(pool)
    body = {"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]}

    async with http:
        # Header alone binds alt2 cleanly.
        r_hdr = await http.post(
            "/v1/chat/completions",
            headers={**headers, "X-GPool-Account": "alt2"},
            json=body,
        )
        assert r_hdr.status_code == 200
        assert r_hdr.json()["choices"][0]["message"]["content"] == "reply-from-alt2"
        diag = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert diag["route_scope"] == "alt2"
        assert diag["route_source"] == "header"

        # Matching path + header allowed.
        r_same = await http.post(
            "/a/alt2/v1/chat/completions",
            headers={**headers, "X-GPool-Account": "alt2"},
            json=body,
        )
        assert r_same.status_code == 200

        # Conflicting path + header -> 400 conflicting_account_scope.
        r_conf = await http.post(
            "/a/alt2/v1/chat/completions",
            headers={**headers, "X-GPool-Account": "main"},
            json=body,
        )
        assert r_conf.status_code == 400
        assert r_conf.json()["error"]["code"] == "conflicting_account_scope"

        # Unknown alias -> 404 unknown_account_scope (never falls back to default pool).
        r_unk = await http.post("/a/ghost/v1/chat/completions", headers=headers, json=body)
        assert r_unk.status_code == 404
        assert r_unk.json()["error"]["code"] == "unknown_account_scope"

        # Invalid path scope syntax -> 400 invalid_account_scope.
        for bad in ("alt2,,main", "alt2%20bad", "bad$char", "a" * 129, ",".join(f"a{i}" for i in range(17))):
            r_bad = await http.get(f"/a/{bad}/v1/models", headers=headers)
            assert r_bad.status_code == 400
            assert r_bad.json()["error"]["code"] == "invalid_account_scope"

        # Traversal / slash in header -> 400 invalid_account_scope; encoded slash in path is fail-closed (400/404).
        for bad_hdr in ("..", "bad/slash", "alt2,,main", ""):
            r_bh = await http.get("/v1/models", headers={**headers, "X-GPool-Account": bad_hdr})
            assert r_bh.status_code == 400
            assert r_bh.json()["error"]["code"] == "invalid_account_scope"
        r_slash = await http.get("/a/bad%2Fslash/v1/models", headers=headers)
        assert r_slash.status_code in (400, 404)

        # Duplicate X-GPool-Account headers -> 400 invalid_account_scope.
        r_dup = await http.get(
            "/v1/models",
            headers=[
                ("Host", "127.0.0.1:48963"),
                ("Authorization", headers["Authorization"]),
                ("X-GPool-Account", "alt2"),
                ("X-GPool-Account", "main"),
            ],
        )
        assert r_dup.status_code == 400
        assert r_dup.json()["error"]["code"] == "invalid_account_scope"

        # Auth runs BEFORE scope validation -> unauthenticated / wrong Host cannot enumerate aliases!
        r_unauth = await http.get("/a/ghost/v1/models", headers={"Host": "127.0.0.1:48963"})
        assert r_unauth.status_code == 401
        r_badhost = await http.get(
            "/a/ghost/v1/models",
            headers={"Host": "localhost:48963", "Authorization": headers["Authorization"]},
        )
        assert r_badhost.status_code == 403

    assert [c[0] for c in calls] == ["alt2", "alt2"]


async def test_single_gemini_service_scope_validation():
    calls: list = []
    svc = GeminiService(None, alias="solo")
    svc.client = _ScopedMockClient("solo", PRO_MODELS, calls)
    svc.state = SessionState.ACTIVE
    svc.rotate_at = time.monotonic() + 3600.0

    http, headers = _http_client(svc)
    async with http:
        ok = await http.get("/a/solo/v1/models", headers=headers)
        assert ok.status_code == 200
        miss = await http.get("/a/other/v1/models", headers=headers)
        assert miss.status_code == 404
        assert miss.json()["error"]["code"] == "unknown_account_scope"


# ---- 5. GPOOL_RESERVED_ACCOUNTS bidirectional isolation & all-reserved fallback ----

async def test_reserved_accounts_excluded_from_default_pool_but_reachable_explicitly():
    pool, calls, _ = _make_pool(
        [
            ("main", PLUS_MODELS, [TemporarilyBlockedError("429")]),
            ("alt1", PLUS_MODELS, None),
            ("alt2", PRO_MODELS, None),
        ],
        reserved_accounts=("alt2",),
    )
    pool.active_alias = "main"
    http, headers = _http_client(pool)

    async with http:
        # Default /v1/models excludes alt2-only MODEL_PRO.
        m_def = await http.get("/v1/models", headers=headers)
        assert m_def.status_code == 200
        assert [m["id"] for m in m_def.json()["data"]] == [MODEL_COMMON]

        # Explicit /a/alt2/v1/models returns alt2's PRO models.
        m_alt2 = await http.get("/a/alt2/v1/models", headers=headers)
        assert m_alt2.status_code == 200
        assert [m["id"] for m in m_alt2.json()["data"]] == [MODEL_COMMON, MODEL_PRO]

        # Default /v1/chat/completions skips reserved alt2 even when alt2 is least recently used & during failover!
        pool.get_slot("alt2").service.last_used_at = 0.0
        pool.get_slot("main").service.last_used_at = 10.0
        pool.get_slot("alt1").service.last_used_at = 20.0
        r_def = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_def.status_code == 200
        assert r_def.json()["choices"][0]["message"]["content"] == "reply-from-alt1"

        # Explicit /a/alt2/v1/chat/completions reaches alt2 directly.
        r_alt2 = await http.post(
            "/a/alt2/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_PRO, "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_alt2.status_code == 200
        assert r_alt2.json()["choices"][0]["message"]["content"] == "reply-from-alt2"

    assert [c[0] for c in calls] == ["main", "alt1", "alt2"]
    snap = pool.snapshot(include_model_fields=False)
    assert snap["reserved_accounts"] == ["alt2"]
    assert {a["alias"]: a["reserved"] for a in snap["accounts"]} == {"main": False, "alt1": False, "alt2": True}


async def test_all_reserved_accounts_warns_and_falls_back_safely():
    pool, calls, _ = _make_pool(
        [("main", PRO_MODELS, None), ("alt2", PLUS_MODELS, None)],
        reserved_accounts=("main", "alt2"),
    )
    assert pool.validate_reserved_accounts() is False
    assert "GPOOL_RESERVED_ACCOUNTS" in pool.last_notice

    http, headers = _http_client(pool)
    async with http:
        resp = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert resp.status_code == 200
    assert len(calls) == 1


# ---- 6. Local title fast-path on scoped route ----

async def test_local_title_fastpath_on_scoped_route_attributes_to_scope():
    pool, calls, _ = _make_pool([("main", PRO_MODELS, None), ("alt2", PLUS_MODELS, None)])
    pool.active_alias = "main"
    http, headers = _http_client(pool)

    async with http:
        resp = await http.post(
            "/a/alt2/v1/chat/completions",
            headers=headers,
            json={
                "model": MODEL_COMMON,
                "stream": False,
                "messages": [
                    {"role": "system", "content": "You name conversations so the user can find them later."},
                    {"role": "user", "content": "Reply with only the title.\n<message>Refactor queue scheduler</message>"},
                ],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "Refactor queue scheduler"
        diag = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert diag["status"] == "local_title"
        assert diag["account"] == "alt2"
        assert diag["route_scope"] == "alt2"
    assert calls == []
    assert pool.active_alias == "main"


# ---- 7. S3: activate_initial prefers non-reserved slots; unscoped _CHAT_CACHE skips reserved ----

async def test_s3_activate_initial_failover_prefers_non_reserved_over_reserved(monkeypatch):
    pool = AccountPool(auto_failover=True, reserved_accounts=("alt2",))
    pool.add_slot("main", "ps1", "ts1", {})
    pool.add_slot("alt2", "ps2", "ts2", {})
    pool.add_slot("alt1", "ps3", "ts3", {})

    attempted: list[str] = []

    async def fake_ensure_active(alias: str, *, quiet: bool = False) -> str:
        attempted.append(alias)
        if alias == "main":
            return "session_expired"
        slot = pool.get_slot(alias)
        slot.service.state = SessionState.ACTIVE
        return "active"

    monkeypatch.setattr(pool, "ensure_active", fake_ensure_active)

    status = await pool.activate_initial("main")
    assert status == "active"
    assert pool.active_alias == "alt1"
    assert attempted == ["main", "alt1"]


async def test_s3_unscoped_chat_cache_lookup_skips_reserved_account():
    pool, calls, _ = _make_pool(
        [
            ("main", PRO_MODELS, None),
            ("alt1", PRO_MODELS, None),
            ("alt2", PRO_MODELS, None),
        ],
        reserved_accounts=("alt2",),
    )
    pool.get_slot("main").service.last_used_at = 1.0
    pool.get_slot("alt1").service.last_used_at = 100.0
    http, headers = _http_client(pool)
    turn1 = [{"role": "user", "content": "same prefix turn 1"}]
    turn2 = [
        {"role": "user", "content": "same prefix turn 1"},
        {"role": "assistant", "content": "reply-from-main"},
        {"role": "user", "content": "follow-up turn 2"},
    ]

    async with http:
        # Turn 1 routes to main (LRU), populates _CHAT_CACHE for main.
        r1 = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": turn1},
        )
        assert r1.status_code == 200
        # Make alt1 least recently used so plain LRU would miss main's cache if sticky is shadowed by reserved alt2.
        pool.get_slot("alt1").service.last_used_at = 0.0
        pool.get_slot("main").service.last_used_at = 200.0
        main_key = next(k for k in generation._CHAT_CACHE.keys() if k[0] == "main")
        generation._CHAT_CACHE[("alt2", main_key[1], main_key[2])] = _FakeChat("reserved-shadow")
        generation._CHAT_CACHE.move_to_end(("alt2", main_key[1], main_key[2]))

        # Unscoped lookup must skip reserved alt2, find main's sticky entry, and hit main's cache!
        r2 = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL_COMMON, "stream": False, "messages": turn2},
        )
        assert r2.status_code == 200
        diag = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
        assert diag["account"] == "main"
        assert diag["cache_hit"] is True

