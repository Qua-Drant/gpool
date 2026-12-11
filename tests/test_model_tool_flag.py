"""Field 49 of a StreamGenerate request: the tool flag the web app sends for some model numbers.

The web app sets it to 40 for 4 Neon (model number 3) and 4 Carbon (model number 8). Without it those models
answer with canned "I'm just a language model" or "I seem to be encountering an error" replies.
"""

from __future__ import annotations

from gemini_webapi.constants import build_model_header
from gemini_webapi.types import AvailableModel
import pytest

from test_chat_context_token import service, upstream  # noqa: F401 - pytest fixtures

TOOL_FLAG_INDEX = 49
NEON_TOOL_FLAG = 40


def _model(model_number: int) -> AvailableModel:
    return AvailableModel(
        model_id=f"fixture{model_number:02d}",
        model_name=f"gemini-fixture-{model_number}",
        display_name=f"Fixture {model_number}",
        description="",
        capacity=2,
        model_number=model_number,
    )


async def _sent_inner(svc, **kwargs) -> list:
    async for _ in svc.client.generate_content_stream("hello", temporary=True, **kwargs):
        pass
    return svc_requests(svc)[-1]["inner"]


def svc_requests(svc) -> list[dict]:
    return svc._fixture_upstream.requests


@pytest.fixture()
def svc(upstream, service):  # noqa: F811
    service._fixture_upstream = upstream.upstream
    return service


def test_tool_flag_constants_match_the_web_app():
    from gemini_webapi import constants

    assert constants.TOOL_FLAG_INDEX == TOOL_FLAG_INDEX
    assert constants.MODEL_TOOL_FLAGS == {3: NEON_TOOL_FLAG, 8: NEON_TOOL_FLAG}


@pytest.mark.parametrize("model_number", [3, 8])
async def test_neon_and_carbon_requests_carry_the_tool_flag(svc, model_number: int):
    inner = await _sent_inner(svc, model=_model(model_number))

    assert inner[79] == model_number
    assert inner[TOOL_FLAG_INDEX] == NEON_TOOL_FLAG
    assert inner[45] == 1


@pytest.mark.parametrize("model_number", [1, 6])
async def test_other_models_leave_the_tool_flag_empty(svc, model_number: int):
    inner = await _sent_inner(svc, model=_model(model_number))

    assert inner[79] == model_number
    assert inner[TOOL_FLAG_INDEX] is None


async def test_default_model_leaves_the_tool_flag_empty(svc):
    inner = await _sent_inner(svc)

    assert inner[TOOL_FLAG_INDEX] is None


async def test_dict_model_header_with_neon_number_carries_the_tool_flag(svc):
    model = {"model_name": "gemini-neon-dict", "model_header": build_model_header("fixture03", 2, 3)}

    inner = await _sent_inner(svc, model=model)

    assert inner[TOOL_FLAG_INDEX] == NEON_TOOL_FLAG
