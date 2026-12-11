"""Model-aware account routing and plan detection.

Accounts on different plans discover different model lists. Routing must skip an account that cannot serve the
requested model instead of sending it there and answering 400, and an account's plan label must follow its latest
signals rather than keep an old value.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import httpx
import pytest

from app.errors import UpstreamError
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, run_generation, stream_generation
from app.pool import AccountPool
from app.tools import ToolChoice
from app.translation import PromptBundle

PRO_MODELS = ("gemini-4-hydrogen", "gemini-neon", "gemini-carbon")
PLUS_MODELS = ("gemini-4-hydrogen",)
CAPACITY = {"PRO": 2, "PLUS": 4, "PLUS_LISTED": 4}
# A plan whose list names models its model policy only offers as an upgrade.
LOCKED_ON_LISTED = ("gemini-neon", "gemini-carbon")


class RegistryClient:
    """Fake account client: it serves only the models its plan discovered."""

    def __init__(
        self, alias: str, models: tuple[str, ...], capacity: int, calls: list, locked: tuple[str, ...] = ()
    ) -> None:
        self.alias = alias
        self.models = [
            SimpleNamespace(model_name=m, is_available=m not in locked, locked=m in locked, capacity=capacity,
                            model_number=i + 1, row_flags={"7": False}, policy_flags={"locked": m in locked})
            for i, m in enumerate(models)
        ]
        self.calls = calls
        self.access_token = f"fake-token-{alias}"
        self.cookies = httpx.Cookies()
        self.client = None  # no live transport

    def list_models(self):
        return list(self.models)

    def resolve_model(self, name: str):
        for m in self.models:
            if m.model_name == name:
                return m
        raise ValueError(f"unknown model {name}")

    async def close(self) -> None:
        return None

    async def generate_content(self, prompt, *, model, temporary, extended_thinking):
        self.calls.append(self.alias)
        return SimpleNamespace(text=f"from {self.alias}", thoughts="", images=[], videos=[], media=[])

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking):
        self.calls.append(self.alias)
        yield SimpleNamespace(text=f"from {self.alias}", thoughts="", images=[], videos=[], media=[])


def _activate(service: GeminiService, client: RegistryClient, last_used: float) -> None:
    service.client = client
    service.state = SessionState.ACTIVE
    service.rotate_at = time.monotonic() + 3600
    service.last_used_at = last_used
    service._detect_tier()


def _pool(
    plans: dict[str, str],
    *,
    load_balance: bool = True,
    idle: tuple[str, ...] = (),
    reserved_accounts: tuple[str, ...] = (),
) -> tuple[AccountPool, list]:
    """Accounts in order; the last one is least recently used, so plain LRU routing would pick it first."""
    calls: list = []
    pool = AccountPool(
        fixture_port=None,
        auto_failover=True,
        load_balance=load_balance,
        reserved_accounts=reserved_accounts,
    )
    now = time.monotonic()
    for offset, (alias, plan) in enumerate(plans.items()):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        models = PLUS_MODELS if plan == "PLUS" else PRO_MODELS
        client = RegistryClient(alias, models, CAPACITY[plan], calls, LOCKED_ON_LISTED if plan == "PLUS_LISTED" else ())
        slot.client_for_wake = client
        if alias not in idle:
            _activate(slot.service, client, now - 20.0 * offset)
    return pool, calls


def _bundle() -> PromptBundle:
    return PromptBundle(prompt="FULL PROMPT")


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice())


async def _pick_via_acquire(pool: AccountPool, **kwargs) -> str:
    lease = await pool.acquire_slot(**kwargs)
    try:
        return lease.alias
    finally:
        pool.release_slot(lease)


# ---- routing (via acquire_slot / release_slot) ----

async def test_load_balance_skips_an_account_without_the_model():
    pool, _ = _pool({"main": "PRO", "alt1": "PRO", "alt2": "PLUS"})

    assert await _pick_via_acquire(pool, model="gemini-neon") == "alt1"
    # A model the PLUS account has still goes to it as the least recently used one.
    assert await _pick_via_acquire(pool, model="gemini-4-hydrogen") == "alt2"
    assert all(s.reserved_generations == 0 for s in pool.slots)


async def test_sticky_owner_without_the_model_is_skipped():
    pool, _ = _pool({"main": "PRO", "alt2": "PLUS"})

    assert await _pick_via_acquire(pool, sticky_alias="alt2", model="gemini-neon") == "main"
    assert all(s.reserved_generations == 0 for s in pool.slots)


async def test_fixed_mode_moves_off_an_active_account_without_the_model():
    pool, _ = _pool({"main": "PRO", "alt2": "PLUS"}, load_balance=False)
    pool.active_alias = "alt2"

    assert await _pick_via_acquire(pool, model="gemini-neon") == "main"
    assert await _pick_via_acquire(pool, model="gemini-4-hydrogen") == "alt2"
    assert all(s.reserved_generations == 0 for s in pool.slots)


async def test_idle_standby_is_woken_when_no_active_account_has_the_model(monkeypatch):
    pool, _ = _pool({"alt2": "PLUS", "main": "PRO"}, idle=("main",))

    async def fake_ensure_active(alias: str) -> str:
        slot = pool.get_slot(alias)
        _activate(slot.service, slot.client_for_wake, 0.0)
        return "active"

    monkeypatch.setattr(pool, "ensure_active", fake_ensure_active)

    assert await _pick_via_acquire(pool, model="gemini-neon") == "main"
    assert all(s.reserved_generations == 0 for s in pool.slots)


async def test_acquire_slot_respects_reserved_accounts_scope_and_stagger_wake(monkeypatch):
    pool, _ = _pool(
        {"main": "PRO", "alt1": "PRO", "alt2": "PRO"},
        idle=("alt1",),
        reserved_accounts=("alt2",),
    )
    # Mark main as used within the 10s anti-burst stagger window so acquire_slot wakes idle alt1.
    pool.get_slot("main").service.last_used_at = time.monotonic() - 1.0
    pool.get_slot("alt2").service.last_used_at = 0.0
    woken: list[str] = []

    async def fake_ensure_active(alias: str) -> str:
        woken.append(alias)
        slot = pool.get_slot(alias)
        _activate(slot.service, slot.client_for_wake, 0.0)
        return "active"

    monkeypatch.setattr(pool, "ensure_active", fake_ensure_active)

    # Unscoped acquire skips reserved alt2, wakes idle alt1 for stagger, and picks alt1.
    assert await _pick_via_acquire(pool, model="gemini-neon") == "alt1"
    assert woken == ["alt1"]
    assert pool.active_alias == "alt1"

    # Explicit scope reaches reserved alt2 without mutating global active_alias.
    assert await _pick_via_acquire(pool, model="gemini-neon", allowed_aliases=("alt2",)) == "alt2"
    assert pool.active_alias == "alt1"
    assert all(s.reserved_generations == 0 for s in pool.slots)


async def test_failover_skips_a_candidate_without_the_model():
    pool, _ = _pool({"main": "PRO", "alt2": "PLUS", "alt1": "PRO"})

    assert await pool.try_failover("main", "rate_limited", model="gemini-neon") == "alt1"


@pytest.mark.parametrize("stream", [False, True])
async def test_request_never_reaches_the_account_without_the_model(stream):
    pool, calls = _pool({"main": "PRO", "alt1": "PRO", "alt2": "PLUS"})
    diag: dict = {}

    for _ in range(3):
        if stream:
            async for _result, _final in stream_generation(pool, "gemini-neon", _bundle(), _tools(), [False], diag=diag):
                pass
        else:
            await run_generation(pool, "gemini-neon", _bundle(), _tools(), diag=diag)
        assert diag["model_skipped"] == ["alt2"]

    assert "alt2" not in calls
    assert len(calls) == 3


@pytest.mark.parametrize("stream", [False, True])
async def test_model_no_account_has_still_answers_model_unavailable(stream):
    pool, calls = _pool({"main": "PLUS", "alt2": "PLUS"})

    with pytest.raises(UpstreamError) as info:
        if stream:
            async for _ in stream_generation(pool, "gemini-neon", _bundle(), _tools(), [False], diag={}):
                pass
        else:
            await run_generation(pool, "gemini-neon", _bundle(), _tools(), diag={})

    assert info.value.code == "model_unavailable"
    assert info.value.status_code == 400
    assert calls == []


# ---- plan detection ----

def _service_with(plan: str, usage_tier: dict | None = None) -> GeminiService:
    service = GeminiService(None, alias="acct")
    client = RegistryClient("acct", PRO_MODELS if plan == "PRO" else PLUS_MODELS, CAPACITY[plan], [])
    service.client = client
    service.state = SessionState.ACTIVE
    if usage_tier is not None:
        service.usage_info = {"tier": usage_tier}
    service._detect_tier()
    return service


def test_plan_comes_from_the_model_capacity_without_usage_data():
    service = _service_with("PLUS")

    assert (service.tier_label, service.tier_source, service.tier_capacity) == ("PLUS", "models", 4)


def test_usage_plan_id_wins_when_known():
    service = _service_with("PRO", {"id": 4, "label": "PLUS"})

    assert (service.tier_label, service.tier_source, service.tier_id) == ("PLUS", "usage", 4)


def test_plus_capability_flag_overrides_the_shared_pro_usage_id():
    # Observed live: a Plus account reports usage plan id 2 (PRO) but carries the Plus-only capability flag.
    service = _service_with("PLUS", {"id": 2, "label": "PRO"})

    assert (service.tier_label, service.tier_source, service.tier_id, service.tier_capacity) == ("PLUS", "models", 2, 4)
    assert _service_with("PRO", {"id": 2, "label": "PRO"}).tier_label == "PRO"
    assert _service_with("PLUS", {"id": 3, "label": "ULTRA"}).tier_label == "ULTRA"


def test_old_label_does_not_survive_newer_signals():
    service = _service_with("PLUS")
    service.tier_label = "PRO"  # a label left over from earlier signals
    service.usage_info = {"tier": {"id": 99, "label": None}}  # unknown plan id: the capacity flag decides

    service._detect_tier()

    assert (service.tier_label, service.tier_source, service.tier_id) == ("PLUS", "models", 99)


async def test_reauthorize_drops_the_previous_plan_signals(monkeypatch):
    service = _service_with("PRO", {"id": 2, "label": "PRO"})

    async def refuse(*args, **kwargs):
        raise RuntimeError("no network in tests")

    monkeypatch.setattr("app.gemini_service.GeminiClient.init", refuse)
    await service.authorize("psid", "ts")

    assert service.usage_info == {}
    assert (service.tier_label, service.tier_source, service.tier_id) == ("", "", None)


def test_snapshot_shows_plan_signals_and_models_per_account():
    pool, _ = _pool({"main": "PRO", "alt2": "PLUS"})

    accounts = {a["alias"]: a for a in pool.snapshot()["accounts"]}

    assert accounts["alt2"]["tier"] == "PLUS"
    assert accounts["alt2"]["tier_source"] == "models"
    assert accounts["alt2"]["tier_capacity"] == 4
    assert accounts["alt2"]["models"] == list(PLUS_MODELS)
    assert accounts["main"]["models"] == list(PRO_MODELS)


# ---- listed models the plan only offers as an upgrade ----

@pytest.mark.parametrize("stream", [False, True])
async def test_listed_but_locked_model_is_never_sent_to_that_account(stream):
    # alt2 is least recently used and lists neon, but its model policy only offers neon as an upgrade.
    pool, calls = _pool({"main": "PRO", "alt2": "PLUS_LISTED"})
    diag: dict = {}

    if stream:
        async for _result, _final in stream_generation(pool, "gemini-neon", _bundle(), _tools(), [False], diag=diag):
            pass
    else:
        await run_generation(pool, "gemini-neon", _bundle(), _tools(), diag=diag)

    assert calls == ["main"]
    assert diag["model_skipped"] == ["alt2"]
    assert await _pick_via_acquire(pool, model="gemini-4-hydrogen") == "alt2"


def test_snapshot_lists_only_selectable_models_and_shows_locked_ones():
    pool, _ = _pool({"main": "PRO", "alt2": "PLUS_LISTED"})

    accounts = {a["alias"]: a for a in pool.snapshot()["accounts"]}

    assert accounts["alt2"]["models"] == ["gemini-4-hydrogen"]
    assert accounts["alt2"]["models_locked"] == list(LOCKED_ON_LISTED)
    neon = accounts["alt2"]["model_fields"]["gemini-neon"]
    assert (neon["available"], neon["locked"], neon["policy"]) == (False, True, {"locked": True})
    assert accounts["main"]["models_locked"] == []
    assert accounts["main"]["model_fields"]["gemini-neon"]["available"] is True
