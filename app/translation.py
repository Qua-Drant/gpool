"""Pure-text OpenAI Chat Completions prompt translation, sanitization, and compaction."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
import re
from typing import Any, Callable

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
_REMINDER_TAG_HINT_RE = re.compile(r"<(?:system-reminder|system-update)\b", re.I)
_MAX_CACHE_TEXT_LEN = 65536
TOOL_OUTPUT_KEEP_RECENT_ENV = "GPOOL_TOOL_OUTPUT_KEEP_RECENT"
TOOL_OUTPUT_MAX_CHARS_ENV = "GPOOL_TOOL_OUTPUT_MAX_CHARS"
_DEFAULT_TOOL_OUTPUT_KEEP_RECENT = 3
_DEFAULT_TOOL_OUTPUT_MAX_CHARS = 3600
_TOOL_OUTPUT_HEAD_CHARS = 1500
_TOOL_OUTPUT_TAIL_CHARS = 1500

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


class PromptBundle:
    """Translated prompt views with lazy cached evaluation for low-frequency fields."""

    __slots__ = (
        "prompt",
        "_minimal_prompt",
        "_minimal_builder",
        "_delta_prompt",
        "_prefix_key",
        "_delta_builder",
        "_full_key",
        "_full_key_builder",
    )

    def __init__(
        self,
        prompt: str,
        minimal_prompt: str = "",
        delta_prompt: str = "",
        prefix_key: str = "",
        full_key: str = "",
        *,
        _minimal_builder: Callable[[], str] | None = None,
        _delta_builder: Callable[[], tuple[str, str]] | None = None,
        _full_key_builder: Callable[[], str] | None = None,
    ) -> None:
        self.prompt = prompt
        self._minimal_prompt: str | None = None if _minimal_builder is not None else minimal_prompt
        self._minimal_builder = _minimal_builder
        self._delta_prompt: str | None = None if _delta_builder is not None else delta_prompt
        self._prefix_key: str | None = None if _delta_builder is not None else prefix_key
        self._delta_builder = _delta_builder
        self._full_key: str | None = None if _full_key_builder is not None else full_key
        self._full_key_builder = _full_key_builder

    @property
    def can_build_minimal(self) -> bool:
        return self._minimal_builder is not None or bool(self._minimal_prompt)

    @property
    def minimal_prompt(self) -> str:
        if self._minimal_prompt is None:
            builder = self._minimal_builder
            self._minimal_builder = None
            self._minimal_prompt = builder() if builder is not None else ""
        return self._minimal_prompt

    @minimal_prompt.setter
    def minimal_prompt(self, value: str) -> None:
        self._minimal_builder = None
        self._minimal_prompt = value

    def _ensure_delta(self) -> None:
        if self._delta_prompt is None or self._prefix_key is None:
            builder = self._delta_builder
            self._delta_builder = None
            if builder is not None:
                self._delta_prompt, self._prefix_key = builder()
            else:
                self._delta_prompt = self._delta_prompt or ""
                self._prefix_key = self._prefix_key or ""

    @property
    def delta_prompt(self) -> str:
        self._ensure_delta()
        return self._delta_prompt or ""

    @delta_prompt.setter
    def delta_prompt(self, value: str) -> None:
        self._ensure_delta()
        self._delta_prompt = value

    @property
    def prefix_key(self) -> str:
        self._ensure_delta()
        return self._prefix_key or ""

    @prefix_key.setter
    def prefix_key(self, value: str) -> None:
        self._ensure_delta()
        self._prefix_key = value

    @property
    def full_key(self) -> str:
        if self._full_key is None:
            builder = self._full_key_builder
            self._full_key_builder = None
            self._full_key = builder() if builder is not None else ""
        return self._full_key

    @full_key.setter
    def full_key(self, value: str) -> None:
        self._full_key_builder = None
        self._full_key = value

    def __repr__(self) -> str:
        return (
            f"PromptBundle(prompt_len={len(self.prompt)}, "
            f"minimal_cached={self._minimal_prompt is not None}, "
            f"delta_cached={self._delta_prompt is not None}, "
            f"full_key_cached={self._full_key is not None})"
        )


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


def _clean_system_chunk_impl(raw: str) -> tuple[str, str]:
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


@lru_cache(maxsize=64)
def _clean_system_chunk_cached(raw: str, filter_key: tuple[str, int, int] | None) -> tuple[str, str]:
    return _clean_system_chunk_impl(raw)


def _clean_system_chunk(
    raw: str,
    *,
    _filter_enabled: bool | None = None,
    _filter_key: tuple[str, int, int] | None = None,
) -> tuple[str, str]:
    if not raw:
        return "", ""
    if _filter_enabled is None:
        _filter_enabled = prompt_filter.is_enabled()
        _filter_key = prompt_filter.cache_key() if _filter_enabled else None
    if len(raw) <= _MAX_CACHE_TEXT_LEN and (not _filter_enabled or _filter_key is not None):
        return _clean_system_chunk_cached(raw, _filter_key)
    return _clean_system_chunk_impl(raw)


def _clean_user_text_no_plugin(text: str, strip_reminders: bool) -> str:
    if "<" not in text or not _REMINDER_TAG_HINT_RE.search(text):
        return text.strip()
    if strip_reminders:
        stripped = _REMINDER_BLOCK_RE.sub("", text).strip()
        if stripped:
            return stripped
        inner = [_mask_sys_paths(_DISCLAIMER_LINE_RE.sub("", m.group(1)).strip()) for m in _REMINDER_BLOCK_RE.finditer(text)]
        return "\n".join(p for p in inner if p)[:1200].strip()

    def _repl(match: re.Match) -> str:
        inner = _mask_sys_paths(_DISCLAIMER_LINE_RE.sub("", match.group(1)).strip())
        return f"[Context Note]\n{inner[:1800]}\n[/Context Note]" if inner else ""

    return _REMINDER_BLOCK_RE.sub(_repl, text).strip()


def _clean_user_text_impl(
    text: str,
    strip_reminders: bool,
    role: str,
    view: str,
    use_plugin: bool,
) -> str:
    cleaned = prompt_filter.filter_message(text, role=role, view=view) if use_plugin else text
    return _clean_user_text_no_plugin(cleaned, strip_reminders)


@lru_cache(maxsize=64)
def _clean_user_text_cached(
    text: str,
    strip_reminders: bool,
    role: str,
    view: str,
    filter_key: tuple[str, int, int] | None,
) -> str:
    return _clean_user_text_impl(text, strip_reminders, role, view, filter_key is not None)


def _clean_user_text(
    text: str,
    *,
    strip_reminders: bool,
    is_latest: bool,
    role: str = "user",
    _filter_enabled: bool | None = None,
    _filter_key: tuple[str, int, int] | None = None,
) -> str:
    if not text:
        return ""
    if _filter_enabled is None:
        _filter_enabled = prompt_filter.is_enabled()
        _filter_key = prompt_filter.cache_key() if _filter_enabled else None
    if not _filter_enabled:
        if "<" not in text:
            return text.strip()
        if len(text) <= _MAX_CACHE_TEXT_LEN:
            return _clean_user_text_cached(text, strip_reminders, "", "", None)
        return _clean_user_text_no_plugin(text, strip_reminders)

    view = "compact" if strip_reminders else ("latest" if is_latest else "full")
    if _filter_key is not None and len(text) <= _MAX_CACHE_TEXT_LEN:
        return _clean_user_text_cached(text, strip_reminders, role, view, _filter_key)
    return _clean_user_text_impl(text, strip_reminders, role, view, True)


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
    filter_enabled = prompt_filter.is_enabled()
    filter_key = prompt_filter.cache_key() if filter_enabled else None
    delta_parts: list[str] = []
    for idx in range(last_asst + 1, len(messages)):
        msg = messages[idx]
        role = (msg.get("role") or "user").lower()
        if role in ("system", "developer"):
            continue
        raw = _text_from_content(msg.get("content"))
        cleaned = _clean_user_text(
            raw,
            strip_reminders=False,
            is_latest=(idx == len(messages) - 1),
            role=role,
            _filter_enabled=filter_enabled,
            _filter_key=filter_key,
        )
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


def _env_nonneg_int(name: str, default: int) -> int:
    """Parse an integer env var: <=0 (including negative values) clamps to 0 (disabled); empty/invalid uses default."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(0, val)


