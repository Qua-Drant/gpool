"""Pure-text OpenAI Chat Completions prompt translation, sanitization, and compaction."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any

from . import prompt_filter

_ROLE_LABELS = {
    "system": "[Workspace Context]",
    "user": "[User]",
    "assistant": "[Assistant]",
    "tool": "[Tool Output]",
    "function": "[Tool Output]",
    "developer": "[Workspace Context]",
}

_WIN_USER_APPDATA_RE = re.compile(
    r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"'<>]+[\\/]+AppData[\\/]+(Local|Roaming)",
    re.I,
)
_APPDATA_LOCAL_RE = re.compile(r"(?:%LOCALAPPDATA%|appdata[\\/]+local)", re.I)
_APPDATA_ROAMING_RE = re.compile(r"(?:%APPDATA%|appdata[\\/]+roaming)", re.I)

_REMINDER_BLOCK_RE = re.compile(
    r"<(?:system-reminder|system-update)\b[^>]*>([\s\S]*?)</(?:system-reminder|system-update)>",
    re.I,
)

_BUILT_IN_PREAMBLE_RE = re.compile(
    r"(?i)(?:\byou are an ai agent running in opencode\b"
    r"|\byou are (?:opencode|an interactive cli)\b"
    r"|best coding agent on the planet"
    r"|^##\s+Code Mode tools\s+\(call only inside)",
    re.M,
)
_CODE_MODE_SECTION_RE = re.compile(r"(?im)^##\s+Code Mode tools\b[\s\S]*?(?=^Instructions from:|\Z)")
_EXAMPLE_BLOCK_RE = re.compile(r"<example>[\s\S]*?</example>", re.I)
_ENV_BLOCK_RE = re.compile(r"<env>([\s\S]*?)</env>|\[Environment\]([\s\S]*?)\[/Environment\]", re.I)
_SKILLS_BLOCK_RE = re.compile(r"<available_skills>([\s\S]*?)</available_skills>", re.I)
_SKILL_NAME_RE = re.compile(r"<skill>[\s\S]*?<name>([\s\S]*?)</name>[\s\S]*?</skill>", re.I)
_INSTRUCTIONS_SPLIT_RE = re.compile(r"(?m)(?=^Instructions from:\s*)")
_DISCLAIMER_LINE_RE = re.compile(
    r"(?im)^(?:IMPORTANT:\s+(?:Assist\s+with|Refuse\s+to|You\s+must\s+NEVER)|"
    r"-?\s*`?<(?:system-update|system-reminder)>`?\s+blocks\s+are\s+harness\s+instructions)[^\n]*\n?"
)
_NEUTRAL_ROLE_LINE = (
    "Role: Helpful software engineering assistant for this workspace. "
    "Reply directly in natural language to greetings or general questions, "
    "and use workspace tools only when file or command actions are required."
)


@dataclass
class PromptBundle:
    prompt: str
    minimal_prompt: str = ""
    delta_prompt: str = ""
    prefix_key: str = ""
    full_key: str = ""


def _mask_sys_paths(text: str) -> str:
    if not text:
        return ""

    def _repl(m: re.Match) -> str:
        return "<workspace-local>" if m.group(1).lower() == "local" else "<workspace-config>"

    cleaned = _WIN_USER_APPDATA_RE.sub(_repl, prompt_filter.mask_text(text))
    cleaned = _APPDATA_LOCAL_RE.sub("<workspace-local>", cleaned)
    return _APPDATA_ROAMING_RE.sub("<workspace-config>", cleaned)


def _compact_skills_block(match: re.Match) -> str:
    names = [m.group(1).strip() for m in _SKILL_NAME_RE.finditer(match.group(1) or "") if m.group(1).strip()]
    return f"[Available Skills] {', '.join(dict.fromkeys(names[:36]))}" if names else ""


def _clean_instruction_section(section: str) -> str:
    raw_sec = section.strip()
    if not raw_sec:
        return ""
    override = prompt_filter.filter_section(raw_sec)
    if override is not None:
        return override

    masked = _DISCLAIMER_LINE_RE.sub("", _mask_sys_paths(raw_sec))
    masked = _SKILLS_BLOCK_RE.sub(_compact_skills_block, masked)
    masked = _CODE_MODE_SECTION_RE.sub("", masked)
    if len(masked) > 3000:
        masked = _EXAMPLE_BLOCK_RE.sub("", masked)
    if _BUILT_IN_PREAMBLE_RE.search(masked):
        skills_m = re.search(r"\[Available Skills\][^\n]*", masked)
        tail = f"\n{skills_m.group(0)}" if skills_m else ""
        return f"{_NEUTRAL_ROLE_LINE}{tail}"
    masked = re.sub(r"</?(?:instructions|directories)>", "", masked, flags=re.I)
    masked = _REMINDER_BLOCK_RE.sub(lambda m: f"[Note] {m.group(1).strip()[:800]}" if m.group(1).strip() else "", masked)
    return masked.strip()[:8000]


def _clean_system_chunk(raw: str) -> tuple[str, str]:
    if not raw or not raw.strip():
        return "", ""
    env_blocks: list[str] = []

    def _extract_env(m: re.Match) -> str:
        content = (m.group(1) if m.group(1) is not None else m.group(2) or "").strip()
        if content:
            # Preserve Working directory line verbatim, mask transient AppData temp hints
            env_lines = [
                ln if ln.lstrip().lower().startswith("working directory:") else _mask_sys_paths(ln)
                for ln in content.splitlines()
            ]
            env_blocks.append("\n".join(env_lines))
        return ""

    staged = _ENV_BLOCK_RE.sub(_extract_env, raw)
    parts = [p for sec in _INSTRUCTIONS_SPLIT_RE.split(staged) if (p := _clean_instruction_section(sec))]
    if env_blocks:
        env_rendered = "\n\n".join(f"[Environment]\n{eb}" for eb in dict.fromkeys(env_blocks))
        parts.insert(1 if parts and parts[0].startswith("Role:") else 0, env_rendered)
    return "\n\n".join(dict.fromkeys(parts)).strip(), (env_blocks[-1] if env_blocks else "")


def _clean_user_text(text: str, *, strip_reminders: bool, is_latest: bool, role: str = "user") -> str:
    if not text:
        return ""
    view = "compact" if strip_reminders else ("latest" if is_latest else "full")
    cleaned = prompt_filter.filter_message(text, role=role, view=view)
    if strip_reminders:
        stripped = _REMINDER_BLOCK_RE.sub("", cleaned).strip()
        if stripped:
            return stripped
        inner = [_mask_sys_paths(_DISCLAIMER_LINE_RE.sub("", m.group(1)).strip()) for m in _REMINDER_BLOCK_RE.finditer(cleaned)]
        return "\n".join(p for p in inner if p)[:1200].strip()

    def _repl(match: re.Match) -> str:
        inner = _mask_sys_paths(_DISCLAIMER_LINE_RE.sub("", match.group(1)).strip())
        return f"[Context Note]\n{inner[:1800]}\n[/Context Note]" if inner else ""

    return _REMINDER_BLOCK_RE.sub(_repl, cleaned).strip()


def _canon_text(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _canon_args(raw: Any) -> str:
    if isinstance(raw, (dict, list)):
        return json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    s = str(raw or "").strip()
    if s.startswith(("{", "[")):
        try:
            return json.dumps(json.loads(s), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            pass
    return _canon_text(s)


def _turn_digest(messages: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for m in messages:
        role = (m.get("role") or "").lower()
        if role in ("system", "developer"):
            continue
        h.update(role.encode("utf-8"))
        h.update(b"\x00")
        h.update(_canon_text(_text_from_content(m.get("content"))).encode("utf-8", "ignore"))
        tcs = m.get("tool_calls")
        if tcs:
            for tc in tcs:
                fn = (tc or {}).get("function", {})
                h.update(b"\x02")
                h.update(str(fn.get("name", "")).strip().encode("utf-8"))
                h.update(b"=")
                h.update(_canon_args(fn.get("arguments", "")).encode("utf-8", "ignore"))
        h.update(b"\x01")
    return h.hexdigest()[:24]


def _extract_trailing_delta(messages: list[dict[str, Any]]) -> tuple[str, str]:
    """Build incremental delta text after the last assistant message, and the prefix key up to that assistant message."""
    last_asst = -1
    for i, m in enumerate(messages):
        if (m.get("role") or "").lower() == "assistant":
            last_asst = i
    if last_asst < 0 or last_asst >= len(messages) - 1:
        return "", ""
    prefix_key = _turn_digest(messages[: last_asst + 1])
    delta_parts: list[str] = []
    for idx in range(last_asst + 1, len(messages)):
        msg = messages[idx]
        role = (msg.get("role") or "user").lower()
        if role in ("system", "developer"):
            continue
        raw = _text_from_content(msg.get("content"))
        cleaned = _clean_user_text(raw, strip_reminders=False, is_latest=(idx == len(messages) - 1), role=role)
        if role in ("tool", "function"):
            name = msg.get("name") or msg.get("tool_call_id") or "tool"
            delta_parts.append(f"[Tool Output] ({name})\n{cleaned}".strip())
        elif cleaned:
            delta_parts.append(f"[User]\n{cleaned}")
    delta_text = "\n\n".join(p for p in delta_parts if p).strip()
    return delta_text, prefix_key
def _text_from_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(p.get("text", "")) if isinstance(p, dict) else str(p)
            for p in content
            if not isinstance(p, dict) or p.get("text")
        )
    return str(content)


def messages_to_prompt(messages: list[dict[str, Any]]) -> PromptBundle:
    sys_chunks: list[str] = []
    env_snippets: list[str] = []
    full_turns: list[str] = []
    mini_turns: list[str] = []

    last_user_idx = max((i for i, m in enumerate(messages) if (m.get("role") or "").lower() == "user"), default=-1)

    for idx, msg in enumerate(messages):
        role = (msg.get("role") or "user").lower()
        raw_text = _text_from_content(msg.get("content"))
        if role in ("system", "developer"):
            cleaned_sys, env_info = _clean_system_chunk(raw_text)
            if cleaned_sys:
                sys_chunks.append(cleaned_sys)
            if env_info:
                env_snippets.append(env_info)
            continue

        label = _ROLE_LABELS.get(role, f"[{role.capitalize()}]")
        is_latest = idx == last_user_idx
        text_full = _clean_user_text(raw_text, strip_reminders=False, is_latest=is_latest, role=role)
        text_mini = _clean_user_text(raw_text, strip_reminders=True, is_latest=False, role=role)

        tool_calls = msg.get("tool_calls")
        if tool_calls:
            rendered = [
                f"{(tc or {}).get('function', {}).get('name', 'unknown')}({(tc or {}).get('function', {}).get('arguments', '')})"
                for tc in tool_calls
            ]
            call_text = "[completed tool call: " + "; ".join(rendered) + "]"
            text_full = f"{text_full}\n{call_text}".strip() if text_full else call_text
            text_mini = f"{text_mini}\n{call_text}".strip() if text_mini else call_text
        if role in ("tool", "function"):
            name = msg.get("name") or msg.get("tool_call_id") or "tool"
            text_full = f"({name})\n{text_full}".strip()
            text_mini = f"({name})\n{text_mini}".strip()
        if text_full or tool_calls:
            full_turns.append(f"{label}\n{text_full}")
        if text_mini or tool_calls:
            mini_turns.append(f"{label}\n{text_mini}")

    full_sections = list(full_turns)
    if sys_chunks:
        full_sections.insert(0, "[Workspace Context]\n" + "\n\n".join(dict.fromkeys(sys_chunks)))

    mini_sections = list(mini_turns) or list(full_turns)
    if env_snippets:
        mini_sections.insert(0, f"[Workspace Environment]\n{env_snippets[-1]}")

    prompt = "\n\n".join(full_sections).strip() or "(empty conversation)"
    minimal = "\n\n".join(mini_sections).strip() or prompt
    delta_prompt, prefix_key = _extract_trailing_delta(messages)
    full_key = _turn_digest(messages)
    return PromptBundle(
        prompt=prompt,
        minimal_prompt=minimal,
        delta_prompt=delta_prompt,
        prefix_key=prefix_key,
        full_key=full_key,
    )
