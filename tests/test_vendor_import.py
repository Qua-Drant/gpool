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


def test_setup_script_installs_editable_vendor_after_gpool():
    script = (REPO_ROOT / "scripts" / "setup.ps1").read_text(encoding="utf-8")
    gpool_idx = script.find('-e "${RepoRoot}[dev]"')
    vendor_idx = script.find("-e $VendorDir")
    assert gpool_idx != -1, "missing editable gpool install in setup.ps1"
    assert vendor_idx != -1, "missing editable vendor install in setup.ps1"
    assert vendor_idx > gpool_idx, (
        "editable vendor install must run after gpool[dev], otherwise pyproject.toml's "
        "direct-URL dependency overwrites it with a static site-packages copy"
    )
    vendor_line = next(ln for ln in script.splitlines() if "-e $VendorDir" in ln)
    assert "--no-deps" in vendor_line


def test_pyproject_pytest_pythonpath_includes_vendor():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pythonpath = data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("pythonpath", [])
    assert "vendor" in pythonpath
