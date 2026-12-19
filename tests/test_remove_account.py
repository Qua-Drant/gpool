"""Offline tests for the formal "remove account slot" feature.

Covers the launcher ``-Remove <alias>`` CLI (default full clean, ``-KeepProfile``,
``-Yes``/``-Force``, mutual exclusion, port-online refusal, typed-alias confirmation,
reparse-point refusal including the profile subtree, locked profile handling,
dangling environment references), the dashboard Delete / F8 / settings item 6
triggers, the in-memory ``.remove_target`` hand-off with ``ExitCode=21`` and the
launcher reload loop.

Every PowerShell test runs against temporary directories with synthetic data:
nothing touches the real pool root, ``.sessions``, browsers, ``$PROFILE`` or
OpenCode config, and no real gateway or browser is started. Browser locks are
simulated with an open ``lockfile`` handle and a stubbed ``Stop-GPoolProfileBrowser``;
the online gateway is simulated with a plain loopback listener.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace

import pytest

import app.__main__ as gpool_main
from app.__main__ import _write_remove_target, _write_renew_target
from app.pool import AccountPool
from app.tui import DashboardTUI, Palette, UIState, _ANSI_RE, render_frame, vis_width
from app.tui.app import (
    VK_DELETE,
    VK_DOWN,
    VK_ESCAPE,
    VK_F2,
    VK_F8,
    VK_RETURN,
    VK_SPACE,
)
from app.tui.views import (
    SETTING_ADD_REFRESH,
    SETTING_COPY_CLIENT,
    SETTING_REMOVE_ACCOUNT,
    SETTINGS_COUNT,
    _render_settings_view,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = REPO_ROOT / "Start-GeminiPool.ps1"
GPOOL_CMD = REPO_ROOT / "gpool.cmd"
SYNTH_TOKEN = "0123456789abcdef" * 4
ENV_REF_NAMES = (
    "GPOOL_RESERVED_ACCOUNTS",
    "GPOOL_ACCOUNT_MIN_INTERVAL_S",
    "GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES",
    "GPOOL_IMAGE_ACCOUNT_ORDER",
)
_STRIP_ENV = {
    "GPOOL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "GPOOL_OPENCODE_CONFIG", "GPOOL_TOKEN", "PSMODULEPATH",
    *ENV_REF_NAMES,
}

PS_EXE = shutil.which("powershell.exe") or shutil.which("powershell")
needs_windows_ps = pytest.mark.skipif(os.name != "nt" or not PS_EXE, reason="requires Windows PowerShell 5.1")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _STRIP_ENV}
    if extra:
        env.update(extra)
    return env


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _make_junction(link: Path, target: Path) -> None:
    import _winapi

    target.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))


def _ps_quote(path: Path | str) -> str:
    return "'" + str(path).replace("'", "''") + "'"


# ---------------- synthetic pool fixture + byte-level tree snapshots ----------------

POOL_FILES: dict[str, bytes] = {
    ".sessions/.token.sec": b"synthetic-token-blob-not-dpapi",
    ".sessions/config.json": b'{"port": 18081, "proxy_prompt_dismissed": true, "note": "keep me"}',
    ".sessions/main.sec": b"synthetic-main-sec",
    ".sessions/work.sec": b"synthetic-work-sec",
    ".sessions/other.sec": b"synthetic-other-sec",
    ".sessions/workx.sec": b"synthetic-decoy-sec",
    ".sessions/work.sec.bak-20261201": b"synthetic-work-backup",
    ".sessions/other.sec.bak-20261201": b"synthetic-other-backup",
    ".sessions/.renew_target": b"work\n",
    ".sessions/.remove_target": b"other\n",
    "chrome-profile/Local State": b"{}",
    "chrome-profile/Default/Cookies": b"main-cookies",
    "profiles/work/Local State": b"{}",
    "profiles/work/Default/Cookies": b"work-cookies",
    "profiles/work/Default/Cache/data_0": b"work-cache",
    "profiles/other/Default/Cookies": b"other-cookies",
    "profiles/workx/Default/Cookies": b"decoy-cookies",
}


def _make_pool(root: Path, *, skip: tuple[str, ...] = ()) -> Path:
    for rel, data in POOL_FILES.items():
        if any(rel == s or rel.startswith(s.rstrip("/") + "/") for s in skip):
            continue
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    ro = root / "profiles/work/Default/Cache/data_0"
    if ro.exists():
        os.chmod(ro, stat.S_IREAD)
    return root


def _snapshot(root: Path) -> dict[str, str]:
    """Relative path -> sha256 (files), '<dir>' or '<reparse>' without following links."""
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        keep = []
        for d in dirnames:
            p = base / d
            rel = p.relative_to(root).as_posix()
            if p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction()):
                out[rel] = "<reparse>"
            else:
                out[rel] = "<dir>"
                keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            p = base / f
            rel = p.relative_to(root).as_posix()
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _without(snap: dict[str, str], *prefixes: str) -> dict[str, str]:
    return {k: v for k, v in snap.items() if not any(k == p or k.startswith(p + "/") for p in prefixes)}


# ---------------- PowerShell harnesses ----------------

_PS_PRELUDE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security') -ErrorAction Stop
$src = '__LAUNCHER__'
$tokens = $null; $errs = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($src, [ref]$tokens, [ref]$errs)
if ($errs.Count -ne 0) { throw ('AST errors: ' + $errs.Count) }
$assign = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and $n.Left.Extent.Text -eq '$ReservedDeviceNames' }, $false)
foreach ($a in $assign) { . ([ScriptBlock]::Create($a.Extent.Text)) }
$fns = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
foreach ($fn in $fns) {
    if ($fn.Name -like '*-GPool*' -or $fn.Name -eq 'Get-CleanAlias') { . ([ScriptBlock]::Create($fn.Extent.Text)) }
}
function Out-Result($obj) { Write-Output ('@@RESULT@@' + (ConvertTo-Json -InputObject $obj -Depth 10 -Compress)) }
$script:Answers = New-Object System.Collections.Queue
$script:Prompts = @()
function Set-Answers([string[]] $List) { $script:Answers.Clear(); foreach ($x in $List) { $script:Answers.Enqueue($x) } }
function Read-Host([string] $Prompt) {
    $script:Prompts += $Prompt
    if ($script:Answers.Count -eq 0) { return '' }
    return [string] $script:Answers.Dequeue()
}
function Read-GPoolYesNo([string] $Question) { throw 'Read-GPoolYesNo must never be used for removal confirmation' }
$script:StopCalls = @()
function Stop-GPoolProfileBrowser($Proc, [string] $ProfileDir, [int] $GraceMs = 4000) { $script:StopCalls += $ProfileDir }
"""


def _run_ps(tmp_path: Path, body: str, env_extra: dict[str, str] | None = None):
    driver = tmp_path / f"driver_{uuid.uuid4().hex[:8]}.ps1"
    driver.write_text(_PS_PRELUDE.replace("__LAUNCHER__", str(LAUNCHER)) + body, encoding="utf-8-sig")
    proc = subprocess.run(
        [PS_EXE, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(driver)],
        capture_output=True,
        timeout=120,
        env=_clean_env(env_extra),
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        check=False,
    )
    driver.unlink()
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    assert proc.returncode == 0, f"stdout={out}\nstderr={err}"
    results = [json.loads(ln[len("@@RESULT@@"):]) for ln in out.splitlines() if ln.startswith("@@RESULT@@")]
    return results, out + err


