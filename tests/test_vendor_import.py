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

    # Runtime dependency slimming: httpx moves to [dev], uvicorn drops [standard] extras, loguru removed
    assert not any(dep.lower().startswith("httpx") for dep in deps), deps
    assert any(dep.lower().startswith("httpx") for dep in dev_deps), dev_deps
    assert not any("uvicorn[standard]" in dep.lower() for dep in deps), deps
    assert any(dep.startswith("uvicorn>=") or dep.startswith("uvicorn==") for dep in deps), deps
    assert not any(dep.lower().startswith("loguru") for dep in deps), deps

    vendor_toml = tomllib.loads((REPO_ROOT / "vendor" / "pyproject.toml").read_text(encoding="utf-8"))
    vendor_deps = vendor_toml.get("project", {}).get("dependencies", [])
    assert not any(dep.lower().startswith("loguru") for dep in vendor_deps), vendor_deps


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


async def test_stage2b_vendor_slimming_permission_stubs_and_agpl_compliance():
    import ast
    import pytest

    import gemini_webapi
    from gemini_webapi import GeminiClient, constants, types as gw_types, utils as gw_utils
    from gemini_webapi.types import GeneratedImage, GeneratedMedia, GeneratedVideo, Image, Video
    from gemini_webapi.utils import (
        get_access_token,
        load_browser_cookies,
        local_transport,
        parsing as gw_parsing,
        rotate_1psidts,
        save_cookies,
        upload_file,
        upload_file_bytes,
    )

    # 1. Retired modules/directories remain absent
    for rel in (
        "vendor/gemini_webapi/components",
        "vendor/gemini_webapi/utils/decorators.py",
        "vendor/gemini_webapi/utils/research.py",
        "vendor/gemini_webapi/types/chathistory.py",
        "vendor/gemini_webapi/types/chatinfo.py",
        "vendor/gemini_webapi/types/gem.py",
        "vendor/gemini_webapi/types/research.py",
        "vendor/gemini_webapi/types/researchresult.py",
    ):
        assert not (REPO_ROOT / rel).exists(), f"Retired path still exists: {rel}"

    # 2. Retired symbols remain absent
    assert not hasattr(gemini_webapi, "ChatSession")
    for sym in (
        "start_chat",
        "reset_close_task",
        "start_auto_refresh",
        "start_activity_watchdog",
        "_quota_reset_hint",
        "_resolve_enum_model",
    ):
        assert not hasattr(GeminiClient, sym), f"GeminiClient.{sym} should be retired"
    for slot in ("_recent_chats", "_gems", "auto_close", "auto_refresh", "close_task", "refresh_task", "activity_task"):
        assert slot not in GeminiClient.__slots__, f"GeminiClient slot {slot} should be retired"
    for sym in ("Model", "warn_deprecated_model", "GEM_FLAG_INDEX"):
        assert not hasattr(constants, sym), f"constants.{sym} should be retired"
    for sym in ("Gem", "GemJar", "ChatInfo", "ChatTurn", "ChatHistory", "DeepResearchPlan", "DeepResearchDocument", "DeepResearchResult"):
        assert not hasattr(gw_types, sym), f"types.{sym} should be retired"
    for sym in ("parse_file_name", "_generate_random_name", "get_delta_by_fp_len", "get_clean_text", "get_rich_content_field", "running", "execute_with_retry"):
        assert not hasattr(gw_utils, sym), f"utils.{sym} should be retired"
    assert not hasattr(gw_parsing, "get_delta_by_fp_len")

    # 3. All 18 original fail-closed PermissionError stubs + 2 upload_file_bytes transport/proxy guards remain intact
    perm_raise_count = 0
    for py_file in sorted(VENDOR_PKG_DIR.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                fn = node.exc.func
                if isinstance(fn, ast.Name) and fn.id == "PermissionError":
                    perm_raise_count += 1
    assert perm_raise_count == 20, f"Expected all 20 PermissionError guards (18 stubs + 2 upload_file_bytes), found {perm_raise_count}"

    client = GeminiClient("psid", "ts")
    with pytest.raises(PermissionError):
        await client.generate_content("hi", files=["a.txt"])
    with pytest.raises(PermissionError):
        await client.generate_content("hi", gem="gem-1")
    with pytest.raises(PermissionError):
        await client.generate_content("hi", deep_research=True)
    with pytest.raises(PermissionError):
        async for _ in client.generate_content_stream("hi", files=["a.txt"]):
            pass
    with pytest.raises(PermissionError):
        await upload_file("foo.png", None, "push")  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        await upload_file(b"data", None, "push")  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        await upload_file_bytes(b"\x89PNG\r\n\x1a\n", "image/png", "a.png", transport=object(), push_id="p")  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        await upload_file_bytes(
            b"\x89PNG\r\n\x1a\n",
            "image/png",
            "a.png",
            transport=local_transport.SessionTransport(),
            push_id="p",
            proxy="http://127.0.0.1:18888",
        )
    with pytest.raises(PermissionError):
        load_browser_cookies()
    with pytest.raises(PermissionError):
        save_cookies({})
    with pytest.raises(PermissionError):
        await rotate_1psidts(object())  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        await get_access_token({"__Secure-1PSID": "p"}, proxy="http://127.0.0.1:8080")
    transport = local_transport.SessionTransport()
    with pytest.raises(PermissionError):
        await transport.request("GET", "https://example.com/")
    img = Image(url="https://example.com/a.png")
    with pytest.raises(PermissionError):
        await img.save()
    with pytest.raises(PermissionError):
        await img._perform_save(None, Path("."), "a.png", False)  # type: ignore[arg-type]
    gimg = GeneratedImage(url="https://example.com/b.png")
    with pytest.raises(PermissionError):
        await gimg._perform_save(None, Path("."), "b.png", False)  # type: ignore[arg-type]
    vid = Video(url="https://example.com/a.mp4")
    with pytest.raises(PermissionError):
        await vid.save()
    with pytest.raises(PermissionError):
        await vid._perform_save(None, Path("."), "a.mp4", False)  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        await Video._download_file(None, "https://example.com/a.mp4", Path("."), "a.mp4")  # type: ignore[arg-type]
    gvid = GeneratedVideo(url="https://example.com/b.mp4")
    with pytest.raises(PermissionError):
        await gvid._perform_save(None, Path("."), "b.mp4", False)  # type: ignore[arg-type]
    gmed = GeneratedMedia(url="https://example.com/c.mp4")
    with pytest.raises(PermissionError):
        await gmed._perform_save(None, Path("."), "c.mp4", False)  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        await GeneratedMedia._download_with_polling(None, "https://example.com/c.mp4", Path("."), "c.mp4", ".mp4", False, "video")  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        await GeneratedMedia._download_thumbnail(None, "https://example.com/c.jpg", Path("."), "c.jpg", False, "thumb")  # type: ignore[arg-type]

    # 4. AGPL-3.0 §5(a) notices on all modified vendor files, intact vendor/LICENSE, updated THIRD_PARTY_NOTICES.md
    modified_vendor_files = (
        "vendor/gemini_webapi/__init__.py",
        "vendor/gemini_webapi/client.py",
        "vendor/gemini_webapi/constants.py",
        "vendor/gemini_webapi/exceptions.py",
        "vendor/gemini_webapi/types/__init__.py",
        "vendor/gemini_webapi/types/availablemodel.py",
        "vendor/gemini_webapi/types/candidate.py",
        "vendor/gemini_webapi/types/image.py",
        "vendor/gemini_webapi/types/modeloutput.py",
        "vendor/gemini_webapi/types/video.py",
        "vendor/gemini_webapi/utils/__init__.py",
        "vendor/gemini_webapi/utils/get_access_token.py",
        "vendor/gemini_webapi/utils/load_browser_cookies.py",
        "vendor/gemini_webapi/utils/local_transport.py",
        "vendor/gemini_webapi/utils/logger.py",
        "vendor/gemini_webapi/utils/parsing.py",
        "vendor/gemini_webapi/utils/rotate_1psidts.py",
        "vendor/gemini_webapi/utils/upload_file.py",
    )
    for rel in modified_vendor_files:
        head = "\n".join((REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()[:12])
        assert "AGPL-3.0 §5(a)" in head, f"Missing AGPL-3.0 §5(a) header in {rel}"

    license_text = (REPO_ROOT / "vendor" / "LICENSE").read_text(encoding="utf-8")
    assert "GNU AFFERO GENERAL PUBLIC LICENSE" in license_text
    assert len(license_text.splitlines()) == 661

    notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for date_marker in ("2026-12-09", "2026-12-10", "2026-12-11"):
        assert date_marker in notices
    assert "Stage 2B" in notices and "loguru" in notices
