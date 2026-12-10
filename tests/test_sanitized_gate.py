"""Tests for scripts/check_sanitized.py leak gate and Start-GeminiPool.ps1 syntax safety."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import secrets
import subprocess

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_gate_module():
    script_path = REPO_ROOT / "scripts" / "check_sanitized.py"
    spec = importlib.util.spec_from_file_location("check_sanitized", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gate_blocks_all_secret_and_path_classes():
    gate = _load_gate_module()

    # Random 64-hex token must be blocked; trivial placeholder allowed
    live_hex = secrets.token_hex(32)
    assert gate.scan_text("demo.ps1", f'$tok = "{live_hex}"')
    assert not gate.scan_text("demo.ps1", '$tok = "' + ("0" * 64) + '"')

    # Cookie assignment blocked
    cookie_line = "__Secure-" + "1PSID" + "=abc123"
    assert gate.scan_text("demo.txt", cookie_line)
    cookie_ts_line = "1PSIDTS" + "=xyz456"
    assert gate.scan_text("demo.txt", cookie_ts_line)

    # Windows absolute personal paths blocked
    for drive, folder in (("C:", "Users"), ("D:", "Software"), ("D:", "01_Research")):
        sample_path = "\\".join([drive, folder, "demo", "file.txt"])
        assert gate.scan_text("demo.txt", sample_path), f"Expected block for {folder}"

    # Local proxy ports from the blocklist are blocked; other ports are not
    ports = frozenset({"12345"})
    assert gate.scan_text("demo.py", "proxy = 'http://127.0.0.1:12345'", forbidden_ports=ports)
    assert not gate.scan_text("demo.py", "proxy = 'http://127.0.0.1:123456'", forbidden_ports=ports)
    assert not gate.scan_text("demo.py", "proxy = 'http://127.0.0.1:12345'")

    # Forbidden runtime directories & sensitive suffixes blocked
    assert gate.check_path(".sessions/main.sec")
    assert gate.check_path("chrome-profile/Default/Cookies")
    assert gate.check_path("profiles/alt1/Preferences")
    assert gate.check_path("backups/old.py")
    assert gate.check_path(".venv/pyvenv.cfg")
    assert gate.check_path("vendor/gemini_webapi/utils/local_transport.py.bak")
    assert gate.check_path(".sanitize-blocklist")
    assert not gate.check_path("app/main.py")


def test_gate_blocks_hashed_private_identifiers():
    gate = _load_gate_module()
    custom_word = "secretbot"
    custom_digests = frozenset({gate._token_digest(custom_word)})
    assert gate.scan_text("a.py", "def handle_secretbot(): pass", blocked_digests=custom_digests)
    assert gate.scan_text("a.py", "SecretbotClient", blocked_digests=custom_digests)
    assert gate.scan_text("a.py", "_SECRETBOT_RE = 1", blocked_digests=custom_digests)
    assert not gate.scan_text("a.py", "OpenAI client", blocked_digests=custom_digests)
    assert not gate.scan_text("a.py", "def handle_secretbot(): pass")


def test_gate_source_has_no_embedded_blocklist():
    source = (REPO_ROOT / "scripts" / "check_sanitized.py").read_text(encoding="utf-8")
    hex16_literals = set(re.findall(r"(?<![0-9a-fA-F])[0-9a-f]{16}(?![0-9a-fA-F])", source))
    assert hex16_literals <= {"0123456789abcdef", "fedcba9876543210"}  # placeholder patterns only


def test_load_blocklist_parses_entries(tmp_path):
    gate = _load_gate_module()
    path = tmp_path / ".sanitize-blocklist"
    digest = gate._token_digest("secretbot")
    path.write_text(f"# comment\n\nsha256:{digest}  # trailing\nPORT: 12345\n", encoding="utf-8")
    blocklist = gate.load_blocklist(path)
    assert blocklist == gate.Blocklist(frozenset({digest}), frozenset({"12345"}))


def test_load_blocklist_missing_and_invalid(tmp_path):
    gate = _load_gate_module()
    assert gate.load_blocklist(tmp_path / "missing") is None
    bad = tmp_path / ".sanitize-blocklist"
    for line in ("secretbot", "sha256:xyz", "port:abc", "md5:0123456789abcdef"):
        bad.write_text(line + "\n", encoding="utf-8")
        with pytest.raises(ValueError):
            gate.load_blocklist(bad)


def test_scan_repository_applies_blocklist(tmp_path):
    gate = _load_gate_module()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.py").write_text("SECRETBOT = 'http://127.0.0.1:12345'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.py"], check=True)
    assert gate.scan_repository(tmp_path) == []
    blocklist = gate.Blocklist(frozenset({gate._token_digest("secretbot")}), frozenset({"12345"}))
    issues = gate.scan_repository(tmp_path, blocklist)
    assert any("private identifier" in item for item in issues)
    assert any("local proxy port" in item for item in issues)


def test_main_skips_private_checks_without_blocklist(tmp_path, monkeypatch, capsys):
    gate = _load_gate_module()
    monkeypatch.setattr(gate, "BLOCKLIST_PATH", tmp_path / "missing")
    monkeypatch.setattr(gate, "scan_repository", lambda root, blocklist: [] if blocklist is None else ["unexpected"])
    monkeypatch.setattr(gate, "list_tracked_files", lambda root: ["a.py"])
    assert gate.main() == 0
    out = capsys.readouterr().out
    assert "[SKIP] .sanitize-blocklist not found" in out
    assert "[OK]" in out


def test_start_script_has_valid_powershell_syntax_and_no_static_token():
    ps_script = REPO_ROOT / "Start-GeminiPool.ps1"
    gate = _load_gate_module()
    text = ps_script.read_text(encoding="utf-8")
    assert not gate.scan_text("Start-GeminiPool.ps1", text)
    assert "RandomNumberGenerator" in text
    assert "ConvertTo-SecureString" in text
    assert "ConvertFrom-SecureString" in text
    assert "GPOOL_TOKEN" in text
    assert "CopyToken" in text
    assert "ShowToken" in text

    # Parse AST with Windows PowerShell to guarantee zero syntax errors
    cmd = (
        "$errs = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps_script}', [ref]$null, [ref]$errs); "
        "if ($errs -and $errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", cmd],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
