"""Generation error handling, output guard tripping, account failover, and Stage 2A retirement guards.

Migrated from the real-behavior assertions previously in test_stale_chat_fallback.py after retiring
application-layer KV-cache / delta_prompt / stale-chat retry paths.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import httpx
import pytest

from gemini_webapi.exceptions import (
    AuthError,
    ServerVerificationRequired,
    TemporarilyBlockedError,
    TimeoutError as GeminiTimeoutError,
    UsageLimitExceededError,
)
from gemini_webapi.utils import local_transport

from app import generation, local_boundary, main as app_main, pool as pool_mod, tools as tools_mod, translation
from app.errors import FAILED, UpstreamError, detached, error_type_name
from app.gemini_service import GeminiService, SessionState
from app.generation import ToolContext, run_generation, stream_generation
from app.main import create_app
from app.pool import AccountPool
from app.tools import ToolChoice
from app.translation import PromptBundle

MODEL = "gemini-neon"
FAKE_TOKEN = "fake-access-token-for-guard-test"
REFUSAL = "I'm sorry, but I can't fulfill this request."
RETIRED_DIAG_FIELDS = (
    "cache_hit",
    "context_token",
    "delta_wire_chars",
    "delta_fail_s",
    "delta_error_type",
    "delta_error_code",
    "delta_http_status",
)


class TransientUpstreamError(RuntimeError):
    pass


def _output(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts="", images=[], videos=[], media=[])


class FakeClient:
    """Scripted upstream. Each call pops one step: an exception, or a list of chunk texts / exceptions."""

    def __init__(self, script: list, calls: list) -> None:
        self.script = list(script)
        self.calls = calls
        self.access_token = FAKE_TOKEN
        self.cookies = httpx.Cookies()

    def resolve_model(self, name: str):
        return SimpleNamespace(model_name=name, is_available=True)

    def list_models(self):
        return []

    async def close(self) -> None:
        return None

    def _next(self, prompt: str) -> object:
        self.calls.append(prompt)
        return self.script.pop(0)

    async def generate_content(self, prompt, *, model, temporary, extended_thinking):
        assert temporary is True
        step = self._next(prompt)
        if isinstance(step, BaseException):
            raise step
        return _output(step[-1])

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking):
        assert temporary is True
        step = self._next(prompt)
        if isinstance(step, BaseException):
            raise step
        for item in step:
            if isinstance(item, BaseException):
                raise item
            yield _output(item)


def _activate(service: GeminiService, script: list, calls: list) -> FakeClient:
    client = FakeClient(script, calls)
    service.client = client
    service.state = SessionState.ACTIVE
    service.rotate_at = time.monotonic() + 3600
    return client


def _service(script: list) -> tuple[GeminiService, list]:
    calls: list = []
    service = GeminiService(None, alias="main")
    _activate(service, script, calls)
    return service, calls


def _pool(main_script: list, alt_script: list) -> tuple[AccountPool, list]:
    calls: list = []
    pool = AccountPool(fixture_port=None, auto_failover=True, load_balance=False)
    for alias, script in (("main", main_script), ("alt1", alt_script)):
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        client = _activate(slot.service, script, calls)
        client.alias = alias
    return pool, calls


def _bundle() -> PromptBundle:
    return PromptBundle(prompt="FULL PROMPT")


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice())


async def _run(service, *, stream: bool, diag: dict | None = None):
    """Run one client request; return the final text, or raise what the generation raised."""
    diag = {} if diag is None else diag
    if not stream:
        return (await run_generation(service, MODEL, _bundle(), _tools(), diag=diag)).text
    final = None
    async for result, is_final in stream_generation(service, MODEL, _bundle(), _tools(), [False], diag=diag):
        if is_final:
            final = result.text
    return final


# ---- single-attempt error semantics, empty stream, and output-guard session tripping ----


@pytest.mark.parametrize("stream", [False, True])
async def test_full_prompt_generic_failure_is_not_retried_on_same_account(stream):
    service, calls = _service([TransientUpstreamError("boom"), ["never"]])

    with pytest.raises(UpstreamError) as info:
        await _run(service, stream=stream)

    assert info.value.code == "upstream_error"
    assert error_type_name(info.value) == "TransientUpstreamError"
    assert calls == ["FULL PROMPT"]


async def test_stream_failure_after_partial_output_is_not_retried():
    service, calls = _service([["partial", TransientUpstreamError("boom")], ["never"]])
    seen: list = []

    with pytest.raises(UpstreamError):
        async for item in stream_generation(service, MODEL, _bundle(), _tools(), [False], diag={}):
            seen.append(item)

    assert [(r.text, final) for r, final in seen] == [("partial", False)]
    assert calls == ["FULL PROMPT"]


async def test_empty_stream_raises_upstream_error_wrapping_value_error():
    service, calls = _service([[], ["never"]])

    with pytest.raises(UpstreamError) as info:
        await _run(service, stream=True)

    assert info.value.code == "upstream_error"
    assert error_type_name(info.value) == "ValueError"
    assert calls == ["FULL PROMPT"]


@pytest.mark.parametrize("stream", [False, True])
async def test_leaked_credential_trips_session_without_retry(stream):
    service, calls = _service([[f"echo {FAKE_TOKEN}"], ["never"]])

    with pytest.raises(UpstreamError):
        await _run(service, stream=stream)

    assert calls == ["FULL PROMPT"]
    assert service.state is SessionState.TRIPPED


# ---- account-level failures & multi-account failover ----


ACCOUNT_LEVEL_ERRORS = [
    (UsageLimitExceededError("x"), "usage_limit"),
    (TemporarilyBlockedError("x"), "rate_limited"),
    (AuthError("x"), "session_expired"),
    (ServerVerificationRequired("x"), "server_verification_required"),
    (GeminiTimeoutError("x"), "upstream_timeout"),
]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("error", "expected_code"), ACCOUNT_LEVEL_ERRORS, ids=lambda x: type(x).__name__ if isinstance(x, BaseException) else x)
async def test_account_level_error_is_never_retried_on_same_account(stream, error, expected_code):
    service, calls = _service([error, ["never"]])

    with pytest.raises(UpstreamError) as info:
        await _run(service, stream=stream)

    assert info.value.code == expected_code
    assert calls == ["FULL PROMPT"]


@pytest.mark.parametrize("stream", [False, True])
async def test_usage_limit_fails_over_with_a_single_full_prompt(stream):
    pool, calls = _pool([UsageLimitExceededError("x")], [["from alt"]])

    assert await _run(pool, stream=stream) == "from alt"
    assert calls == ["FULL PROMPT", "FULL PROMPT"]
    assert pool.active_alias == "alt1"


@pytest.mark.parametrize("stream", [False, True])
async def test_rate_limit_on_both_accounts_sends_one_request_per_account(stream):
    pool, calls = _pool([TemporarilyBlockedError("x")], [TemporarilyBlockedError("x")])

    with pytest.raises(UpstreamError) as info:
        await _run(pool, stream=stream)

    assert info.value.code == "rate_limited"
    assert calls == ["FULL PROMPT", "FULL PROMPT"]


@pytest.mark.parametrize("stream", [False, True])
async def test_refusal_retry_resends_full_prompt_once(stream):
    service, calls = _service([[REFUSAL], ["fine"]])

    assert await _run(service, stream=stream) == "fine"
    assert calls == ["FULL PROMPT", "FULL PROMPT"]


# ---- diag error_type sanitization & retired field absence ----


def test_error_type_name_reports_class_only():
    try:
        try:
            raise TransientUpstreamError("sensitive detail")
        except Exception:
            raise detached(FAILED) from None
    except UpstreamError as exc:
        name = error_type_name(exc)
    assert name == "TransientUpstreamError"
    assert error_type_name(ValueError("x")) == "ValueError"
    assert error_type_name(detached(FAILED)) == "UpstreamError"


async def test_diag_records_error_type_without_message_and_omits_retired_fields():
    service, _ = _service([TransientUpstreamError("sensitive detail")])
    token = "t" * 32
    app = create_app(token=token, service=service)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963") as http:
        resp = await http.post(
            "/v1/chat/completions",
            headers=headers,
            json={"model": MODEL, "stream": False, "messages": [{"role": "user", "content": "hi there"}]},
        )
        assert resp.status_code == 502
        record = (await http.get("/v1/diag", headers=headers)).json()["recent_requests"][-1]
    assert record["status"] == "upstream_error"
    assert record["error_type"] == "TransientUpstreamError"
    assert "sensitive detail" not in str(record)
    for retired in RETIRED_DIAG_FIELDS:
        assert retired not in record


def test_stage2a_retired_symbols_stay_absent():
    import inspect

    for sym in (
        "_CHAT_CACHE",
        "_CHAT_CACHE_MAX",
        "_store_cached_chat",
        "_lookup_cached_chat",
        "_evict_cached_chat",
        "_find_cached_chat_owner",
        "_has_chat_context",
        "_context_token",
        "_context_received",
        "_note_delta_failure",
        "_effective_cache_aliases",
        "_supports_chat_kwarg",
        "_stale_chat_retryable",
        "_NO_SAME_ACCOUNT_RETRY",
        "_pick_account",
    ):
        assert not hasattr(generation, sym), f"generation.{sym} should be retired"

    for sym in ("_canon_text", "_canon_args", "_turn_digest", "_extract_trailing_delta"):
        assert not hasattr(translation, sym), f"translation.{sym} should be retired"
    bundle = PromptBundle(prompt="hi")
    for attr in ("minimal_prompt", "can_build_minimal", "delta_prompt", "prefix_key", "full_key"):
        assert not hasattr(bundle, attr), f"PromptBundle.{attr} should be retired"
    assert "function" not in translation._ROLE_LABELS

    for sym in ("select_account_for_request", "_wake_standby_for"):
        assert not hasattr(AccountPool, sym), f"AccountPool.{sym} should be retired"
    assert not hasattr(pool_mod, "select_account_for_request")

    assert "read_target" not in inspect.signature(app_main.create_app).parameters
    assert not hasattr(local_boundary, "read_args")
    assert not hasattr(local_boundary, "READ_FIELDS")
    assert not hasattr(tools_mod, "build_tool_instructions")

    for sym in ("_EXTRA_COOKIES", "_EXTRA_COOKIES_VERSION", "set_extra_cookies", "get_extra_cookies", "get_extra_cookies_version"):
        assert not hasattr(local_transport, sym), f"local_transport.{sym} should be retired"