def _run_launcher(pool_root: Path, args: list[str], *, env_extra: dict[str, str] | None = None,
                  stdin_text: str | None = None, non_interactive: bool = True, timeout: int = 120):
    """Run a copy of the launcher inside pool_root with UTF-8 console output; returns (code, output).

    The wrapper mirrors ``powershell -File`` exit semantics (as used by gpool.cmd): ``exit N`` -> N,
    normal completion -> 0, uncaught error -> 1.
    """
    shutil.copy2(LAUNCHER, pool_root / "Start-GeminiPool.ps1")
    arg_text = " ".join(_ps_quote(a) if (a == "" or not a.startswith("-")) else a for a in args)
    command = (
        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); "
        f"& {_ps_quote(pool_root / 'Start-GeminiPool.ps1')} {arg_text}; if ($?) {{ exit 0 }} else {{ exit $LASTEXITCODE }}"
    )
    cmd = [PS_EXE, "-NoProfile"]
    if non_interactive:
        cmd.append("-NonInteractive")
    cmd += ["-ExecutionPolicy", "Bypass", "-Command", command]
    proc = subprocess.run(
        cmd,
        input=(stdin_text.encode("utf-8") if stdin_text is not None else None),
        stdin=(None if stdin_text is not None else subprocess.DEVNULL),
        capture_output=True,
        timeout=timeout,
        env=_clean_env(env_extra),
        cwd=str(pool_root.parent),
        check=False,
    )
    out = proc.stdout.decode("utf-8", errors="replace") + proc.stderr.decode("utf-8", errors="replace")
    (pool_root / "Start-GeminiPool.ps1").unlink()
    return proc.returncode, out


# ======================================================================
# 1. CLI -Remove: default full clean, -KeepProfile, orphans, byte invariants
# ======================================================================


