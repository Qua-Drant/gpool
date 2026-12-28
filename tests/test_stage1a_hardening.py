"""Stage 1A regression tests: startup exit codes, PS1 credential safety, prompt_filter LRU cache, stderr silence without loguru, fence tail, and dead-code guard."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import sys
from types import SimpleNamespace

import pytest

import app.__main__ as main_mod
import app.gemini_service as gemini_service
import app.generation as generation
import app.local_boundary as local_boundary
import app.openai_api as openai_api
import app.prompt_filter as prompt_filter
import app.translation as translation
from app.pool import AccountPool
from app.tools import ParsedToolCall, ToolChoice, ToolSpec
from app.tui.app import _Win32ConsoleReader

REPO_ROOT = Path(__file__).resolve().parent.parent
START_SCRIPT = REPO_ROOT / "Start-GeminiPool.ps1"


# ---- 1. Startup failure exit codes (10 = auth failure, 11 = transient/network/upstream) ----

@pytest.mark.parametrize(
    "status",
    [
        "session_expired",
        "missing_psid",
        "auth_error",
        "session_missing",
        "server_verification_required",
    ],
)
async def test_serve_returns_10_for_auth_failures(monkeypatch, capsys, status: str):
    closed = []

    class _FakePool:
        slots = [object()]

        async def activate_initial(self, preferred: str = "") -> str:
            return status

        async def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(main_mod, "_build_pool_from_payload", lambda port, payload: (_FakePool(), "main"))
    code = await main_mod._serve(48963, {"token": secrets.token_hex(32)}, no_tui=True)
    out = capsys.readouterr().out
    assert code == 10
    assert f"SESSION_STATUS={status}" in out
    assert closed == [True]


@pytest.mark.parametrize(
    "status",
    [
        "upstream_timeout",
        "upstream_error",
        "upstream_overloaded",
        "rate_limited",
        "usage_limit",
        "model_unavailable",
        "closed",
        "unexpected_network_fault",
    ],
)
async def test_serve_returns_11_for_transient_network_and_upstream_failures(monkeypatch, capsys, status: str):
    closed = []

    class _FakePool:
        slots = [object()]

        async def activate_initial(self, preferred: str = "") -> str:
            return status

        async def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(main_mod, "_build_pool_from_payload", lambda port, payload: (_FakePool(), "main"))
    code = await main_mod._serve(48963, {"token": secrets.token_hex(32)}, no_tui=True)
    out = capsys.readouterr().out
    assert code == 11
    assert f"SESSION_STATUS={status}" in out
    assert closed == [True]


async def test_serve_returns_10_when_payload_has_no_psid(capsys):
    code = await main_mod._serve(
        48963,
        {"token": secrets.token_hex(32), "accounts": [{"alias": "main", "cookie": ""}]},
        no_tui=True,
    )
    out = capsys.readouterr().out
    assert code == 10
    assert "SESSION_STATUS=missing_psid" in out


# ---- 2. Deterministic PowerShell AST check for Start-GeminiPool.ps1 ----

def test_start_script_ast_and_non_destructive_exit_code_branches():
    ps_script = r"""
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$Path = $env:GPOOL_TEST_START_SCRIPT
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
$errList = @($errors | ForEach-Object { "$($_.Extent.StartLineNumber): $($_.Message)" })

$ifAsts = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.IfStatementAst] }, $true)
$branch10 = $null
$branch11 = $null
foreach ($ifNode in $ifAsts) {
    foreach ($clause in $ifNode.Clauses) {
        $condText = $clause.Item1.Extent.Text -replace '\s+', ' '
        if ($condText -match '^\$code -eq 10$') { $branch10 = $clause.Item2 }
        if ($condText -match '^\$code -eq 11$') { $branch11 = $clause.Item2 }
    }
}