def _truncate_earlier_tool_output(text: str, max_chars: int) -> str:
    n = len(text)
    if max_chars <= 0 or n <= max_chars:
        return text
    # Reserve space for "\n" + marker + "\n" using the upper-bound digit width of n (since omitted < n).
    est_marker_len = len(f"[earlier tool output truncated: {n} chars omitted]")
    budget = max_chars - est_marker_len - 2
    if budget < 2:
        return text
    keep = min(_TOOL_OUTPUT_HEAD_CHARS + _TOOL_OUTPUT_TAIL_CHARS, budget)
    head_len = min(_TOOL_OUTPUT_HEAD_CHARS, keep // 2)
    tail_len = min(_TOOL_OUTPUT_TAIL_CHARS, keep - head_len)
    omitted = n - head_len - tail_len
    if head_len <= 0 or tail_len <= 0 or omitted <= 0:
        return text
    marker = f"[earlier tool output truncated: {omitted} chars omitted]"
    out = f"{text[:head_len]}\n{marker}\n{text[-tail_len:]}"
    if len(out) > max_chars or len(out) >= n:
        return text
    return out


def messages_to_prompt(messages: list[dict[str, Any]]) -> PromptBundle:
    sys_chunks: list[str] = []
    env_snippets: list[str] = []
    full_turns: list[str] = []
    raw_turns: list[tuple[str, str, str, str, str, bool]] = []

    keep_recent = _env_nonneg_int(TOOL_OUTPUT_KEEP_RECENT_ENV, _DEFAULT_TOOL_OUTPUT_KEEP_RECENT)
    max_tool_chars = _env_nonneg_int(TOOL_OUTPUT_MAX_CHARS_ENV, _DEFAULT_TOOL_OUTPUT_MAX_CHARS)
    filter_enabled = prompt_filter.is_enabled()
    filter_key = prompt_filter.cache_key() if filter_enabled else None

    last_user_idx = -1
    tool_indices: list[int] = []
    for i, m in enumerate(messages):
        r = (m.get("role") or "").lower()
        if r == "user":
            last_user_idx = i
        elif r in ("tool", "function"):
            tool_indices.append(i)

    truncatable_tool_indices: set[int] = (
        set(tool_indices[:-keep_recent])
        if keep_recent > 0 and max_tool_chars > 0 and len(tool_indices) > keep_recent
        else set()
    )

    for idx, msg in enumerate(messages):
        role = (msg.get("role") or "user").lower()
        raw_text = _text_from_content(msg.get("content"))
        if role in ("system", "developer"):
            cleaned_sys, env_info = _clean_system_chunk(
                raw_text,
                _filter_enabled=filter_enabled,
                _filter_key=filter_key,
            )
            if cleaned_sys:
                sys_chunks.append(cleaned_sys)
            if env_info:
                env_snippets.append(env_info)
            continue

        label = _ROLE_LABELS.get(role, f"[{role.capitalize()}]")
        is_latest = idx == last_user_idx
        text_full = _clean_user_text(
            raw_text,
            strip_reminders=False,
            is_latest=is_latest,
            role=role,
            _filter_enabled=filter_enabled,
            _filter_key=filter_key,
        )

        tool_calls = msg.get("tool_calls")
        call_text = ""
        if tool_calls:
            rendered = [
                f"{(tc or {}).get('function', {}).get('name', 'unknown')}({(tc or {}).get('function', {}).get('arguments', '')})"
                for tc in tool_calls
            ]
            call_text = "[completed tool call: " + "; ".join(rendered) + "]"
            text_full = f"{text_full}\n{call_text}".strip() if text_full else call_text

        tool_name = ""
        truncate_tool = False
        if role in ("tool", "function"):
            tool_name = str(msg.get("name") or msg.get("tool_call_id") or "tool")
            truncate_tool = idx in truncatable_tool_indices
            if truncate_tool and len(text_full) > max_tool_chars:
                text_full = _truncate_earlier_tool_output(text_full, max_tool_chars)
            text_full = f"({tool_name})\n{text_full}".strip()

        if text_full or tool_calls:
            full_turns.append(f"{label}\n{text_full}")
        raw_turns.append((role, label, raw_text, call_text, tool_name, truncate_tool))

    full_sections = list(full_turns)
    if sys_chunks:
        full_sections.insert(0, "[Workspace Context]\n" + "\n\n".join(dict.fromkeys(sys_chunks)))

    prompt = "\n\n".join(full_sections).strip() or "(empty conversation)"
    msgs_snapshot = list(messages)

    def _build_minimal() -> str:
        mini_turns: list[str] = []
        mini_filter_enabled = prompt_filter.is_enabled()
        mini_filter_key = prompt_filter.cache_key() if mini_filter_enabled else None
        for role, label, raw_text, call_text, tool_name, truncate_tool in raw_turns:
            text_mini = _clean_user_text(
                raw_text,
                strip_reminders=True,
                is_latest=False,
                role=role,
                _filter_enabled=mini_filter_enabled,
                _filter_key=mini_filter_key,
            )
            if call_text:
                text_mini = f"{text_mini}\n{call_text}".strip() if text_mini else call_text
            if tool_name:
                if truncate_tool and len(text_mini) > max_tool_chars:
                    text_mini = _truncate_earlier_tool_output(text_mini, max_tool_chars)
                text_mini = f"({tool_name})\n{text_mini}".strip()
            if text_mini or call_text:
                mini_turns.append(f"{label}\n{text_mini}")
        mini_sections = mini_turns or list(full_turns)
        if env_snippets:
            mini_sections.insert(0, f"[Workspace Environment]\n{env_snippets[-1]}")
        return "\n\n".join(mini_sections).strip() or prompt

    return PromptBundle(
        prompt=prompt,
        _minimal_builder=_build_minimal,
        _delta_builder=lambda: _extract_trailing_delta(msgs_snapshot),
        _full_key_builder=lambda: _turn_digest(msgs_snapshot),
    )
