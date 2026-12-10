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

from app import generation
from app.errors import UpstreamError
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, run_generation, stream_generation
from app.pool import AccountPool
from app.tools import ToolChoice
from app.translation import PromptBundle

PRO_MODELS = ("gemini-4-hydrogen", "gemini-neon", "gemini-carbon")
PLUS_MODELS = ("gemini-4-hydrogen",)
CAPACITY = {"PRO": 2, "PLUS": 4, "LISTED": 4}
# A plan whose model list names models it cannot use: the upstream answers those with a canned error reply.
LISTED_CANNED = ("gemini-neon", "gemini-carbon")
CANNED = "I seem to be encountering an error. Can I try something else for you?"


class RegistryClient:
    """Fake account client: it serves only the models its plan discovered."""

    def __init__(
        self, alias: str, models: tuple[str, ...], capacity: int, calls: list, canned: tuple[str, ...] = ()
    ) -> None:
        self.alias = alias
        self.canned = canned
        self.models = [SimpleNamespace(model_name=m, is_available=True, capacity=capacity) for m in models]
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

    def start_chat(self, *, model):
        return SimpleNamespace(cid="", metadata=[])

    async def close(self) -> None:
        return None

    def _reply(self, model) -> str:
        return CANNED if model.model_name in self.canned else f"from {self.alias}"

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, chat=None):
        self.calls.append(self.alias)
        return SimpleNamespace(text=self._reply(model), thoughts="", images=[], videos=[], media=[])

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, chat=None):
        self.calls.append(self.alias)
        text = self._reply(model)
        # Cumulative chunks, as the upstream streams them.
        for end in (len(text) // 2, len(text)):
            yield SimpleNamespace(text=text[:end], thoughts="", images=[], videos=[], media=[])


def _activate(service: GeminiService, client: RegistryClient, last_used: float) -> None:
    service.client = client
    service.state = SessionState.ACTIVE
    service.rotate_at = time.monotonic() + 3600
    service.last_used_at = last_used
    service._detect_tier()


def _pool(plans: dict[str, str], *, load_balance: bool = True, idle: tuple[str, ...] = ()) -> tuple[AccountPool, list]:
    """Accounts in order; the last one is least recently used, so plain LRU routing would pick it first."""
    calls: list = []
    pool = AccountPool(fixture_port=None, auto_failover=True, load_balance=load_balance)
    now = time.monotonic()
    for offset, (alias, plan) in enumerate(plans.items()):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        models = PLUS_MODELS if plan == "PLUS" else PRO_MODELS
        client = RegistryClient(alias, models, CAPACITY[plan], calls, LISTED_CANNED if plan == "LISTED" else ())
        slot.client_for_wake = client
        if alias not in idle:
            _activate(slot.service, client, now - 20.0 * offset)
    return pool, calls


def _bundle() -> PromptBundle:
    return PromptBundle(prompt="FULL PROMPT", minimal_prompt="MINIMAL PROMPT")


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice(), read_target=None)


@pytest.fixture(autouse=True)
def _clean_cache():
    generation._CHAT_CACHE.clear()
    yield
    generation._CHAT_CACHE.clear()


# ---- routing ----

async def test_load_balance_skips_an_account_without_the_model():
    pool, _ = _pool({"main": "PRO", "alt1": "PRO", "alt2": "PLUS"})

    assert await pool.select_account_for_request(model="gemini-neon") == "alt1"
    # A model the PLUS account has still goes to it as the least recently used one.
    assert await pool.select_account_for_request(model="gemini-4-hydrogen") == "alt2"


async def test_sticky_owner_without_the_model_is_skipped():
    pool, _ = _pool({"main": "PRO", "alt2": "PLUS"})

    assert await pool.select_account_for_request(sticky_alias="alt2", model="gemini-neon") == "main"


