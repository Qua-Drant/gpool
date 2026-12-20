"""`-SetupOpenCode` syncs the gemini-web model list from the running gateway's GET /v1/models.

The launcher no longer carries a model list of its own: it reads the live ids from `/v1/models`, adds the ones
the OpenCode config lacks, keeps every existing entry and every other key byte-for-byte in meaning, backs the
previous file up to `<file>.bak` before it writes, and changes nothing when the model list cannot be read.

Every test runs against temporary files and a loopback stand-in for `/v1/models` that returns the gateway's
own response shape (`{"object": "list", "data": [{"id": ...}]}`); failure variants cover the shapes the
gateway never returns but a wrong port or another local service could.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import socket

import pytest

from test_onboarding_step1 import (
    LAUNCHER,
    LIVE_MODEL_IDS,
    SYNTH_TOKEN,
    _ps_quote,
    _run_launcher,
    _run_ps_helpers,
    models_body,
    needs_windows_ps,
    serve_models,
)

RETIRED = ("gemini-4-hydrogen", "gemini-4-hydrogen-deep")
OLD_DEFAULTS = {
    "gemini-4-hydrogen": {"name": "Hydrogen Fast (Web)", "capabilities": {"tools": True},
                          "limit": {"context": 48000, "output": 16384}},
    "gemini-4-hydrogen-deep": {"name": "Hydrogen Deep Think (Web)", "capabilities": {"tools": True},
                               "limit": {"context": 48000, "output": 16384}},
    "gemini-neon": {"name": "Neon (Web)", "capabilities": {"tools": True},
                    "limit": {"context": 48000, "output": 16384}},
    "gemini-carbon": {"name": "Carbon Queued (Web)", "capabilities": {"tools": True},
                      "limit": {"context": 48000, "output": 16384}},
}


def _sample_config() -> dict:
    """A config written by an older gpool, then hand-edited: other providers, extras, non-ASCII and path values."""
    return {
        "$schema": "https://example.invalid/config.json",
        "model": "gemini-web/gemini-4-hydrogen",
        "small_model": "gemini-web/gemini-neon",
        "theme": "custom-theme",
        "说明": "中文备注 ✓ — 保留",
        "instructions": ["~/notes/规则 一.md", "..\\shared\\prompts\\review.md"],
        "plugin": ["plugin-a"],
        "providers": {
            "other": {
                "name": "Other",
                "settings": {"baseURL": "http://127.0.0.1:18081/v1", "apiKey": "other-key"},
                "models": {"m1": {"name": "M1", "limit": {"context": 1000, "output": 10}}},
            },
            "gemini-web": {
                "name": "My Gemini",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": "http://127.0.0.1:18080/v1", "apiKey": "stale-key", "timeout": False,
                             "headerTimeout": False, "chunkTimeout": False, "extraHeader": "kept"},
                "models": {
                    "gemini-4-hydrogen": OLD_DEFAULTS["gemini-4-hydrogen"],
                    "gemini-4-hydrogen-deep": OLD_DEFAULTS["gemini-4-hydrogen-deep"],
                    "gemini-neon": {"name": "Neon (mine)", "limit": {"context": 99000, "output": 2048}, "x-note": "手写"},
                    "my-extra": {"name": "Extra"},
                },
                "x-unknown": [1, {"deep": None}],
            },
        },
        "custom": {"nested": {"flag": True, "list": [1, 2, 3], "empty": [], "path": "C:/tools/bin"}},
    }


def _flatten(obj, prefix=()) -> dict:
    if isinstance(obj, dict) and obj:
        out = {}
        for k, v in obj.items():
            out.update(_flatten(v, prefix + (k,)))
        return out
    return {prefix: obj}


def _changed_paths(before: dict, after: dict) -> set:
    fb, fa = _flatten(before), _flatten(after)
    return {k for k in fb.keys() | fa.keys() if fb.get(k, KeyError) != fa.get(k, KeyError)}


def _sync(tmp_path: Path, oc: Path, port: int):
    return _run_launcher(
        tmp_path, ["-SetupOpenCode", "-Port", str(port)], {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)}
    )


def _write(oc: Path, data: dict) -> bytes:
    oc.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
    oc.write_bytes(raw)
    return raw


def _no_leftovers(oc: Path) -> None:
    assert not Path(str(oc) + ".gpool.tmp").exists()


# ---------------- write, diff, undo ----------------


@needs_windows_ps
def test_sync_adds_only_live_models_keeps_everything_else_and_undoes_byte_for_byte(tmp_path: Path):
    oc = tmp_path / "oc" / "opencode.json"
    original = _sample_config()
    original_bytes = _write(oc, original)

    with serve_models() as server:
        rc, out, err, _ = _sync(tmp_path, oc, server.server_address[1])
        requests = list(server.requests)
    assert rc == 0, out + err
    assert requests == [{"path": "/v1/models", "auth": f"Bearer {SYNTH_TOKEN}"}]
    assert SYNTH_TOKEN not in out + err
    bak = Path(str(oc) + ".bak")
    assert bak.read_bytes() == original_bytes
    _no_leftovers(oc)

    merged = json.loads(oc.read_text(encoding="utf-8"))
    port = server.server_address[1]
    added = [m for m in LIVE_MODEL_IDS if m not in original["providers"]["gemini-web"]["models"]]
    assert added == ["gemini-auto", "gemini-helium", "gemini-carbon"]
    allowed = {("providers", "gemini-web", "settings", "baseURL"), ("providers", "gemini-web", "settings", "apiKey")}
    allowed |= {p for p in _flatten(merged) if p[:3] == ("providers", "gemini-web", "models") and p[3] in added}
    assert _changed_paths(original, merged) <= allowed
    assert _changed_paths(original, merged) >= {("providers", "gemini-web", "settings", "baseURL")}

    # Key order is kept everywhere; new models append in /v1/models order.
    assert list(merged) == list(original)
    gw = merged["providers"]["gemini-web"]
    assert list(gw) == list(original["providers"]["gemini-web"])
    assert list(gw["models"]) == list(original["providers"]["gemini-web"]["models"]) + added
    assert gw["settings"]["baseURL"] == f"http://127.0.0.1:{port}/v1"
    assert gw["settings"]["apiKey"] == SYNTH_TOKEN
    assert gw["models"]["gemini-helium"] == {"name": "Helium (Web)", "capabilities": {"tools": True},
                                             "limit": {"context": 48000, "output": 16384}}
    # Retired and hand-written entries stay untouched and are reported, never removed.
    for name in (*RETIRED, "gemini-neon", "my-extra"):
        assert gw["models"][name] == original["providers"]["gemini-web"]["models"][name]
    assert merged["model"] == "gemini-web/gemini-4-hydrogen"
    for name in (*RETIRED, "my-extra"):
        assert name in out
    assert "gemini-helium" in out

    # Undo: restoring the backup gives the original bytes back.
    shutil.copyfile(bak, oc)
    assert oc.read_bytes() == original_bytes


@needs_windows_ps
def test_repeated_sync_is_idempotent_and_keeps_the_first_backup(tmp_path: Path):
    oc = tmp_path / "oc" / "opencode.json"
    original_bytes = _write(oc, _sample_config())
    with serve_models() as server:
        port = server.server_address[1]
        rc1, out1, err1, _ = _sync(tmp_path, oc, port)
        assert rc1 == 0, out1 + err1
        after_first = oc.read_bytes()
        rc2, out2, err2, _ = _sync(tmp_path, oc, port)
    assert rc2 == 0, out2 + err2
    assert oc.read_bytes() == after_first
    assert Path(str(oc) + ".bak").read_bytes() == original_bytes
    assert "[无变化]" in out2
    _no_leftovers(oc)


@needs_windows_ps
def test_sync_when_no_old_model_is_live_keeps_them_and_undo_restores(tmp_path: Path):
    oc = tmp_path / "oc" / "opencode.json"
    original = {"providers": {"gemini-web": {"models": dict(OLD_DEFAULTS)}}, "model": "gemini-web/gemini-4-hydrogen"}
    original_bytes = _write(oc, original)
    with serve_models(("gemini-auto", "gemini-helium")) as server:
        rc, out, err, _ = _sync(tmp_path, oc, server.server_address[1])
    assert rc == 0, out + err
    gw = json.loads(oc.read_text(encoding="utf-8"))["providers"]["gemini-web"]
    assert list(gw["models"]) == [*OLD_DEFAULTS, "gemini-auto", "gemini-helium"]
    for name, entry in OLD_DEFAULTS.items():
        assert gw["models"][name] == entry
        assert name in out
    bak = Path(str(oc) + ".bak")
    shutil.copyfile(bak, oc)
    assert oc.read_bytes() == original_bytes


@needs_windows_ps
def test_fresh_config_gets_live_models_and_defaults_without_backup(tmp_path: Path):
    oc = tmp_path / "fresh" / "opencode.json"
    with serve_models(("gemini-neon", "gemini-helium")) as server:
        rc, out, err, _ = _sync(tmp_path, oc, server.server_address[1])
    assert rc == 0, out + err
    data = json.loads(oc.read_text(encoding="utf-8"))
    assert data["model"] == "gemini-web/gemini-neon"
    assert data["small_model"] == "gemini-web/gemini-neon"
    assert list(data["providers"]["gemini-web"]["models"]) == ["gemini-neon", "gemini-helium"]
    assert not Path(str(oc) + ".bak").exists()
    _no_leftovers(oc)


@needs_windows_ps
def test_failed_write_leaves_the_file_intact_and_a_retry_succeeds(tmp_path: Path):
    oc = tmp_path / "oc" / "opencode.json"
    original_bytes = _write(oc, _sample_config())
    blocker = Path(str(oc) + ".gpool.tmp")
    blocker.mkdir()
    with serve_models() as server:
        port = server.server_address[1]
        rc, out, err, _ = _sync(tmp_path, oc, port)
        assert rc != 0
        assert oc.read_bytes() == original_bytes
        assert SYNTH_TOKEN not in out + err
        blocker.rmdir()
        rc2, out2, err2, _ = _sync(tmp_path, oc, port)
    assert rc2 == 0, out2 + err2
    assert Path(str(oc) + ".bak").read_bytes() == original_bytes
    assert "gemini-helium" in json.loads(oc.read_text(encoding="utf-8"))["providers"]["gemini-web"]["models"]
    shutil.copyfile(Path(str(oc) + ".bak"), oc)
    assert oc.read_bytes() == original_bytes
    _no_leftovers(oc)


# ---------------- /v1/models failures change nothing ----------------


FAILURES = {
    "unauthorized": dict(status=401, body=b'{"error":{"code":"unauthorized"}}'),
    "unavailable": dict(status=503, body=b'{"error":{"code":"session_missing"}}'),
    "html": dict(content_type="text/html; charset=utf-8", body=b"<html>not the gateway</html>"),
    "plain_text": dict(content_type="text/plain", body=models_body(LIVE_MODEL_IDS)),
    "no_content_type": dict(content_type=None, body=models_body(LIVE_MODEL_IDS)),
    "empty_body": dict(body=b""),
    "malformed": dict(body=b"{not json"),
    "top_level_array": dict(body=b"[1, 2]"),
    "data_not_a_list": dict(body=b'{"object":"list","data":"gemini-neon"}'),
    "empty_list": dict(ids=()),
    "only_invalid_ids": dict(body=json.dumps({"data": [{"id": "gemini-氦"}, {"id": ""}, {"name": "x"}, 7]}).encode()),
}
EXPECTED_TAG = {
    "unauthorized": "[HTTP 401]",
    "unavailable": "[HTTP 503]",
    "html": "[类型不符]",
    "plain_text": "[类型不符]",
    "no_content_type": "[类型不符]",
    "empty_body": "[空正文]",
    "malformed": "[正文畸形]",
    "top_level_array": "[正文畸形]",
    "data_not_a_list": "[正文畸形]",
    "empty_list": "[空列表]",
    "only_invalid_ids": "[空列表]",
}


@needs_windows_ps
@pytest.mark.parametrize("case", sorted(FAILURES))
def test_unusable_models_response_changes_nothing(tmp_path: Path, case: str):
    oc = tmp_path / "oc" / "opencode.json"
    original_bytes = _write(oc, _sample_config())
    kwargs = dict(FAILURES[case])
    ids = kwargs.pop("ids", LIVE_MODEL_IDS)
    with serve_models(ids, **kwargs) as server:
        rc, out, err, _ = _sync(tmp_path, oc, server.server_address[1])
    assert rc != 0
    assert EXPECTED_TAG[case] in out + err
    assert oc.read_bytes() == original_bytes
    assert not Path(str(oc) + ".bak").exists()
    assert SYNTH_TOKEN not in out + err
    _no_leftovers(oc)


@needs_windows_ps
def test_unreachable_gateway_changes_nothing(tmp_path: Path):
    oc = tmp_path / "oc" / "opencode.json"
    original_bytes = _write(oc, _sample_config())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    rc, out, err, _ = _sync(tmp_path, oc, port)
    assert rc != 0
    assert "[无法连接]" in out + err
    assert oc.read_bytes() == original_bytes
    assert not Path(str(oc) + ".bak").exists()
    _no_leftovers(oc)


@needs_windows_ps
def test_sync_failure_combined_with_an_account_action_warns_and_continues(tmp_path: Path):
    pool_root = tmp_path / "pool"
    (pool_root / "scripts").mkdir(parents=True)
    marker = tmp_path / "setup-called.txt"
    # A stub bootstrap stops the launcher right after it moved past -SetupOpenCode (no gateway, no browser).
    (pool_root / "scripts" / "setup.ps1").write_text(
        f"Set-Content -LiteralPath {_ps_quote(marker)} -Value 'called'\r\n"
        "$global:LASTEXITCODE = 7\r\nthrow 'synthetic setup failure'\r\n",
        encoding="utf-8",
    )
    oc = tmp_path / "oc" / "opencode.json"
    original_bytes = _write(oc, _sample_config())
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    rc, out, err, _ = _run_launcher(
        tmp_path, ["-SetupOpenCode", "-Account", "main", "-NoTui", "-Port", str(port)],
        {"GPOOL_TOKEN": SYNTH_TOKEN, "GPOOL_OPENCODE_CONFIG": str(oc)},
    )
    combined = out + err
    assert "[OpenCode] 未同步" in combined and "[无法连接]" in combined
    assert marker.exists(), "the launcher must continue to the account action after a failed sync"
    assert "ExitCode=7" in combined
    assert oc.read_bytes() == original_bytes
    assert not Path(str(oc) + ".bak").exists()
    assert SYNTH_TOKEN not in combined
    assert rc != 0  # from the stub bootstrap, not from the sync


@needs_windows_ps
def test_slow_gateway_times_out(tmp_path: Path):
    with serve_models(delay=3.0) as server:
        body = f"""
