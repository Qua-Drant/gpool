"""Tests for the optional local prompt filter plugin switch (GPOOL_PROMPT_FILTER)."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.openai_api as openai_api
import app.prompt_filter as prompt_filter
import app.translation as translation

APPDATA = "\\".join(["C:", "Users", "demo", "AppData"])
MESSAGES = [
    {
        "role": "system",
        "content": (
            "Instructions from: project/AGENTS.md\n# Rules\n- Run tests.\n"
            "<env>\n  Working directory: /work/demo\n  Cache: " + APPDATA + "\\Local\\Temp\\c\n</env>\n"
            "<system-reminder>be brief</system-reminder>\n"
        ),
    },
    {
        "role": "user",
        "content": "[[drop]] Step 1 at " + APPDATA + "\\Roaming\\tool\\x\n"
        "<system-reminder>note " + APPDATA + "\\Local\\y</system-reminder>",
    },
    {
        "role": "assistant",
        "content": "Done 1",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"cmd": "ls"}'}}],
    },
    {"role": "tool", "tool_call_id": "c1", "content": "[[drop]] ok"},
    {"role": "user", "content": "[[drop]] Step 2"},
]
TITLE_MESSAGES = [
    {"role": "system", "content": "You name conversations so the user can find them later."},
    {"role": "user", "content": "Reply with only the title.\n<message>[[drop]] Refactor gateway logging!</message>"},
]

# Captured from the baseline release before the plugin switch existed; must stay byte-identical when disabled.
BASELINE = {
    "prompt": (
        "[Workspace Context]\n[Environment]\nWorking directory: /work/demo\n  Cache: <workspace-local>\\Temp\\c\n\n"
        "Instructions from: project/AGENTS.md\n# Rules\n- Run tests.\n\n[Note] be brief\n\n"
        "[User]\n[[drop]] Step 1 at " + APPDATA + "\\Roaming\\tool\\x\n"
        "[Context Note]\nnote <workspace-local>\\y\n[/Context Note]\n\n"
        '[Assistant]\nDone 1\n[completed tool call: bash({"cmd": "ls"})]\n\n'
        "[Tool Output]\n(c1)\n[[drop]] ok\n\n[User]\n[[drop]] Step 2"
    ),
    "minimal_prompt": (
        "[Workspace Environment]\nWorking directory: /work/demo\n  Cache: <workspace-local>\\Temp\\c\n\n"
        "[User]\n[[drop]] Step 1 at " + APPDATA + "\\Roaming\\tool\\x\n\n"
        '[Assistant]\nDone 1\n[completed tool call: bash({"cmd": "ls"})]\n\n'
        "[Tool Output]\n(c1)\n[[drop]] ok\n\n[User]\n[[drop]] Step 2"
    ),
    "delta_prompt": "[Tool Output] (c1)\n[[drop]] ok\n\n[User]\n[[drop]] Step 2",
    "prefix_key": "30be88ea8548005e35930043",
    "full_key": "5987c9576645560930b32374",
}

BASELINE_TITLE = "[[drop]] Refactor gateway lo"

PLUGIN_SOURCE = '''
CALLS = []

def mask_text(text):
    CALLS.append(("mask", text))
    return text.replace("Temp", "<tmp>")

def filter_section(section):
    CALLS.append(("section", section))
    return "[Custom Rules]" if "AGENTS.md" in section else None

def filter_message(text, *, role, view):
    CALLS.append(("message", role, view))
    return text.replace("[[drop]] ", "")
'''

RAISING_PLUGIN_SOURCE = '''
def mask_text(text):
    raise RuntimeError("boom")

def filter_section(section):
    raise RuntimeError("boom")

def filter_message(text, *, role, view):
    raise RuntimeError("boom")
'''

WRONG_TYPE_PLUGIN_SOURCE = '''
def mask_text(text):
    return None

def filter_section(section):
    return 42

def filter_message(text, *, role, view):
    return b"bytes"
'''


@pytest.fixture(autouse=True)
def _reset_plugin_state(monkeypatch):
    monkeypatch.delenv(prompt_filter.ENV_VAR, raising=False)
    monkeypatch.setattr(prompt_filter, "_loaded", None)
    monkeypatch.setattr(prompt_filter, "_warned", set())
    monkeypatch.setattr(prompt_filter, "_pending", [])


def _bundle_fields() -> dict[str, str]:
    bundle = translation.messages_to_prompt(MESSAGES)
    return {key: getattr(bundle, key) for key in BASELINE}


def _write_plugin(tmp_path: Path, source: str) -> Path:
    path = tmp_path / "local_filter.py"
    path.write_text(source, encoding="utf-8")
    return path


def test_disabled_output_is_byte_identical_to_baseline(monkeypatch):
    def _must_not_load(path):
        raise AssertionError("plugin loader must not run when the switch is unset")

    monkeypatch.setattr(prompt_filter, "_load", _must_not_load)
    assert _bundle_fields() == BASELINE
    assert openai_api._try_local_title(TITLE_MESSAGES, tools_active=False) == BASELINE_TITLE

    monkeypatch.setenv(prompt_filter.ENV_VAR, "   ")
    assert _bundle_fields() == BASELINE

    service = SimpleNamespace(last_notice="ready")
    openai_api._surface_filter_warnings(service)
    assert service.last_notice == "ready"


def test_enabled_plugin_hooks_are_called(monkeypatch, tmp_path):
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(_write_plugin(tmp_path, PLUGIN_SOURCE)))
    fields = _bundle_fields()

    assert fields["prompt"].startswith("[Workspace Context]\n[Environment]\nWorking directory: /work/demo\n")
    assert "  Cache: <workspace-local>\\<tmp>\\c" in fields["prompt"]
    assert "[Custom Rules]" in fields["prompt"]
    assert "# Rules" not in fields["prompt"]
    assert "[[drop]]" not in fields["prompt"]
    assert "[[drop]]" not in fields["minimal_prompt"]
    assert fields["delta_prompt"] == "[Tool Output] (c1)\nok\n\n[User]\nStep 2"
    # Cache keys are computed from raw messages and stay stable.
    assert fields["prefix_key"] == BASELINE["prefix_key"]
    assert fields["full_key"] == BASELINE["full_key"]
    assert openai_api._try_local_title(TITLE_MESSAGES, tools_active=False) == "Refactor gateway logging"

    module_calls = prompt_filter._loaded[1]["filter_message"].__globals__["CALLS"]
    views = {(call[1], call[2]) for call in module_calls if call[0] == "message"}
    assert {("user", "full"), ("user", "latest"), ("user", "compact"), ("tool", "full"), ("user", "title")} <= views
    assert any(call[0] == "section" for call in module_calls)
    assert any(call[0] == "mask" for call in module_calls)


@pytest.mark.parametrize("source", [RAISING_PLUGIN_SOURCE, WRONG_TYPE_PLUGIN_SOURCE, "def broken(:\n"])
def test_failing_plugin_passes_through_with_warning(monkeypatch, tmp_path, caplog, source):
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(_write_plugin(tmp_path, source)))
    with caplog.at_level(logging.WARNING, logger="gpool.prompt_filter"):
        assert _bundle_fields() == BASELINE
        assert openai_api._try_local_title(TITLE_MESSAGES, tools_active=False) == BASELINE_TITLE
    warnings = [r for r in caplog.records if r.name == "gpool.prompt_filter"]
    assert warnings
    assert len(warnings) == len({r.getMessage() for r in warnings})

    service = SimpleNamespace(last_notice="ready")
    openai_api._surface_filter_warnings(service)
    assert service.last_notice.endswith(warnings[-1].getMessage())
    assert prompt_filter.drain_warnings() == []


@pytest.mark.parametrize("name", ["missing.py", "not_python.txt"])
def test_missing_or_non_python_plugin_passes_through(monkeypatch, tmp_path, caplog, name):
    target = tmp_path / name
    if name.endswith(".txt"):
        target.write_text(PLUGIN_SOURCE, encoding="utf-8")
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(target))
    with caplog.at_level(logging.WARNING, logger="gpool.prompt_filter"):
        assert _bundle_fields() == BASELINE
    assert sum(r.name == "gpool.prompt_filter" for r in caplog.records) == 1
