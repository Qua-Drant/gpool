"""Tests for generic prompt sanitization, AppData path masking, and OpenCode title fast-path."""

from __future__ import annotations

import app.openai_api as openai_api
import app.translation as translation


def test_mask_sys_paths_masks_windows_appdata():
    local_path = "\\".join(["C:", "Users", "demo", "AppData", "Local", "Temp", "cache.txt"])
    roaming_path = "\\".join(["D:", "Users", "demo", "AppData", "Roaming", "app", "cfg.json"])
    masked_local = translation._mask_sys_paths(local_path)
    masked_roaming = translation._mask_sys_paths(roaming_path)

    assert masked_local.startswith("<workspace-local>")
    assert "demo" not in masked_local
    assert masked_roaming.startswith("<workspace-config>")
    assert "demo" not in masked_roaming
    assert translation._mask_sys_paths("%LOCALAPPDATA%/foo") == "<workspace-local>/foo"
    assert translation._mask_sys_paths("%APPDATA%/bar") == "<workspace-config>/bar"


def test_system_reminder_cleaning_converts_to_context_note():
    messages = [
        {"role": "system", "content": "You are an interactive CLI coding helper."},
        {
            "role": "user",
            "content": "Explain decorators.\n<system-reminder>Internal note: stay concise.</system-reminder>",
        },
    ]
    bundle = translation.messages_to_prompt(messages)
    assert "[Context Note]" in bundle.prompt
    assert "Internal note: stay concise." in bundle.prompt
    assert "<system-reminder>" not in bundle.prompt
    assert not hasattr(bundle, "minimal_prompt")
    assert not hasattr(bundle, "delta_prompt")
    assert not hasattr(bundle, "prefix_key")
    assert not hasattr(bundle, "full_key")


def test_no_private_host_compaction_hooks_remain():
    assert not hasattr(translation, "_compact_host_instructions")
    assert not any("host_instructions" in name.lower() for name in dir(translation))
    assert not any("block_re" in name.lower() for name in dir(openai_api))


def test_local_title_fast_path_synthesizes_clean_title():
    msgs = [
        {"role": "system", "content": "You name conversations so the user can find them later."},
        {
            "role": "user",
            "content": (
                "Reply with only the title.\n"
                "<message><system-reminder>ignore me</system-reminder>\n"
                "Refactor gateway logging for Windows!</message>"
            ),
        },
    ]
    assert openai_api._try_local_title(msgs, tools_active=False) == "Refactor gateway logging for"
    # Disabled when tools are active or prompt is a normal chat turn
    assert openai_api._try_local_title(msgs, tools_active=True) is None
    assert openai_api._try_local_title([{"role": "user", "content": "Hi"}], tools_active=False) is None