function Inspect-Block($blk) {
    if ($null -eq $blk) { return $null }
    $cmds = @($blk.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true))
    $names = @($cmds | ForEach-Object { $_.GetCommandName() })
    $removeTargets = @()
    foreach ($c in $cmds) {
        if ($c.GetCommandName() -eq 'Remove-Item') {
            $removeTargets += $c.Extent.Text
        }
    }
    $hasReturn = @($blk.FindAll({ param($n) $n -is [System.Management.Automation.Language.ReturnStatementAst] }, $true)).Count -gt 0
    return @{
        commands = $names
        remove_items = $removeTargets
        has_return = $hasReturn
        text = $blk.Extent.Text
    }
}

@{
    parse_errors = $errList
    branch10 = (Inspect-Block $branch10)
    branch11 = (Inspect-Block $branch11)
} | ConvertTo-Json -Depth 6 -Compress
"""
    env = dict(os.environ)
    env["GPOOL_TEST_START_SCRIPT"] = str(START_SCRIPT)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    info = json.loads(proc.stdout.strip())
    assert info["parse_errors"] == []

    # Exit code 10: must never delete .sec before Acquire-AccountCookie succeeds
    b10 = info["branch10"]
    assert b10 is not None
    assert "Acquire-AccountCookie" in b10["commands"]
    assert "Get-SessionFilePath" not in b10["commands"]
    for rm in b10["remove_items"]:
        assert "$RenewTargetFile" in rm
        assert ".sec" not in rm.lower()
        assert "badfile" not in rm.lower()

    # Exit code 11: transient network/proxy failure -> notify and exit without deleting .sec or launching Chrome
    b11 = info["branch11"]
    assert b11 is not None
    assert "Acquire-AccountCookie" not in b11["commands"]
    assert "Get-SessionFilePath" not in b11["commands"]
    assert b11["has_return"] is True
    for rm in b11["remove_items"]:
        assert "$RenewTargetFile" in rm
        assert ".sec" not in rm.lower()


# ---- 3. prompt_filter.cache_key() & LRU cache restoration when GPOOL_PROMPT_FILTER is enabled ----

@pytest.fixture()
def _clean_prompt_filter_and_caches(monkeypatch):
    monkeypatch.delenv(prompt_filter.ENV_VAR, raising=False)
    monkeypatch.setattr(prompt_filter, "_loaded", None)
    monkeypatch.setattr(prompt_filter, "_resolved_cache", None)
    monkeypatch.setattr(prompt_filter, "_warned", set())
    monkeypatch.setattr(prompt_filter, "_pending", [])
    translation._clean_system_chunk_cached.cache_clear()
    translation._clean_user_text_cached.cache_clear()
    generation._TOOL_CATALOG_CACHE.clear()
    yield
    translation._clean_system_chunk_cached.cache_clear()
    translation._clean_user_text_cached.cache_clear()
    generation._TOOL_CATALOG_CACHE.clear()


def test_prompt_filter_cache_key_disabled_valid_modified_and_fail_open(
    monkeypatch, tmp_path: Path, _clean_prompt_filter_and_caches
):
    assert prompt_filter.cache_key() is None

    monkeypatch.setenv(prompt_filter.ENV_VAR, "   ")
    assert prompt_filter.cache_key() is None

    plugin = tmp_path / "filter_v1.py"
    plugin.write_text("def mask_text(t):\n    return t\n", encoding="utf-8")
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(plugin))

    key1 = prompt_filter.cache_key()
    st1 = os.stat(plugin)
    assert key1 == (os.path.normcase(os.path.realpath(str(plugin))), st1.st_mtime_ns, st1.st_size)

    # Size change invalidates key
    plugin.write_text("def mask_text(t):\n    return t.replace('a', 'b')\n", encoding="utf-8")
    key2 = prompt_filter.cache_key()
    assert key2 is not None and key2 != key1

    # mtime_ns-only change (same size) also invalidates key
    st2 = os.stat(plugin)
    os.utime(plugin, ns=(st2.st_atime_ns, st2.st_mtime_ns + 5_000_000_000))
    key3 = prompt_filter.cache_key()
    assert key3 is not None and key3 != key2 and key3[0] == key2[0] and key3[2] == key2[2]

    # Fail-open on missing file, non-.py file, directory, NUL byte, or stat OSError
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(tmp_path / "does_not_exist.py"))
    assert prompt_filter.cache_key() is None

    txt = tmp_path / "not_py.txt"
    txt.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(txt))
    assert prompt_filter.cache_key() is None

    monkeypatch.setenv(prompt_filter.ENV_VAR, str(tmp_path))
    assert prompt_filter.cache_key() is None

    assert prompt_filter._stat_key(str(plugin) + "\x00bad.py") is None

    monkeypatch.setenv(prompt_filter.ENV_VAR, str(plugin))
    monkeypatch.setattr(os, "stat", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("denied")))
    assert prompt_filter.cache_key() is None


def test_prompt_filter_enables_lru_caching_and_invalidates_on_change(
    monkeypatch, tmp_path: Path, _clean_prompt_filter_and_caches
):
    plugin = tmp_path / "lru_filter.py"
    plugin.write_text(
        "COUNT = {'mask': 0, 'section': 0, 'message': 0}\n"
        "def mask_text(t):\n"
        "    COUNT['mask'] += 1\n"
        "    return t.replace('SECRET_DIR', '<v1>')\n"
        "def filter_section(s):\n"
        "    COUNT['section'] += 1\n"
        "    return '[V1_SEC]' if 'CUSTOM_RULE' in s else None\n"
        "def filter_message(t, *, role, view):\n"
        "    COUNT['message'] += 1\n"
        "    return f'[{role}:{view}:v1] ' + t\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(plugin))

    msgs = [
        {"role": "system", "content": "Instructions from: demo.md\nCUSTOM_RULE\nPath: SECRET_DIR/a"},
        {"role": "user", "content": "History turn <system-reminder>note SECRET_DIR</system-reminder>"},
        {"role": "tool", "tool_call_id": "c1", "content": "tool result"},
        {"role": "user", "content": "Latest turn"},
    ]
    specs = [ToolSpec(name="custom_tool", description="Inspect SECRET_DIR files", parameters={"type": "object"})]
    choice = ToolChoice("auto")

    b1 = translation.messages_to_prompt(msgs)
    cat1 = generation._build_neutral_tool_catalog(specs, choice)
    counts_v1 = dict(prompt_filter._loaded[1]["filter_message"].__globals__["COUNT"])

    # Second identical call must hit all 3 LRU caches (0 additional hook invocations)
    b2 = translation.messages_to_prompt(msgs)
    cat2 = generation._build_neutral_tool_catalog(specs, choice)
    counts_after_hit = dict(prompt_filter._loaded[1]["filter_message"].__globals__["COUNT"])

    assert b2.prompt == b1.prompt
    assert cat2 == cat1
    assert counts_after_hit == counts_v1
    assert translation._clean_system_chunk_cached.cache_info().hits >= 1
    assert translation._clean_user_text_cached.cache_info().hits >= 3
    assert len(generation._TOOL_CATALOG_CACHE) == 1

    # Role & view sensitivity preserved verbatim
    assert "[user:full:v1] History turn" in b1.prompt
    assert "[tool:full:v1] tool result" in b1.prompt
    assert "[user:latest:v1] Latest turn" in b1.prompt
    assert "<v1>" in cat1
    assert "[V1_SEC]" in b1.prompt

    # Byte-identical to uncached implementation
    assert b1.prompt == (
        "[Workspace Context]\n"
        + translation._clean_system_chunk_impl(msgs[0]["content"])
        + "\n\n[User]\n"
        + translation._clean_user_text_no_plugin(
            prompt_filter.filter_message(msgs[1]["content"], role="user", view="full")
        )
        + "\n\n[Tool Output]\n(c1)\n"
        + translation._clean_user_text_no_plugin(
            prompt_filter.filter_message(msgs[2]["content"], role="tool", view="full")
        )
        + "\n\n[User]\n"
        + translation._clean_user_text_no_plugin(
            prompt_filter.filter_message(msgs[3]["content"], role="user", view="latest")
        )
    )
    assert cat1 == generation._build_neutral_tool_catalog_impl(specs, choice)

    # Updating the plugin file invalidates caches and reloads v2 output
    st_before = os.stat(plugin)
    plugin.write_text(
        "def mask_text(t):\n"
        "    return t.replace('SECRET_DIR', '<v2-updated>')\n"
        "def filter_section(s):\n"
        "    return '[V2_SEC]' if 'CUSTOM_RULE' in s else None\n"
        "def filter_message(t, *, role, view):\n"
        "    return f'[{role}:{view}:v2] ' + t\n",
        encoding="utf-8",
    )
    st_after = os.stat(plugin)
    if st_after.st_mtime_ns == st_before.st_mtime_ns:
        os.utime(plugin, ns=(st_after.st_atime_ns, st_before.st_mtime_ns + 2_000_000_000))

    b3 = translation.messages_to_prompt(msgs)
    cat3 = generation._build_neutral_tool_catalog(specs, choice)
    assert "[V2_SEC]" in b3.prompt
    assert "[user:latest:v2] Latest turn" in b3.prompt
    assert "<v2-updated>" in cat3

    # Disabling the plugin returns baseline output without leaking cached plugin output
    monkeypatch.delenv(prompt_filter.ENV_VAR)
    b_off = translation.messages_to_prompt(msgs)
    cat_off = generation._build_neutral_tool_catalog(specs, choice)
    assert "[V2_SEC]" not in b_off.prompt
    assert "[user:latest:v2]" not in b_off.prompt
    assert "SECRET_DIR" in cat_off


def test_prompt_filter_lru_respects_64kb_and_64_entry_caps_and_fail_open(
    monkeypatch, tmp_path: Path, caplog, _clean_prompt_filter_and_caches
):
    plugin = tmp_path / "cap_filter.py"
    plugin.write_text(
        "def mask_text(t): return t\n"
        "def filter_section(s): return None\n"
        "def filter_message(t, *, role, view): return t\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(prompt_filter.ENV_VAR, str(plugin))

    # 64KB cap enforced when plugin is enabled
    big_text = "x" * (translation._MAX_CACHE_TEXT_LEN + 100)
    translation._clean_system_chunk(big_text)
    translation._clean_user_text(big_text, is_latest=True, role="user")
    assert translation._clean_system_chunk_cached.cache_info().currsize == 0
    assert translation._clean_user_text_cached.cache_info().currsize == 0

    # 64-entry cap enforced for all 3 caches
    assert translation._clean_system_chunk_cached.cache_info().maxsize == 64
    assert translation._clean_user_text_cached.cache_info().maxsize == 64
    assert generation._TOOL_CATALOG_CACHE_MAX == 64
    for i in range(70):
        translation._clean_system_chunk(f"Instructions from: f{i}.md\nRule {i}")
        translation._clean_user_text(f"msg {i}", is_latest=False, role="user")
        generation._build_neutral_tool_catalog(
            [ToolSpec(name=f"custom_{i}", description=f"desc {i}")],
            ToolChoice("auto"),
        )
    assert translation._clean_system_chunk_cached.cache_info().currsize == 64
    assert translation._clean_user_text_cached.cache_info().currsize == 64
    assert len(generation._TOOL_CATALOG_CACHE) == 64

    # Fail-open with missing plugin does not collide with disabled None cache bucket
    monkeypatch.delenv(prompt_filter.ENV_VAR)
    translation._clean_system_chunk_cached.cache_clear()
    translation._clean_user_text_cached.cache_clear()
    sample_sys = "Instructions from: failopen.md\nKeep clean."
    base_res = translation._clean_system_chunk(sample_sys)
    assert translation._clean_system_chunk_cached.cache_info().currsize == 1

    monkeypatch.setenv(prompt_filter.ENV_VAR, str(tmp_path / "missing_plugin.py"))
    with caplog.at_level(logging.WARNING, logger="gpool.prompt_filter"):
        res = translation._clean_system_chunk(sample_sys)
    assert res == base_res
    assert sum(r.name == "gpool.prompt_filter" for r in caplog.records) == 1


# ---- 4. stdlib vendor logger & app.__main__ stderr silence (no loguru dependency) ----

def test_app_main_and_vendor_logger_keep_stderr_silent_without_loguru():
    code = (
        "import logging, sys\n"
        "import app.__main__ as main_mod\n"
        "from gemini_webapi.utils.logger import logger as vendor_logger, set_log_level\n"
        "assert 'loguru' not in sys.modules\n"
        "vendor_logger.success('Gemini client initialized successfully.')\n"
        "vendor_logger.warning('background quota log must stay silent by default')\n"
        "vendor_logger.error('default NullHandler must not emit to stderr')\n"
        "set_log_level('DEBUG')\n"
        "sys.argv = ['app', '--port', '80']\n"
        "rc = main_mod.main()\n"
        "assert rc == 2\n"
        "vendor_logger.success('still silent after main() disables stdlib logging')\n"
        "logging.getLogger('gpool.test').warning('stdlib warning must stay silent')\n"
        "assert 'loguru' not in sys.modules\n"
        "print('STDERR_SILENT_OK')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert proc.stderr == ""
    assert "STDERR_SILENT_OK" in proc.stdout


# ---- 5. _partial_fence_tail_len consistency (tool / function keys) + streaming hold ----

@pytest.mark.parametrize(
    "snippet",
    [
        'Intro\n```json\n{"tool"',
        'Intro\n```json\n{"to',
        'Intro\n```json\n{"function"',
        'Intro\n```json\n{"func',
        'Intro\n```json\r\n{\r\n  "tool"',
        'Intro\n```json\n  {"function" ',
        'Intro\n```JSON\n{\n  "tool"',
    ],
)
def test_partial_fence_tail_len_holds_tool_and_function_json_fences(snippet: str):
    expected_tail = len(snippet) - snippet.rfind("```")
    assert openai_api._partial_fence_tail_len(snippet) == expected_tail


@pytest.mark.parametrize(
    "snippet",
    [
        'Intro\n```json\n{"other": 1}',
        "Intro\n```python\nprint(1)",
        'Intro\n```json\n{"name": "ok"}\n```\nDone',
    ],
)
def test_partial_fence_tail_len_does_not_hold_non_tool_fences(snippet: str):
    assert openai_api._partial_fence_tail_len(snippet) == 0


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("```python\nprint(1)\n```\n`", 1),
        ("```python\nprint(1)\n```\n``", 2),
        ("```python\nprint(1)\n```\n  ``", 2),
        ('```json\n{"other": 1}\n```\n`', 1),
        ('```json\n{"other": 1}\n```\n``', 2),
        ("```python\nprint(1)\n```\ninline`", 0),
        ("```python\nprint(1)\n```\n````", 0),
    ],
)
def test_partial_fence_tail_len_falls_through_after_closed_code_block(snippet: str, expected: int):
    assert openai_api._partial_fence_tail_len(snippet) == expected


async def test_streaming_chat_frames_holds_backticks_immediately_after_closed_code_block():
    prefix = "Example:\n```python\nprint(1)\n```\n"
    steps = [
        prefix,
        "`",
        "`",
        "`tool_call\n",
        '{"name": "read", "arguments": {"path": "a.py"}}\n```',
    ]
    acc = ""
    frames = []
    for s in steps:
        acc += s
        frames.append(acc)

    resolved = SimpleNamespace(served_name="gemini-4-hydrogen")
    tools = generation.ToolContext(
        specs=[ToolSpec(name="read", description="read file")],
        choice=ToolChoice("auto"),
    )

    async def _upstream():
        for txt in frames[:-1]:
            yield (generation.GenerationResult(txt, resolved), False)
        yield (
            generation.GenerationResult(
                prefix,
                resolved,
                tool_calls=[ParsedToolCall(name="read", arguments={"path": "a.py"}, call_id="c1")],
            ),
            True,
        )

    visible_parts: list[str] = []
    emitted_calls: list[dict] = []
    finish_reason = None
    diag = {"ttft_s": None, "wire_chars": 100}
    async for raw_frame in openai_api.chat_frames(_upstream(), "gemini-4-hydrogen", [False], tools, diag):
        line = raw_frame.decode("utf-8").strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        obj = json.loads(line[6:])
        choice = obj["choices"][0]
        delta = choice.get("delta") or {}
        if "content" in delta:
            visible_parts.append(delta["content"])
        if "tool_calls" in delta:
            emitted_calls.extend(delta["tool_calls"])
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]

    visible = "".join(visible_parts)
    assert visible == prefix
    assert len(emitted_calls) == 1
    assert emitted_calls[0]["function"]["name"] == "read"
    assert finish_reason == "tool_calls"


@pytest.mark.parametrize("key_name", ["tool", "function"])
async def test_streaming_chat_frames_holds_split_tool_and_function_json_fences(key_name: str):
    acc = ""
    steps = [
        "Checking file.\n",
        "```js",
        f'on\n{{"{key_name[:2]}',
        f'{key_name[2:]}"',
        ': "read", "arguments": {"path": "a.py"}\n}\n```',
    ]
    frames = []
    for s in steps:
        acc += s
        frames.append(acc)

    resolved = SimpleNamespace(served_name="gemini-4-hydrogen")
    tools = generation.ToolContext(
        specs=[ToolSpec(name="read", description="read file")],
        choice=ToolChoice("auto"),
    )

    async def _upstream():
        for txt in frames[:-1]:
            yield (generation.GenerationResult(txt, resolved), False)
        yield (
            generation.GenerationResult(
                "Checking file.",
                resolved,
                tool_calls=[ParsedToolCall(name="read", arguments={"path": "a.py"}, call_id="c1")],
            ),
            True,
        )

    visible_parts: list[str] = []
    emitted_calls: list[dict] = []
    finish_reason = None
    diag = {"ttft_s": None, "wire_chars": 100}
    async for raw_frame in openai_api.chat_frames(_upstream(), "gemini-4-hydrogen", [False], tools, diag):
        line = raw_frame.decode("utf-8").strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        obj = json.loads(line[6:])
        choice = obj["choices"][0]
        delta = choice.get("delta") or {}
        if "content" in delta:
            visible_parts.append(delta["content"])
        if "tool_calls" in delta:
            emitted_calls.extend(delta["tool_calls"])
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]

    visible = "".join(visible_parts)
    assert visible == "Checking file.\n"
    assert "```" not in visible
    assert key_name not in visible
    assert len(emitted_calls) == 1
    assert emitted_calls[0]["function"]["name"] == "read"
    assert finish_reason == "tool_calls"


# ---- 6. Micro dead-code removal guard ----

def test_removed_micro_dead_code_symbols_stay_absent():
    assert not hasattr(openai_api, "_LINE_START_RE")
    assert not hasattr(openai_api, "_FENCE_CANDIDATE_PREFIXES")
    assert not hasattr(local_boundary, "CALL_ID")
    assert not hasattr(gemini_service, "_SECRET_CACHE_EPOCH")
    assert not hasattr(AccountPool(fixture_port=None), "_guard_max_secret_len")
    assert not hasattr(_Win32ConsoleReader(), "_vt_buf")


def test_client_gen_kwargs_sends_no_retired_options():
    async def generate(prompt, **kwargs):
        return None

    stream_diag: dict = {}
    assert generation._client_gen_kwargs(generate, stream_diag) == {"stream_diag": stream_diag}