try {{ Get-GPoolLiveModelIds -Port {server.server_address[1]} -Token '{SYNTH_TOKEN}' -TimeoutMs 500 | Out-Null; Out-Result 'no-error' }}
catch {{ Out-Result $_.Exception.Message }}
"""
        results, out = _run_ps_helpers(tmp_path, body)
    assert results and results[0].startswith("[超时]"), out
    assert SYNTH_TOKEN not in out


@needs_windows_ps
def test_live_model_ids_keep_order_and_drop_duplicates_and_invalid_ids(tmp_path: Path):
    payload = {"data": [{"id": "gemini-helium"}, {"id": "gemini-auto"}, {"id": "gemini-helium"}, {"id": "bad id"},
                        {"id": "gemini-neon"}]}
    with serve_models(body=json.dumps(payload).encode()) as server:
        body = f"""
$ids = Get-GPoolLiveModelIds -Port {server.server_address[1]} -Token '{SYNTH_TOKEN}'
Out-Result @($ids)
"""
        results, out = _run_ps_helpers(tmp_path, body)
    assert results == [["gemini-helium", "gemini-auto", "gemini-neon"]], out


# ---------------- deterministic recurrence guard ----------------


def _function_text(text: str, name: str) -> str:
    start = text.index(f"function {name}")
    nxt = re.search(r"^function ", text[start + 10:], re.M)
    return text[start:start + 10 + nxt.start()] if nxt else text[start:]


def test_launcher_carries_no_model_list_and_syncs_from_v1_models():
    text = LAUNCHER.read_text(encoding="utf-8-sig")
    model_literals = sorted(set(re.findall(r"gemini-[A-Za-z0-9][A-Za-z0-9._:-]*", text)) - {"gemini-web"})
    assert model_literals == [], f"hardcoded model ids in the launcher: {model_literals}"
    merge = _function_text(text, "Merge-GPoolOpenCodeConfig")
    assert "$ModelIds" in merge
    setup = text[text.index("if ($SetupOpenCode) {"):]
    setup = setup[: setup.index("\nfunction ")]
    assert setup.index("Get-GPoolLiveModelIds") < setup.index("Merge-GPoolOpenCodeConfig")
    fetch = _function_text(text, "Get-GPoolLiveModelIds")
    assert "/v1/models" in fetch and "$req.Proxy = $null" in fetch
    offer = _function_text(text, "Invoke-OpenCodeFirstAccountOffer")
    assert "Merge-GPoolOpenCodeConfig" not in offer, "the pre-gateway offer cannot sync a live model list"


def test_readme_opencode_examples_use_the_live_list():
    for name in ("README.md", "README.zh-CN.md"):
        text = (LAUNCHER.parent / name).read_text(encoding="utf-8")
        assert "gemini-4-hydrogen\": {" not in text, name
        assert "/v1/models" in text, name


@needs_windows_ps
def test_merge_refuses_an_empty_or_invalid_model_list(tmp_path: Path):
    oc = tmp_path / "oc" / "opencode.json"
    original_bytes = _write(oc, _sample_config())
    body = f"""
$r = @()
foreach ($ids in @(@(), @('gemini-氦'), @('ok-model', 'bad id'))) {{
    try {{ Merge-GPoolOpenCodeConfig -Path {_ps_quote(oc)} -Port 18080 -Token '{SYNTH_TOKEN}' -ModelIds $ids | Out-Null; $r += 'written' }}
    catch {{ $r += 'refused' }}
}}
Out-Result $r
"""
    results, out = _run_ps_helpers(tmp_path, body)
    assert results == [["refused", "refused", "refused"]], out
    assert oc.read_bytes() == original_bytes
    assert not Path(str(oc) + ".bak").exists()