async def test_fixed_mode_moves_off_an_active_account_without_the_model():
    pool, _ = _pool({"main": "PRO", "alt2": "PLUS"}, load_balance=False)
    pool.active_alias = "alt2"

    assert await pool.select_account_for_request(model="gemini-neon") == "main"
    assert await pool.select_account_for_request(model="gemini-4-hydrogen") == "alt2"


async def test_idle_standby_is_woken_when_no_active_account_has_the_model(monkeypatch):
    pool, _ = _pool({"alt2": "PLUS", "main": "PRO"}, idle=("main",))

    async def fake_ensure_active(alias: str) -> str:
        slot = pool.get_slot(alias)
        _activate(slot.service, slot.client_for_wake, 0.0)
        return "active"

    monkeypatch.setattr(pool, "ensure_active", fake_ensure_active)

    assert await pool.select_account_for_request(model="gemini-neon") == "main"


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
    service.unserved_models = {"gemini-neon"}
    await service.authorize("psid", "ts")

    assert service.unserved_models == set()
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


# ---- listed models the plan cannot use ----

async def _ask(pool, model: str, stream: bool, diag: dict) -> list[str]:
    if stream:
        return [r.text async for r, _final in stream_generation(pool, model, _bundle(), _tools(), [False], diag=diag)]
    return [(await run_generation(pool, model, _bundle(), _tools(), diag=diag)).text]


@pytest.mark.parametrize("stream", [False, True])
async def test_canned_reply_is_answered_by_another_account_and_marks_the_model(stream):
    # alt2 is least recently used, so the first neon request goes there; its upstream lists neon but cannot serve it.
    pool, calls = _pool({"main": "PRO", "alt2": "LISTED"})
    diag: dict = {}

    texts = await _ask(pool, "gemini-neon", stream, diag)

    assert texts[-1] == "from main"
    assert not any("encountering" in t for t in texts)  # the canned reply never reaches the caller
    assert calls == ["alt2", "main"]
    assert (diag["account"], diag["failover_from"], diag["model_unserved"]) == ("main", "alt2", "alt2")

    diag = {}
    await _ask(pool, "gemini-neon", stream, diag)
    assert diag["model_skipped"] == ["alt2"]
    assert calls == ["alt2", "main", "main"]

    accounts = {a["alias"]: a for a in pool.snapshot()["accounts"]}
    assert "gemini-neon" not in accounts["alt2"]["models"]
    assert accounts["alt2"]["models_unserved"] == ["gemini-neon"]
    # Models the account does serve stay routed to it.
    assert pool.get_slot("alt2").service.supports_model("gemini-4-hydrogen") is True


@pytest.mark.parametrize("stream", [False, True])
async def test_canned_reply_on_every_account_marks_nothing(stream):
    # The same stock reply everywhere means the prompt was refused, not that one plan lacks the model.
    pool, calls = _pool({"main": "LISTED", "alt2": "LISTED"})
    diag: dict = {}

    texts = await _ask(pool, "gemini-neon", stream, diag)

    assert texts[-1] == CANNED
    assert calls == ["alt2", "main"]
    assert diag.get("model_unserved", "") == ""
    assert all(not slot.service.unserved_models for slot in pool.slots)


@pytest.mark.parametrize("stream", [False, True])
async def test_single_account_canned_reply_passes_through(stream):
    pool, calls = _pool({"alt2": "LISTED"})

    texts = await _ask(pool, "gemini-neon", stream, {})

    assert texts[-1] == CANNED
    assert calls == ["alt2"]
    assert not pool.get_slot("alt2").service.unserved_models


def test_canned_reply_detection_is_narrow():
    assert generation._is_canned_reply(CANNED)
    assert generation._is_canned_reply("I'm having a hard time fulfilling your request. Can I help with something else?")
    assert not generation._is_canned_reply(CANNED, thoughts="Working through the arithmetic.")
    assert not generation._is_canned_reply(CANNED + " " + "x" * 300)
    assert not generation._is_canned_reply("The answer is 1.15.")
    assert generation._might_become_canned("I seem")
    assert not generation._might_become_canned("I think the answer is 1.15.")
