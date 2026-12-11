"""Regression tests ensuring the checkout's vendored gemini_webapi wins over any stale site-packages copy."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR_PKG_DIR = (REPO_ROOT / "vendor" / "gemini_webapi").resolve()


def _make_stale_shadow(root: Path, *, body: str = "") -> Path:
    pkg = root / "gemini_webapi"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(body or 'STALE = True\n', encoding="utf-8")
    (pkg / "constants.py").write_text("# stale copy without MODEL_TOOL_FLAGS\n", encoding="utf-8")
    (pkg / "client.py").write_text("# stale copy without is_error_card\n", encoding="utf-8")
    return root


def _env_with_shadow(shadow: Path) -> dict[str, str]:
    env = dict(os.environ)
    # Put the fake stale package ahead of site-packages without adding vendor/.
    env["PYTHONPATH"] = str(shadow)
    return env


def test_app_import_prefers_checkout_vendor_over_stale_shadow(tmp_path: Path):
    shadow = _make_stale_shadow(tmp_path)
    code = (
        "import json, app, gemini_webapi, gemini_webapi.constants as c, gemini_webapi.client as cl; "
        "print(json.dumps({"
        "'file': gemini_webapi.__file__, "
        "'has_tool_flags': hasattr(c, 'MODEL_TOOL_FLAGS'), "
        "'has_error_card': hasattr(cl, 'is_error_card')"
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(REPO_ROOT),
        env=_env_with_shadow(shadow),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    info = json.loads(proc.stdout.strip())
    imported = Path(info["file"]).resolve()
    assert imported.is_relative_to(VENDOR_PKG_DIR), f"loaded stale copy: {imported}"
    assert info["has_tool_flags"] is True
    assert info["has_error_card"] is True


def test_offline_probe_uses_checkout_vendor_even_with_stale_shadow(tmp_path: Path):
    shadow = _make_stale_shadow(
        tmp_path,
        body='raise RuntimeError("stale site-packages gemini_webapi was imported")\n',
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "app", "--offline-probe"],
        cwd=str(REPO_ROOT),
        env=_env_with_shadow(shadow),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout.strip())
    assert data["production_mode_with_missing_cookies"] is True


def test_pyproject_packages_vendor_directly_without_direct_url_and_slims_deps():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data.get("project", {}).get("dependencies", [])
    dev_deps = data.get("project", {}).get("optional-dependencies", {}).get("dev", [])
    hatch_meta = data.get("tool", {}).get("hatch", {}).get("metadata", {})
    wheel_packages = data.get("tool", {}).get("hatch", {}).get("build", {}).get("targets", {}).get("wheel", {}).get("packages", [])

    # Root-cause fix: no direct URL gemini-webapi dependency that can overwrite vendor/ in site-packages
    assert not any("gemini-webapi" in dep.lower() or "@" in dep for dep in deps), deps
    assert not hatch_meta.get("allow-direct-references"), hatch_meta
    assert "app" in wheel_packages
    assert "vendor/gemini_webapi" in wheel_packages

    # Runtime dependency slimming: httpx moves to [dev], uvicorn drops [standard] extras
    assert not any(dep.lower().startswith("httpx") for dep in deps), deps
    assert any(dep.lower().startswith("httpx") for dep in dev_deps), dev_deps
    assert not any("uvicorn[standard]" in dep.lower() for dep in deps), deps
    assert any(dep.startswith("uvicorn>=") or dep.startswith("uvicorn==") for dep in deps), deps


def test_setup_script_single_step_install_and_legacy_vendor_cleanup():
    setup_path = REPO_ROOT / "scripts" / "setup.ps1"
    script = setup_path.read_text(encoding="utf-8")

    # Single-step editable install of gpool[dev], no legacy two-step -e $VendorDir workaround
    assert '-e "${RepoRoot}[dev]"' in script
    assert "-e $VendorDir" not in script

    # Must detect and safely uninstall any legacy standalone gemini-webapi distribution before installing
    uninstall_idx = script.find("pip uninstall")
    install_idx = script.find('-e "${RepoRoot}[dev]"')
    assert uninstall_idx != -1, "setup.ps1 must uninstall legacy standalone gemini-webapi distribution when present"
    assert "gemini-webapi" in script[uninstall_idx : uninstall_idx + 120]
    assert uninstall_idx < install_idx

    # Deterministic Windows PowerShell 5.1 AST syntax verification
    cmd = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$errs = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile($env:GPOOL_TEST_SETUP_SCRIPT, [ref]$null, [ref]$errs); "
        "if ($errs -and $errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    env = dict(os.environ)
    env["GPOOL_TEST_SETUP_SCRIPT"] = str(setup_path)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", cmd],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_ci_workflow_is_zero_credential_offline_windows_py312():
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_path.is_file(), "missing .github/workflows/ci.yml"
    text = ci_path.read_text(encoding="utf-8")

    assert "push:" in text and "pull_request:" in text
    assert "contents: read" in text
    assert "persist-credentials: false" in text
    assert "write" not in text.lower().split("permissions:", 1)[1].splitlines()[1]
    assert "runs-on: windows-latest" in text
    assert '"3.12"' in text or "'3.12'" in text
    assert '-e ".[dev]"' in text
    assert "-e .\\vendor" not in text and "-e ./vendor" not in text
    assert "gemini_webapi.__file__" in text
    assert "pytest -q" in text
    assert "python -B -m app --offline-probe" in text
    assert "python scripts/check_sanitized.py" in text
    assert "Start-GeminiPool.ps1" in text and "scripts/setup.ps1" in text
    assert "secrets." not in text


def test_readmes_document_single_step_install_and_prompt_filter_hot_reload():
    en = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    zh = (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")

    for doc in (en, zh):
        assert "--no-deps -e .\\vendor" not in doc
        assert '-e ".[dev]"' in doc

    # S1: edits to the configured plugin file hot-reload on next request; restart only when changing env var path
    assert "restart `gpool` after edits" not in en
    assert "next request" in en and "GPOOL_PROMPT_FILTER" in en
    assert "修改插件后需重启网关" not in zh
    assert "下一次请求自动热生效" in zh and "仅切换环境变量路径时需重启" in zh


def test_pyproject_pytest_pythonpath_includes_vendor():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pythonpath = data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("pythonpath", [])
    assert "vendor" in pythonpath