@needs_windows_ps
def test_cli_remove_non_main_full_clean_keeps_every_other_byte(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    before = _snapshot(pool)
    code, out = _run_launcher(pool, ["-Remove", "work", "-Yes", "-Port", str(_free_port())])
    after = _snapshot(pool)

    assert code == 0, out
    assert "[已移除] 槽位 [work]" in out
    # Exactly the slot credentials, its renew target and its isolated profile are gone ...
    assert after == _without(before, ".sessions/work.sec", ".sessions/.renew_target", "profiles/work")
    # ... while token, config, other slots, the decoy prefix slot and manual backups are byte-identical.
    for rel in (".sessions/.token.sec", ".sessions/config.json", ".sessions/main.sec", ".sessions/other.sec",
                ".sessions/workx.sec", ".sessions/work.sec.bak-20261201", ".sessions/.remove_target",
                "profiles/other/Default/Cookies", "profiles/workx/Default/Cookies", "chrome-profile/Default/Cookies"):
        assert after[rel] == before[rel], rel
    assert "work.sec.bak-20261201" in out and "未自动删除" in out
    # Never bootstraps .venv, never starts the gateway, never opens the first-run login.
    assert "初始化" not in out and "启动中" not in out and "账号引导" not in out
    assert not (pool / ".venv").exists()


@needs_windows_ps
def test_cli_remove_main_full_clean_with_force_alias(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    before = _snapshot(pool)
    code, out = _run_launcher(pool, ["-Remove", "main", "-Force", "-Port", str(_free_port())])
    after = _snapshot(pool)

    assert code == 0, out
    assert after == _without(before, ".sessions/main.sec", "chrome-profile")
    assert "chrome-profile" in out


@needs_windows_ps
def test_cli_remove_keep_profile_only_drops_credentials(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    before = _snapshot(pool)
    code, out = _run_launcher(pool, ["-Remove", "work", "-KeepProfile", "-Yes", "-Port", str(_free_port())])
    after = _snapshot(pool)

    assert code == 0, out
    assert after == _without(before, ".sessions/work.sec", ".sessions/.renew_target")
    assert "已按要求保留" in out


@needs_windows_ps
def test_cli_orphan_profile_is_cleaned_idempotently(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool", skip=(".sessions/work.sec",))
    before = _snapshot(pool)

    code, out = _run_launcher(pool, ["-Remove", "work", "-KeepProfile", "-Yes", "-Port", str(_free_port())])
    assert code == 1, out
    assert "去掉 -KeepProfile" in out
    assert _snapshot(pool) == before

    code, out = _run_launcher(pool, ["-Remove", "work", "-Yes", "-Port", str(_free_port())])
    assert code == 0, out
    assert "无凭据文件" in out
    after = _snapshot(pool)
    assert after == _without(before, "profiles/work", ".sessions/.renew_target")

    # Running again finds nothing to remove and changes nothing.
    code, out = _run_launcher(pool, ["-Remove", "work", "-Yes", "-Port", str(_free_port())])
    assert code == 1, out
    assert "不存在" in out
    assert _snapshot(pool) == after


# ======================================================================
# 2. Illegal aliases, mutual exclusion, non-interactive without -Yes
# ======================================================================


@needs_windows_ps
@pytest.mark.parametrize(
    "args",
    [
        ["-Remove", "../work"],
        ["-Remove", "..\\work"],
        ["-Remove", "CON"],
        ["-Remove", "lpt9"],
        ["-Remove", ".work"],
        ["-Remove", "a" * 21],
        ["-Remove", "has space"],
        ["-Remove", ""],
        ["-Remove", "work", "-Add", "alt9"],
        ["-Remove", "work", "-Refresh"],
        ["-Remove", "work", "-ManualCookie"],
        ["-Remove", "work", "-SetupOpenCode"],
        ["-Remove", "work", "-Proxy", "direct"],
        ["-Remove", "work", "-CopyToken"],
        ["-KeepProfile"],
        ["-Yes"],
        ["-Force"],
    ],
)
def test_cli_illegal_alias_and_conflicting_switches_exit_2_with_zero_change(tmp_path: Path, args: list[str]):
    pool = _make_pool(tmp_path / "pool")
    oc = tmp_path / "oc" / "opencode.json"
    before = _snapshot(pool)
    code, out = _run_launcher(pool, [*args, "-Yes"] if args[0] == "-Remove" else args,
                              env_extra={"GPOOL_OPENCODE_CONFIG": str(oc)})
    assert code == 2, out
    assert "参数错误" in out
    assert _snapshot(pool) == before
    assert not oc.exists(), "-SetupOpenCode must not be applied when -Remove is rejected"


@needs_windows_ps
def test_cli_non_interactive_without_yes_refuses(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    before = _snapshot(pool)
    code, out = _run_launcher(pool, ["-Remove", "work", "-Port", str(_free_port())])
    assert code == 2, out
    assert "-Yes" in out and "未做任何改动" in out
    assert _snapshot(pool) == before


@needs_windows_ps
def test_gpool_cmd_passes_remove_switches_through(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    shutil.copy2(GPOOL_CMD, pool / "gpool.cmd")
    shutil.copy2(LAUNCHER, pool / "Start-GeminiPool.ps1")
    before = _snapshot(pool)

    bad = subprocess.run(["cmd.exe", "/d", "/c", str(pool / "gpool.cmd"), "-Remove", "work", "-Add", "x"],
                         capture_output=True, timeout=120, env=_clean_env(), stdin=subprocess.DEVNULL, check=False)
    assert bad.returncode == 2
    assert _snapshot(pool) == before

    ok = subprocess.run(["cmd.exe", "/d", "/c", str(pool / "gpool.cmd"), "-Remove", "work", "-Yes", "-Port", str(_free_port())],
                        capture_output=True, timeout=120, env=_clean_env(), stdin=subprocess.DEVNULL, check=False)
    assert ok.returncode == 0, ok.stdout.decode("gbk", errors="replace")
    assert _snapshot(pool) == _without(before, ".sessions/work.sec", ".sessions/.renew_target", "profiles/work")


# ======================================================================
# 3. Port online -> refuse CLI removal
# ======================================================================


@needs_windows_ps
def test_cli_refuses_while_gateway_port_is_online(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    before = _snapshot(pool)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        port = listener.getsockname()[1]
        code, out = _run_launcher(pool, ["-Remove", "work", "-Yes", "-Port", str(port)])
    assert code == 1, out
    assert f"127.0.0.1:{port}" in out
    assert "Delete / F8" in out and "按 Q 停止网关" in out
    assert _snapshot(pool) == before


# ======================================================================
# 4. Reparse points: parent, target, subtree (never followed, nothing deleted)
# ======================================================================


@needs_windows_ps
@pytest.mark.parametrize("case", ["sessions_dir", "sec_target", "profiles_dir", "profile_dir", "subtree", "main_subtree"])
def test_cli_reparse_points_are_refused_before_any_deletion(tmp_path: Path, case: str):
    pool = _make_pool(tmp_path / "pool")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel.txt").write_bytes(b"must survive")
    alias = "work"
    if case == "sessions_dir":
        real = tmp_path / "real_sessions"
        shutil.move(str(pool / ".sessions"), str(real))
        _make_junction(pool / ".sessions", real)
    elif case == "sec_target":
        (pool / ".sessions" / "work.sec").unlink()
        _make_junction(pool / ".sessions" / "work.sec", outside)
    elif case == "profiles_dir":
        real = tmp_path / "real_profiles"
        shutil.move(str(pool / "profiles"), str(real))
        _make_junction(pool / "profiles", real)
    elif case == "profile_dir":
        os.chmod(pool / "profiles/work/Default/Cache/data_0", stat.S_IWRITE)
        shutil.rmtree(pool / "profiles" / "work")
        _make_junction(pool / "profiles" / "work", outside)
    elif case == "subtree":
        _make_junction(pool / "profiles" / "work" / "Default" / "Linked", outside)
    else:
        alias = "main"
        _make_junction(pool / "chrome-profile" / "Default" / "Linked", outside)
    before = _snapshot(pool)

    code, out = _run_launcher(pool, ["-Remove", alias, "-Yes", "-Port", str(_free_port())])
    assert code == 1, out
    assert "重解析点" in out or "联接" in out
    assert "未做任何改动" in out
    assert _snapshot(pool) == before
    assert (outside / "sentinel.txt").read_bytes() == b"must survive"


@needs_windows_ps
def test_tree_delete_never_follows_a_junction_created_after_planning(tmp_path: Path):
    profile = tmp_path / "profiles" / "work"
    (profile / "Default").mkdir(parents=True)
    (profile / "Default" / "Cookies").write_bytes(b"x")
    outside = tmp_path / "outside"
    _make_junction(profile / "Default" / "Late", outside)
    (outside / "sentinel.txt").write_bytes(b"keep")
    body = f"""
$threw = $false; $msg = ''
try {{ Remove-GPoolTreeNoFollow {_ps_quote(profile)} }} catch {{ $threw = $true; $msg = $_.Exception.Message }}
Out-Result @{{ threw = $threw; msg = $msg; hit = (Find-GPoolReparseInTree {_ps_quote(profile)}) }}
"""
    (res,), _ = _run_ps(tmp_path, body)
    assert res["threw"] is True
    assert "Late" in res["msg"] and "Late" in res["hit"]
    assert (outside / "sentinel.txt").read_bytes() == b"keep"


# Deterministic TOCTOU harness: the first enumeration of ``__ROOT__`` returns the real (attribute-cached)
# entries and then swaps ``__ROOT__\__NAME__`` for a junction to ``__OUTSIDE__`` before the walker sees the
# result -- i.e. the entry is already queued with stale "plain directory/file" attributes when it turns
# into a reparse point. Implemented as an ETS ScriptMethod so the launcher functions run unmodified.
_SWAP_AFTER_ENUM_HOOK = r"""
$script:SwapRoot = (New-Object System.IO.DirectoryInfo('__ROOT__')).FullName.TrimEnd('\')
$script:SwapPath = Join-Path $script:SwapRoot '__NAME__'
$script:SwapOutside = '__OUTSIDE__'
$script:SwapDone = $false
$script:RealEnum = [System.IO.DirectoryInfo].GetMethod('GetFileSystemInfos', [Type[]]@())
Update-TypeData -TypeName System.IO.DirectoryInfo -MemberType ScriptMethod -MemberName GetFileSystemInfos -Force -Value {
    $items = $script:RealEnum.Invoke($this, @())
    if ((-not $script:SwapDone) -and ($this.FullName.TrimEnd('\') -ieq $script:SwapRoot)) {
        $script:SwapDone = $true
        if ([System.IO.Directory]::Exists($script:SwapPath)) {
            [System.IO.Directory]::Delete($script:SwapPath, $true)
        } else {
            [System.IO.File]::SetAttributes($script:SwapPath, [System.IO.FileAttributes]::Normal)
            [System.IO.File]::Delete($script:SwapPath)
        }
        & cmd.exe /d /c mklink /J "$script:SwapPath" "$script:SwapOutside" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'mklink /J failed' }
    }
    return ,$items
}
"""


def _swap_hook(root: Path, name: str, outside: Path) -> str:
    return (_SWAP_AFTER_ENUM_HOOK.replace("__ROOT__", str(root).replace("'", "''"))
            .replace("__NAME__", name).replace("__OUTSIDE__", str(outside).replace("'", "''")))


@needs_windows_ps
def test_tree_delete_rechecks_dir_swapped_for_junction_after_it_was_queued(tmp_path: Path):
    """Probe D: a queued subdirectory that becomes a junction is never traversed; outside data survives."""
    profile = tmp_path / "profiles" / "work"
    (profile / "Victim").mkdir(parents=True)
    (profile / "Victim" / "inner.txt").write_bytes(b"inner")
    (profile / "Cookies").write_bytes(b"x")
    outside = tmp_path / "victim-d"
    outside.mkdir()
    (outside / "precious.txt").write_bytes(b"precious")
    (outside / "sub").mkdir()
    (outside / "sub" / "deep.txt").write_bytes(b"deep")
    outside_before = _snapshot(outside)
    body = _swap_hook(profile, "Victim", outside) + f"""
$threw = $false; $msg = ''
try {{ Remove-GPoolTreeNoFollow {_ps_quote(profile)} }} catch {{ $threw = $true; $msg = $_.Exception.Message }}
Out-Result @{{ threw = $threw; msg = $msg; swapped = $script:SwapDone }}
"""
    (res,), _ = _run_ps(tmp_path, body)
    assert res["swapped"] is True
    assert res["threw"] is True
    assert "重解析点" in res["msg"] and "Victim" in res["msg"]
    # Nothing behind the junction was touched, byte for byte.
    assert _snapshot(outside) == outside_before
    assert (profile / "Victim").is_junction()


@needs_windows_ps
def test_tree_delete_rechecks_file_swapped_for_junction_before_attr_change_or_delete(tmp_path: Path):
    """Probe D variant: a queued read-only file that turns into a junction is neither re-attributed nor deleted."""
    profile = tmp_path / "profiles" / "work"
    profile.mkdir(parents=True)
    (profile / "swap.dat").write_bytes(b"x")
    os.chmod(profile / "swap.dat", stat.S_IREAD)
    outside = tmp_path / "victim-f"
    outside.mkdir()
    (outside / "precious.txt").write_bytes(b"precious")
    os.chmod(outside / "precious.txt", stat.S_IREAD)
    outside_before = _snapshot(outside)
    attrs_before = os.stat(outside).st_file_attributes
    body = _swap_hook(profile, "swap.dat", outside) + f"""
$threw = $false; $msg = ''
try {{ Remove-GPoolTreeNoFollow {_ps_quote(profile)} }} catch {{ $threw = $true; $msg = $_.Exception.Message }}
Out-Result @{{ threw = $threw; msg = $msg; swapped = $script:SwapDone }}
"""
    (res,), _ = _run_ps(tmp_path, body)
    assert res["swapped"] is True
    assert res["threw"] is True
    assert "重解析点" in res["msg"] and "swap.dat" in res["msg"]
    assert _snapshot(outside) == outside_before
    assert os.stat(outside).st_file_attributes == attrs_before
    assert not os.access(outside / "precious.txt", os.W_OK)
    os.chmod(outside / "precious.txt", stat.S_IWRITE)


@needs_windows_ps
def test_find_reparse_rechecks_queued_dir_and_does_not_misreport_missing_dirs(tmp_path: Path):
    """P2-3: the pre-scan re-checks queued dirs and never reports a missing directory as a reparse point."""
    profile = tmp_path / "profiles" / "work"
    (profile / "Victim").mkdir(parents=True)
    outside = tmp_path / "victim-s"
    outside.mkdir()
    (outside / "precious.txt").write_bytes(b"precious")
    missing = tmp_path / "profiles" / "gone"
    body = _swap_hook(profile, "Victim", outside) + f"""
$hit = Find-GPoolReparseInTree {_ps_quote(profile)}
$missHit = ''; $missErr = ''
try {{ $missHit = Find-GPoolReparseInTree {_ps_quote(missing)} }} catch {{
    $e = $_.Exception; while ($e.InnerException) {{ $e = $e.InnerException }}; $missErr = $e.GetType().Name
}}
Out-Result @{{ hit = $hit; swapped = $script:SwapDone; missHit = $missHit; missErr = $missErr }}
"""
    (res,), _ = _run_ps(tmp_path, body)
    assert res["swapped"] is True
    assert res["hit"].endswith("Victim")
    assert res["missHit"] == ""
    assert res["missErr"] == "DirectoryNotFoundException"
    assert (outside / "precious.txt").read_bytes() == b"precious"


@needs_windows_ps
@pytest.mark.parametrize("alias", ["main", "work"])
def test_cli_pool_root_junction_is_refused_with_zero_change(tmp_path: Path, alias: str):
    """Probe A: when the pool root itself is a junction, main and non-main removals both change nothing (exit 1)."""
    real = _make_pool(tmp_path / "real_pool")
    pool = tmp_path / "pool"
    _make_junction(pool, real)
    before = _snapshot(real)
    code, out = _run_launcher(pool, ["-Remove", alias, "-Yes", "-Port", str(_free_port())])
    assert code == 1, out
    assert "重解析点" in out and "未做任何改动" in out
    assert _snapshot(real) == before
    assert pool.is_junction()


# ======================================================================
# 5. Browser lockfile: graceful stop + release, timeout -> refuse forced delete, rerun cleans
# ======================================================================


@needs_windows_ps
def test_locked_profile_released_after_graceful_stop(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    lock = pool / "profiles" / "work" / "lockfile"
    lock.write_bytes(b"")
    before = _snapshot(pool)
    body = f"""
$fs = [System.IO.File]::Open({_ps_quote(lock)}, 'Open', 'ReadWrite', 'Read')
function Stop-GPoolProfileBrowser($Proc, [string] $ProfileDir, [int] $GraceMs = 4000) {{ $script:StopCalls += $ProfileDir; $fs.Dispose() }}
$plan = Get-GPoolRemovePlan -PoolRoot {_ps_quote(pool)} -Alias 'work'
$inUse = Test-GPoolProfileInUse $plan.ProfileDir
$r = Invoke-GPoolRemovePlan -Plan $plan -ReleaseTimeoutMs 3000
Out-Result @{{ inUse = $inUse; code = $r.Code; status = $r.ProfileStatus; sec = $r.SecRemoved; stops = $script:StopCalls; dir = $plan.ProfileDir }}
"""
    (res,), _ = _run_ps(tmp_path, body)
    assert res["inUse"] is True
    assert res["code"] == "ok" and res["status"] == "removed" and res["sec"] is True
    assert res["stops"] == [res["dir"]]
    assert _snapshot(pool) == _without(before, ".sessions/work.sec", ".sessions/.renew_target", "profiles/work")


@needs_windows_ps
def test_locked_profile_timeout_keeps_dir_reports_and_rerun_cleans_residue(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    lock = pool / "profiles" / "work" / "lockfile"
    lock.write_bytes(b"")
    before = _snapshot(pool)
    body = f"""
$fs = [System.IO.File]::Open({_ps_quote(lock)}, 'Open', 'ReadWrite', 'Read')
$plan = Get-GPoolRemovePlan -PoolRoot {_ps_quote(pool)} -Alias 'work'
$r = Invoke-GPoolRemovePlan -Plan $plan -ReleaseTimeoutMs 400
Write-GPoolRemoveResult -Plan $plan -Result $r
Out-Result @{{ code = $r.Code; status = $r.ProfileStatus; sec = $r.SecRemoved; exit = (Get-GPoolRemoveExitCode $r); stops = $script:StopCalls.Count;
               secLeft = (Test-Path -LiteralPath $plan.SecFile); dirLeft = (Test-Path -LiteralPath $plan.ProfileDir) }}
$fs.Dispose()
$plan2 = Get-GPoolRemovePlan -PoolRoot {_ps_quote(pool)} -Alias 'work'
$r2 = Invoke-GPoolRemovePlan -Plan $plan2 -ReleaseTimeoutMs 400
Out-Result @{{ ok = $plan2.Ok; secExists = $plan2.SecExists; code = $r2.Code; status = $r2.ProfileStatus }}
"""
    (first, second), out = _run_ps(tmp_path, body)
    assert first == {"code": "profile_busy", "status": "busy", "sec": True, "exit": 3, "stops": 1,
                     "secLeft": False, "dirLeft": True}
    assert "凭据已移除、浏览器目录因占用未删" in out and "-Remove work" in out
    assert second == {"ok": True, "secExists": False, "code": "ok", "status": "removed"}
    assert _snapshot(pool) == _without(before, ".sessions/work.sec", ".sessions/.renew_target", "profiles/work")


@needs_windows_ps
def test_credential_delete_failure_changes_nothing_else(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    sec = pool / ".sessions" / "work.sec"
    before = _snapshot(pool)
    body = f"""
$h = [System.IO.File]::Open({_ps_quote(sec)}, 'Open', 'Read', 'Read')
$plan = Get-GPoolRemovePlan -PoolRoot {_ps_quote(pool)} -Alias 'work'
$r = Invoke-GPoolRemovePlan -Plan $plan -ReleaseTimeoutMs 300
Write-GPoolRemoveResult -Plan $plan -Result $r
$h.Dispose()
Out-Result @{{ code = $r.Code; exit = (Get-GPoolRemoveExitCode $r); sec = $r.SecRemoved; targets = @($r.TargetsRemoved).Count; status = $r.ProfileStatus }}
"""
    (res,), out = _run_ps(tmp_path, body)
    assert res == {"code": "sec_failed", "exit": 1, "sec": False, "targets": 0, "status": "absent"}
    assert "未做任何改动" in out and "[提醒]" not in out
    assert _snapshot(pool) == before


@needs_windows_ps
def test_profile_delete_failure_midway_is_partial_and_rerun_finishes(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    busy = pool / "profiles" / "work" / "Default" / "Cookies"
    before = _snapshot(pool)
    body = f"""
$h = [System.IO.File]::Open({_ps_quote(busy)}, 'Open', 'Read', 'Read')
$plan = Get-GPoolRemovePlan -PoolRoot {_ps_quote(pool)} -Alias 'work'
$r = Invoke-GPoolRemovePlan -Plan $plan -ReleaseTimeoutMs 300
Write-GPoolRemoveResult -Plan $plan -Result $r
Out-Result @{{ code = $r.Code; exit = (Get-GPoolRemoveExitCode $r); sec = $r.SecRemoved; status = $r.ProfileStatus;
               busyLeft = (Test-Path -LiteralPath {_ps_quote(busy)}) }}
$h.Dispose()
$plan2 = Get-GPoolRemovePlan -PoolRoot {_ps_quote(pool)} -Alias 'work'
$r2 = Invoke-GPoolRemovePlan -Plan $plan2 -ReleaseTimeoutMs 300
Out-Result @{{ ok = $plan2.Ok; code = $r2.Code; status = $r2.ProfileStatus }}
"""
    (first, second), out = _run_ps(tmp_path, body)
    assert first == {"code": "profile_failed", "exit": 3, "sec": True, "status": "failed", "busyLeft": True}
    assert "[部分完成]" in out and "-Remove work" in out
    assert second == {"ok": True, "code": "ok", "status": "removed"}
    assert _snapshot(pool) == _without(before, ".sessions/work.sec", ".sessions/.renew_target", "profiles/work")


# ======================================================================
# 6. Interactive typed-alias confirmation (never the default-Yes prompt)
# ======================================================================


@needs_windows_ps
@pytest.mark.parametrize(("answer", "removed"), [("", False), ("   ", False), ("Work", False), ("wrok", False), ("y", False), ("work", True)])
def test_cli_interactive_confirmation_requires_exact_alias(tmp_path: Path, answer: str, removed: bool):
    pool = _make_pool(tmp_path / "pool")
    before = _snapshot(pool)
    body = f"""
function Test-GPoolInteractiveConsole {{ return $true }}
Set-Answers @({_ps_quote(answer)})
$code = Invoke-GPoolCliRemove -PoolRoot {_ps_quote(pool)} -Alias 'work' -Port {_free_port()}
Out-Result @{{ code = $code; prompts = $script:Prompts }}
"""
    (res,), out = _run_ps(tmp_path, body)
    assert len(res["prompts"]) == 1 and "[work]" in res["prompts"][0]
    if removed:
        assert res["code"] == 0
        assert _snapshot(pool) == _without(before, ".sessions/work.sec", ".sessions/.renew_target", "profiles/work")
    else:
        assert res["code"] == 1
        assert "已取消" in out and "未做任何改动" in out
        assert _snapshot(pool) == before


# ======================================================================
# 7. Dangling environment references: exact, case-insensitive, read-only reminder
# ======================================================================


@needs_windows_ps
def test_dangling_env_refs_exact_entry_and_key_matching(tmp_path: Path):
    body = r"""
$cases = [ordered]@{
    all = @{ GPOOL_RESERVED_ACCOUNTS = 'main, WORK'; GPOOL_ACCOUNT_MIN_INTERVAL_S = 'Work=2.5,main=1';
             GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES = ' work = 2 '; GPOOL_IMAGE_ACCOUNT_ORDER = 'other,work' };
    decoys = @{ GPOOL_RESERVED_ACCOUNTS = 'workx,xwork'; GPOOL_ACCOUNT_MIN_INTERVAL_S = 'main=work,workx=1';
                GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES = 'work'; GPOOL_IMAGE_ACCOUNT_ORDER = 'wor,work2' };
    empty = @{};
}
$out = [ordered]@{}
foreach ($k in $cases.Keys) { $out[$k] = Get-GPoolDanglingEnvRefs -Alias 'work' -EnvValues $cases[$k] }
Out-Result $out
"""
    (res,), _ = _run_ps(tmp_path, body)
    assert res == {"all": list(ENV_REF_NAMES), "decoys": [], "empty": []}


@needs_windows_ps
def test_cli_prints_one_yellow_reminder_and_never_edits_profile_or_opencode(tmp_path: Path):
    pool = _make_pool(tmp_path / "pool")
    oc = tmp_path / "oc" / "opencode.json"
    oc.parent.mkdir()
    oc.write_bytes(b'{"providers": {"gemini-web": {"settings": {"apiKey": "x"}}}}')
    oc_before = oc.read_bytes()
    env = {
        "GPOOL_OPENCODE_CONFIG": str(oc),
        "GPOOL_RESERVED_ACCOUNTS": "WORK",
        "GPOOL_ACCOUNT_MIN_INTERVAL_S": "work=2",
        "GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES": "other=1,Work=3",
        "GPOOL_IMAGE_ACCOUNT_ORDER": "main,work",
    }
    code, out = _run_launcher(pool, ["-Remove", "work", "-Yes", "-Port", str(_free_port())], env_extra=env)
    assert code == 0, out
    assert out.count("[提醒]") == 1
    reminder = next(ln for ln in out.splitlines() if "[提醒]" in ln)
    for name in ENV_REF_NAMES:
        assert name in reminder
    assert "/a/work/v1" in reminder and "X-GPool-Account: work" in reminder and "$PROFILE" in reminder
    assert oc.read_bytes() == oc_before

    pool2 = _make_pool(tmp_path / "pool2")
    code, out = _run_launcher(pool2, ["-Remove", "work", "-Yes", "-Port", str(_free_port())],
                              env_extra={"GPOOL_RESERVED_ACCOUNTS": "workx"})
    assert code == 0, out
    assert "[提醒]" not in out


# ======================================================================
# 8. .remove_target guards on the launcher side + dashboard removal dialog
# ======================================================================


@needs_windows_ps
def test_read_target_alias_guards_size_alias_and_reparse(tmp_path: Path):
    s = tmp_path / ".sessions"
    s.mkdir()
    (s / "ok").write_bytes(b"work\r\nignored second line\n")
    (s / "big").write_bytes(b"work" + b" " * 61)
    (s / "empty").write_bytes(b"")
    (s / "con").write_bytes(b"CON\n")
    (s / "trav").write_bytes(b"..\\work\n")
    _make_junction(s / "junction", tmp_path / "elsewhere")
    body = "\n".join(
        f"$r['{n}'] = Read-GPoolTargetAlias {_ps_quote(s / n)}" for n in ("ok", "big", "empty", "con", "trav", "junction", "missing")
    )
    body = "$r = [ordered]@{}\n" + body + f"""
$r['delJunction'] = Remove-GPoolTargetFile {_ps_quote(s / 'junction')}
$r['delOk'] = Remove-GPoolTargetFile {_ps_quote(s / 'ok')}
Out-Result $r
"""
    (res,), _ = _run_ps(tmp_path, body)
    assert res == {"ok": "work", "big": "", "empty": "", "con": "", "trav": "", "junction": "", "missing": "",
                   "delJunction": False, "delOk": True}
    assert (s / "junction").exists() and not (s / "ok").exists()


@needs_windows_ps
@pytest.mark.parametrize(
    ("answers", "expect_removed", "expect_gone"),
    [
        (["q"], "", ()),
        (["9"], "", ()),
        (["nosuch"], "", ()),
        (["", "", ""], "", ()),
        (["", "", "Work"], "", ()),
        (["", "x"], "", ()),
        (["", "q"], "", ()),
        (["", "", "work"], "work", (".sessions/work.sec", ".sessions/.renew_target", "profiles/work")),
        (["3", "K", "other"], "other", (".sessions/other.sec", ".sessions/.remove_target")),
        (["main", "", "main"], "main", (".sessions/main.sec", "chrome-profile")),
    ],
)
def test_dashboard_remove_dialog_default_full_clean_keep_and_cancel(tmp_path: Path, answers, expect_removed, expect_gone):
    pool = _make_pool(tmp_path / "pool")
    before = _snapshot(pool)
    quoted = ", ".join(_ps_quote(a) for a in answers)
    body = f"""
Set-Answers @({quoted})
$r = Invoke-GPoolDashboardRemove -PoolRoot {_ps_quote(pool)} -Aliases @('main', 'work', 'other') -DefaultAlias 'work'
Out-Result @{{ removed = $r.Removed; code = $r.Code; prompts = $script:Prompts.Count }}
"""
    (res,), out = _run_ps(tmp_path, body)
    assert res["removed"] == expect_removed, out
    assert _snapshot(pool) == _without(before, *expect_gone)
    if not expect_removed:
        assert "未做任何改动" in out or "返回看板" in out


# ======================================================================
# 9. ExitCode=21 end-to-end: fake gateway, launcher reload, last slot clean exit
# ======================================================================

_FAKE_GATEWAY = r'''
import json, pathlib, sys
root = pathlib.Path.cwd()
# The launcher's own stdin is piped in these tests, which makes .NET prefix the child stdin with a BOM.
payload = json.loads(sys.stdin.buffer.readline().decode("utf-8-sig"))
log = root / "gateway_runs.jsonl"
runs = len(log.read_text().splitlines()) if log.exists() else 0
with log.open("a") as fh:
    fh.write(json.dumps({"active": payload.get("active"), "aliases": [a["alias"] for a in payload.get("accounts", [])]}) + "\n")
plan = json.loads((root / "fake_plan.json").read_text())
code, target = plan[runs] if runs < len(plan) else (0, "")
if target:
    (root / ".sessions" / ".remove_target").write_bytes((target + "\n").encode("ascii"))
sys.exit(code)
'''


@pytest.fixture(scope="module")
def fake_venv(tmp_path_factory) -> Path:
    if os.name != "nt" or not PS_EXE:
        pytest.skip("requires Windows PowerShell 5.1")
    venv = tmp_path_factory.mktemp("fakevenv") / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=180)
    return venv


def _make_e2e_pool(root: Path, venv: Path, aliases: list[str], plan: list[list]) -> Path:
    root.mkdir(parents=True)
    shutil.copytree(venv, root / ".venv")
    (root / "app").mkdir()
    (root / "app" / "__init__.py").write_text("", encoding="ascii")
    (root / "app" / "__main__.py").write_text(_FAKE_GATEWAY, encoding="ascii")
    (root / "fake_plan.json").write_text(json.dumps(plan), encoding="ascii")
    sessions = root / ".sessions"
    sessions.mkdir()
    (sessions / "config.json").write_bytes(b'{"proxy_prompt_dismissed": true}')
    for a in aliases:
        prof = root / ("chrome-profile" if a == "main" else f"profiles/{a}") / "Default"
        prof.mkdir(parents=True)
        (prof / "Cookies").write_bytes(f"{a}-cookies".encode())
    script = "\n".join(
        f"$s = ConvertTo-SecureString -String 'synthetic-session-{a}' -AsPlainText -Force | ConvertFrom-SecureString; "
        f"Set-Content -LiteralPath {_ps_quote(sessions / (a + '.sec'))} -Value $s -Encoding ASCII -NoNewline"
        for a in aliases
    )
    proc = subprocess.run(
        [PS_EXE, "-NoProfile", "-NonInteractive", "-Command",
         "Import-Module (Join-Path $PSHOME 'Modules\\Microsoft.PowerShell.Security') -ErrorAction Stop; " + script],
        capture_output=True, timeout=60, env=_clean_env(), check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("gbk", errors="replace")
    return root


def _gateway_runs(root: Path) -> list[dict]:
    log = root / "gateway_runs.jsonl"
    return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []


def _run_e2e(root: Path, extra_args: list[str], answers: list[str]):
    return _run_launcher(
        root,
        ["-Port", str(_free_port()), "-NoTui", *extra_args],
        env_extra={"GPOOL_TOKEN": SYNTH_TOKEN},
        stdin_text="".join(a + "\r\n" for a in answers),
        non_interactive=False,
        timeout=180,
    )


@needs_windows_ps
def test_exit21_removes_highlighted_slot_and_reenters_dashboard(tmp_path: Path, fake_venv: Path):
    root = _make_e2e_pool(tmp_path / "pool", fake_venv, ["main", "work"], [[21, "work"], [0, ""]])
    before = _snapshot(root)
    code, out = _run_e2e(root, [], ["", "", "work"])
    assert code == 0, out
    runs = _gateway_runs(root)
    assert [r["aliases"] for r in runs] == [["main", "work"], ["main"]], out
    assert [r["active"] for r in runs] == ["main", "main"]
    after = _snapshot(root)
    assert after == _without(before, ".sessions/work.sec", "profiles/work") | {
        k: v for k, v in after.items() if k == "gateway_runs.jsonl"
    }
    assert not (root / ".sessions" / ".remove_target").exists()


@needs_windows_ps
def test_exit21_removing_active_slot_switches_to_first_remaining(tmp_path: Path, fake_venv: Path):
    root = _make_e2e_pool(tmp_path / "pool", fake_venv, ["alt1", "main", "work"], [[21, "work"], [0, ""]])
    code, out = _run_e2e(root, ["-Account", "work"], ["", "K", "work"])
    assert code == 0, out
    runs = _gateway_runs(root)
    assert runs[0] == {"active": "work", "aliases": ["main", "alt1", "work"]}
    assert runs[1] == {"active": "main", "aliases": ["main", "alt1"]}
    assert not (root / ".sessions" / "work.sec").exists()
    assert (root / "profiles" / "work" / "Default" / "Cookies").read_bytes() == b"work-cookies"
    assert "剩余首个槽位 [main]" in out


@needs_windows_ps
def test_exit21_removing_last_slot_exits_cleanly_without_login(tmp_path: Path, fake_venv: Path):
    root = _make_e2e_pool(tmp_path / "pool", fake_venv, ["main"], [[21, "main"], [0, ""]])
    code, out = _run_e2e(root, [], ["", "", "main"])
    assert code == 0, out
    assert len(_gateway_runs(root)) == 1, "gateway must not be restarted after the last slot is removed"
    assert "已移除最后一个账号 [main]" in out
    assert "账号引导" not in out and "隔离浏览器" not in out.split("已移除最后一个账号")[1]
    assert not (root / ".sessions" / "main.sec").exists()
    assert not (root / "chrome-profile").exists()


@needs_windows_ps
def test_exit21_cancel_returns_to_dashboard_with_zero_change(tmp_path: Path, fake_venv: Path):
    root = _make_e2e_pool(tmp_path / "pool", fake_venv, ["main", "work"], [[21, "work"], [21, "CON"], [0, ""]])
    before = _without(_snapshot(root), "gateway_runs.jsonl")
    # 1st round: typed alias mismatch; 2nd round: invalid .remove_target falls back to the active slot, then q.
    code, out = _run_e2e(root, [], ["", "", "wrok", "q"])
    assert code == 0, out
    assert [r["aliases"] for r in _gateway_runs(root)] == [["main", "work"]] * 3
    assert _without(_snapshot(root), "gateway_runs.jsonl") == before
    assert "[main]" in out  # fallback default shown for the invalid target


# ======================================================================
# 10. Python side: .remove_target atomic write + ExitCode=21 from _serve
# ======================================================================


def test_write_remove_target_atomic_ascii_le_64_bytes(tmp_path: Path):
    sessions = tmp_path / ".sessions"
    sessions.mkdir()
    assert _write_remove_target("alt_1-X", sessions_dir=sessions) is True
    raw = (sessions / ".remove_target").read_bytes()
    assert raw == b"alt_1-X\n" and len(raw) <= 64
    assert _write_remove_target("a" * 20, sessions_dir=sessions) is True
    assert len((sessions / ".remove_target").read_bytes()) == 21
    assert sorted(p.name for p in sessions.iterdir()) == [".remove_target"], "temp file must not linger"
    assert not (sessions / ".renew_target").exists()


@pytest.mark.parametrize("bad", ["", "a" * 21, "../x", "CON", "nul", ".x", "a b", "a;b", "é"])
def test_write_remove_target_rejects_invalid_alias(tmp_path: Path, bad: str):
    sessions = tmp_path / ".sessions"
    sessions.mkdir()
    assert _write_remove_target(bad, sessions_dir=sessions) is False
    assert list(sessions.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_write_remove_target_refuses_reparse_points(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked_sessions"
    _make_junction(linked, real)
    assert _write_remove_target("work", sessions_dir=linked) is False
    assert list(real.iterdir()) == []

    sessions = tmp_path / ".sessions"
    sessions.mkdir()
    outside = tmp_path / "outside"
    _make_junction(sessions / ".remove_target", outside)
    assert _write_remove_target("work", sessions_dir=sessions) is False
    assert list(outside.iterdir()) == []
    assert _write_remove_target("work", sessions_dir=tmp_path / "missing") is False


def test_renew_target_writer_unchanged_after_refactor(tmp_path: Path):
    sessions = tmp_path / ".sessions"
    sessions.mkdir()
    assert _write_renew_target("alt1", sessions_dir=sessions) is True
    assert (sessions / ".renew_target").read_bytes() == b"alt1\n"
    assert not (sessions / ".remove_target").exists()
    assert _write_renew_target("CON", sessions_dir=sessions) is False


@pytest.mark.parametrize(
    ("action", "target", "code", "files"),
    [
        ("remove", "work", 21, {".remove_target": b"work\n"}),
        ("remove", "", 21, {}),
        ("add_refresh", "alt1", 20, {".renew_target": b"alt1\n"}),
        ("quit", "", 0, {}),
    ],
)
async def test_serve_exit_codes_and_target_files(tmp_path: Path, monkeypatch, action, target, code, files):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".sessions").mkdir()

    class _FakePool:
        slots = [object()]
        active_alias = "main"

        async def activate_initial(self, preferred):
            return "active"

        def start_background_prewarm(self, **_kw):
            pass

        async def close(self):
            pass

    class _FakeServer:
        def __init__(self, _config):
            self.started = True
            self.should_exit = False

        async def serve(self):
            return None

    class _FakeTUI:
        def __init__(self, pool, server, token=""):
            self.exit_action = action
            self.exit_target_alias = target

        async def run(self):
            return None

        def stop(self):
            pass

    monkeypatch.setattr(gpool_main, "_build_pool_from_payload", lambda port, payload: (_FakePool(), "main"))
    monkeypatch.setattr(gpool_main, "create_app", lambda **_kw: object())
    monkeypatch.setattr(gpool_main.uvicorn, "Config", lambda *a, **k: None)
    monkeypatch.setattr(gpool_main.uvicorn, "Server", _FakeServer)
    monkeypatch.setattr(gpool_main, "DashboardTUI", _FakeTUI)
    monkeypatch.setattr(gpool_main.sys, "stdout", SimpleNamespace(isatty=lambda: True, write=lambda s: len(s), flush=lambda: None))

    assert await gpool_main._serve(18080, {"token": SYNTH_TOKEN, "tui": True}) == code
    got = {p.name: p.read_bytes() for p in (tmp_path / ".sessions").iterdir()}
    assert got == files


def test_python_side_never_deletes_files_or_adds_endpoints():
    main_src = (REPO_ROOT / "app" / "__main__.py").read_text(encoding="utf-8")
    tui_src = (REPO_ROOT / "app" / "tui" / "app.py").read_text(encoding="utf-8")
    for src in (tui_src,):
        for banned in ("unlink", "rmtree", "os.remove", "rmdir", "Path("):
            assert banned not in src, banned
    remove_branch = main_src[main_src.index('tui.exit_action == "remove"'):main_src.index("return EXIT_REMOVE_ACCOUNT")]
    assert "_write_remove_target" in remove_branch
    for banned in ("unlink", "rmtree", "os.remove"):
        assert banned not in remove_branch
    assert gpool_main.EXIT_REMOVE_ACCOUNT == 21 and gpool_main.EXIT_ADD_REFRESH == 20


# ======================================================================
# 11. TUI triggers: Delete / F8 (VK, VT, legacy ext), settings item 6, Space ignored
# ======================================================================


def _tui(n: int = 3):
    pool = AccountPool(port=18080)
    for i in range(n):
        pool.add_slot("main" if i == 0 else f"alt{i}", f"p{i}", f"t{i}", {})
    server = SimpleNamespace(should_exit=False)
    return DashboardTUI(pool, server, token=SYNTH_TOKEN, clipboard_writer=lambda _t: True), pool, server


@pytest.mark.parametrize("tab", [1, 2])
@pytest.mark.parametrize(
    "press",
    [
        lambda t: t.handle_vk(VK_DELETE, "\x00", 0x0100),
        lambda t: t.handle_vk(VK_F8),
        lambda t: t._dispatch_vt_seq("\x1b[3~"),
        lambda t: t._dispatch_vt_seq("\x1b[19~"),
        lambda t: t.handle_key("", ext="S"),
        lambda t: t.handle_key("", ext="B"),
    ],
    ids=["vk_delete", "vk_f8", "vt_delete", "vt_f8", "ext_delete", "ext_f8"],
)
def test_delete_and_f8_request_removal_of_highlighted_slot(tab: int, press):
    tui, _pool, server = _tui()
    tui.ui.active_tab = tab
    tui.handle_vk(VK_DOWN)
    press(tui)
    assert server.should_exit is True
    assert tui.exit_action == "remove"
    assert tui.exit_target_alias == "alt1"


def test_key_codes_match_spec():
    assert VK_DELETE == 0x2E and VK_F8 == 0x77


@pytest.mark.parametrize("tab", [3, 4])
def test_delete_and_f8_ignored_outside_account_views(tab: int):
    tui, _pool, server = _tui()
    tui.ui.active_tab = tab
    tui.handle_vk(VK_DELETE)
    tui.handle_vk(VK_F8)
    assert server.should_exit is False
    assert tui.exit_action == "quit"
    assert "Delete/F8" in tui.ui.interactive_notice


def test_modified_delete_is_ignored():
    tui, _pool, server = _tui()
    tui.handle_vk(VK_DELETE, "", 0x0008)  # Ctrl+Delete
    tui.handle_vk(VK_F8, "", 0x0002)      # Alt+F8
    assert server.should_exit is False


def test_settings_item6_enter_only_space_ignored():
    tui, _pool, server = _tui()
    assert SETTINGS_COUNT == 6 and SETTING_REMOVE_ACCOUNT == 5
    tui.ui.active_tab = 4
    tui.ui.selected_setting = SETTING_REMOVE_ACCOUNT
    tui.ui.selected_account = 2
    tui.handle_vk(VK_SPACE)
    tui.handle_key(" ")
    assert server.should_exit is False
    assert "Enter" in tui.ui.interactive_notice
    tui.handle_vk(VK_RETURN)
    assert server.should_exit is True
    assert tui.exit_action == "remove"
    assert tui.exit_target_alias == "alt2"


def test_original_five_settings_items_behave_as_before():
    writes: list[str] = []
    pool = AccountPool(port=18080)
    pool.add_slot("main", "p0", "t0", {})
    server = SimpleNamespace(should_exit=False)
    tui = DashboardTUI(pool, server, token=SYNTH_TOKEN, clipboard_writer=lambda t: writes.append(t) or True)
    tui.ui.active_tab = 4
    lb0, af0 = pool.load_balance, pool.auto_failover
    tui.ui.selected_setting = 0
    tui.handle_vk(VK_RETURN)
    assert pool.load_balance is (not lb0)
    tui.ui.selected_setting = 1
    tui.handle_vk(VK_SPACE)
    assert pool.auto_failover is (not af0)
    tui.ui.selected_setting = 2
    tui.handle_vk(VK_RETURN)
    tui.ui.selected_setting = SETTING_COPY_CLIENT
    tui.handle_vk(VK_SPACE)
    assert writes == []
    tui.handle_vk(VK_RETURN)
    assert len(writes) == 1
    assert server.should_exit is False
    tui.ui.selected_setting = SETTING_ADD_REFRESH
    tui.handle_vk(VK_SPACE)
    assert server.should_exit is False
    tui.handle_vk(VK_RETURN)
    assert server.should_exit is True and tui.exit_action == "add_refresh"


# ======================================================================
# 12. In-flight protection: 3 s double confirm, Esc cancels
# ======================================================================


def test_inflight_remove_needs_second_press_within_3s_and_esc_cancels(monkeypatch):
    tui, pool, server = _tui()
    pool.begin_request("r1", "gemini-4-hydrogen", "main")
    now = [100.0]
    monkeypatch.setattr("app.tui.app.time.monotonic", lambda: now[0])

    tui.handle_vk(VK_DELETE)
    assert server.should_exit is False
    assert tui._pending_exit_action == "remove"
    assert "3 秒内再按一次确认中断并移除" in pool.last_notice and "ESC" in pool.last_notice

    # Esc cancels; the next press re-arms instead of exiting.
    tui.handle_vk(VK_ESCAPE)
    assert tui._pending_exit_action is None and server.should_exit is False
    assert "已取消" in tui.ui.interactive_notice
    tui.handle_vk(VK_F8)
    assert server.should_exit is False and tui._pending_exit_action == "remove"

    # Expired after 3 s -> re-arms without exiting.
    now[0] = 103.5
    tui.handle_vk(VK_F8)
    assert server.should_exit is False

    # Within 3 s -> second press removes.
    now[0] = 105.0
    tui.handle_vk(VK_DELETE)
    assert server.should_exit is True and tui.exit_action == "remove"


def test_inflight_settings_item6_second_enter_confirms(monkeypatch):
    tui, pool, server = _tui()
    pool.begin_request("r1", "gemini-4-hydrogen", "main")
    now = [50.0]
    monkeypatch.setattr("app.tui.app.time.monotonic", lambda: now[0])
    tui.ui.active_tab = 4
    tui.ui.selected_setting = SETTING_REMOVE_ACCOUNT
    tui.handle_vk(VK_RETURN)
    assert server.should_exit is False and tui._pending_exit_action == "remove"
    # A different pending action never confirms removal.
    tui.handle_vk(VK_F2)
    assert server.should_exit is False and tui._pending_exit_action == "add_refresh"
    tui.handle_vk(VK_RETURN)
    assert server.should_exit is False and tui._pending_exit_action == "remove"
    now[0] = 51.0
    tui.handle_vk(VK_RETURN)
    assert server.should_exit is True and tui.exit_action == "remove"


def test_quit_and_add_refresh_pending_messages_unchanged(monkeypatch):
    tui, pool, server = _tui()
    pool.begin_request("r1", "gemini-4-hydrogen", "main")
    monkeypatch.setattr("app.tui.app.time.monotonic", lambda: 10.0)
    tui.handle_key("q")
    assert pool.last_notice == "当前有 1 个流式请求进行中，3 秒内再按 Q 确认退出 (按 ESC 取消)"
    tui.handle_vk(VK_F2)
    assert pool.last_notice == "当前有 1 个流式请求进行中，3 秒内再按 F2/A 确认中断并续期 (按 ESC 取消)"


# ======================================================================
# 13. Settings view rendering: 6 items in bounds, narrow fallback, help row
# ======================================================================

_ORIGINAL_ITEMS = (
    ("多号轮流调度", "新对话与并发任务在多个活跃账号间自动错峰"),
    ("遇限自动切号", "遇到 429 限流或额度耗尽时自动切至备用号重试"),
    ("立即同步网页额度", "向当前活跃账号拉取最新 5 小时与本周算力余量"),
    ("添加或续期账号槽位", "打开隔离浏览器录入新号或刷新失效 Cookie"),
    ("复制客户端接入参数", "复制 Base URL 与 API Key 到剪贴板"),
)


@pytest.mark.parametrize(("cols", "rows"), [(84, 24), (104, 28), (120, 35), (148, 46)])
def test_settings_view_six_items_render_in_bounds(cols: int, rows: int):
    tui, pool, _server = _tui()
    tui.ui.active_tab = 4
    tui.ui.selected_setting = SETTING_REMOVE_ACCOUNT
    frame = render_frame(pool.snapshot(include_model_fields=False), cols, rows, ui=tui.ui, pal=Palette(truecolor=True))
    lines = frame.split("\r\n")
    assert 1 <= len(lines) <= rows
    assert all(vis_width(ln) <= cols for ln in lines)
    plain = _strip_ansi(frame)
    for title, _desc in _ORIGINAL_ITEMS:
        assert title in plain
    assert "移除账号槽位" in plain and "[回车移除]" in plain
    assert "Delete / F8" in plain


def test_settings_view_narrow_drops_descriptions_but_keeps_item6():
    pal = Palette(truecolor=True)
    snap = AccountPool(port=18080).snapshot(include_model_fields=False)
    short = _strip_ansi("\n".join(_render_settings_view(pal, snap, UIState(active_tab=4), 84, 9)))
    assert "移除账号槽位" in short and "复制客户端接入参数" in short
    assert "停服后回到启动器" not in short
    tall = _strip_ansi("\n".join(_render_settings_view(pal, snap, UIState(active_tab=4), 148, 20)))
    for title, desc in _ORIGINAL_ITEMS:
        assert title in tall and desc in tall
    assert "停服后回到启动器，确认后删除凭据与隔离浏览器目录" in tall
    assert tall.index("复制客户端接入参数") < tall.index("移除账号槽位")
