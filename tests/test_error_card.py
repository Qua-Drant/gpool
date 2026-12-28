"""Gemini error cards: a notice with a retry button in the web app, not a reply.

The vendored client flags them on the candidate; generation treats a flagged reply like a canned refusal whatever
its wording or language, retries it once and records `error_card` in the diagnostics.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from gemini_webapi.client import is_error_card
import pytest

import test_chat_context_token as fixture_server
import test_refusal_and_1211 as scripted
from app import generation, refusal
from app.generation import run_generation, stream_generation
from test_chat_context_token import _drain, service, upstream  # noqa: F401 - pytest fixtures

CARD_LINK = "http://googleusercontent.com/card_content/0"
UNLISTED_NOTICE = "Something went wrong on our side. Please try again."
CARD_PREFIX = "CARD:"


def _card_candidate(notice: str, rcid: str = "rc_card") -> list:
    candidate = [None] * 23
    candidate[0] = rcid
    candidate[1] = [CARD_LINK]
    candidate[8] = [2]
    candidate[22] = [notice]
    return candidate


def test_error_card_needs_the_card_link_and_a_notice():
    assert is_error_card(_card_candidate(UNLISTED_NOTICE)) is True
    plain = _card_candidate(UNLISTED_NOTICE)
    plain[1] = ["A normal answer."]
    assert is_error_card(plain) is False
    without_notice = _card_candidate("")
    assert is_error_card(without_notice) is False
    assert is_error_card(["rc", [CARD_LINK]]) is False
    assert is_error_card(None) is False


async def test_stream_flags_error_card_frames_and_shows_the_notice(upstream, service, monkeypatch):  # noqa: F811
    def card_frame(text: str, cid: str) -> str:
        inner = [None, [cid, "r_" + cid], None, None, [_card_candidate(UNLISTED_NOTICE, "rc_" + cid)]]
        return fixture_server._frame([["wrb.fr", None, json.dumps(inner)]])

    monkeypatch.setattr(fixture_server, "_answer_frame", card_frame)
    outputs = [out async for out in service.client.generate_content_stream("hello", temporary=True)]

    assert outputs[-1].text == UNLISTED_NOTICE
    assert outputs[-1].error_card is True


async def test_stream_leaves_normal_replies_unflagged(upstream, service):  # noqa: F811
    outputs = [out async for out in service.client.generate_content_stream("hello", temporary=True)]

    assert outputs[-1].text == "Answer 1"
    assert outputs[-1].error_card is False


@pytest.fixture()
def card_outputs(monkeypatch):
    """Scripted replies starting with CARD: come back as error cards carrying the rest as their notice."""

    def output(text: str, thoughts: str = "") -> SimpleNamespace:
        card = text.startswith(CARD_PREFIX)
        return SimpleNamespace(
            text=text[len(CARD_PREFIX):] if card else text,
            thoughts=thoughts,
            images=[],
            videos=[],
            media=[],
            error_card=card,
        )

    monkeypatch.setattr(scripted, "_output", output)


@pytest.fixture(autouse=True)
def _clean_caches():
    generation._TOOL_CATALOG_CACHE.clear()
    yield
    generation._TOOL_CATALOG_CACHE.clear()


async def _collect(pool, *, stream: bool, diag: dict, tools=None) -> tuple[str, list[str]]:
    t = tools or scripted._tools()
    if not stream:
        res = await run_generation(pool, scripted.MODEL_PRO, scripted._bundle(), t, diag=diag)
        return res.text, [res.text]
    chunks: list[str] = []
    final = ""
    async for res, is_final in stream_generation(pool, scripted.MODEL_PRO, scripted._bundle(), t, [False], diag=diag):
        chunks.append(res.text)
        if is_final:
            final = res.text
    return final, chunks


def _diag() -> dict:
    return {"refusal_retried": False, "refusal_unresolved": False, "error_card": False}


@pytest.mark.parametrize("stream", [False, True])
async def test_error_card_with_unlisted_notice_is_retried_on_another_account(card_outputs, stream: bool):
    assert refusal._is_refusal(UNLISTED_NOTICE) is False
    pool, calls = scripted._make_pool([
        ("main", [[CARD_PREFIX + UNLISTED_NOTICE], ["never"]], scripted.PRO_MODELS),
        ("alt1", [["answered-on-alt1"]], scripted.PRO_MODELS),
    ])
    diag = _diag()

    text, chunks = await _collect(pool, stream=stream, diag=diag)

    assert text == "answered-on-alt1"
    assert [c[0] for c in calls] == ["main", "alt1"]
    assert diag["error_card"] is True
    assert diag["refusal_retried"] is True
    assert diag["refusal_retry_from"] == "main"
    assert diag["refusal_unresolved"] is False
    assert diag["refusal_rules"] == ["error_card"]
    assert not any(UNLISTED_NOTICE in chunk for chunk in chunks)
    assert pool.get_slot("main").consecutive_upstream_errors == 0


@pytest.mark.parametrize("stream", [False, True])
async def test_error_card_after_thoughts_is_still_retried(card_outputs, stream: bool):
    script = [[("", "Planning the answer."), (CARD_PREFIX + UNLISTED_NOTICE, "Planning the answer.")], ["recovered"]]
    pool, calls = scripted._make_pool([("main", script, scripted.PRO_MODELS)])
    diag = _diag()

    text, chunks = await _collect(pool, stream=stream, diag=diag)

    assert text == "recovered"
    assert len(calls) == 2
    assert diag["error_card"] is True
    assert diag["refusal_retried"] is True
    assert not any(UNLISTED_NOTICE in chunk for chunk in chunks)


@pytest.mark.parametrize("stream", [False, True])
async def test_repeated_error_card_is_marked_unresolved(card_outputs, stream: bool):
    pool, calls = scripted._make_pool([
        ("main", [[CARD_PREFIX + UNLISTED_NOTICE], [CARD_PREFIX + UNLISTED_NOTICE], ["never"]], scripted.PRO_MODELS),
    ])
    diag = _diag()

    text, _ = await _collect(pool, stream=stream, diag=diag)

    assert text == UNLISTED_NOTICE
    assert len(calls) == 2
    assert diag["error_card"] is True
    assert diag["refusal_unresolved"] is True
    assert diag["refusal_rules"] == ["error_card", "error_card"]


@pytest.mark.parametrize("stream", [False, True])
async def test_normal_reply_never_sets_error_card(card_outputs, stream: bool):
    pool, calls = scripted._make_pool([("main", [["plain answer"]], scripted.PRO_MODELS)])
    diag = _diag()

    text, _ = await _collect(pool, stream=stream, diag=diag)

    assert text == "plain answer"
    assert len(calls) == 1
    assert diag["error_card"] is False
    assert diag["refusal_retried"] is False
    assert "refusal_rules" not in diag


def test_diag_samples_and_history_flag_carry_error_card():
    from app import openai_api

    assert "error_card" in openai_api._REFUSAL_SAMPLE_KEYS
    assert openai_api._retry_flags({"error_card": True, "refusal_retried": True, "refusal_retry_from": "main"}) == [
        "错误卡片",
        "拒答重试<-main",
    ]
    assert openai_api._retry_flags({"error_card": False}) == []
