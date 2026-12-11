"""OpenAI Chat Completions prompt translation, sanitization, compaction, and in-memory image pruning."""

from __future__ import annotations

from functools import lru_cache
import os
import re
from typing import Any

from . import prompt_filter
from .local_boundary import InboundImage, MAX_IMAGES_PER_REQUEST, parse_image_data_url

EARLIER_IMAGE_OMITTED = "[Earlier image omitted]"
_IMAGE_ONLY_PLACEHOLDER = "[Image attached]"

_ROLE_LABELS = {
    "system": "[Workspace Context]",
    "user": "[User]",
    "assistant": "[Assistant]",
    "tool": "[Tool Output]",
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
    """Translated prompt bundle with optional retained in-memory images."""

    __slots__ = ("prompt", "images")

    def __init__(self, prompt: str, images: tuple[InboundImage, ...] = ()) -> None:
        self.prompt = prompt
        self.images = tuple(images) if images else ()

    def __repr__(self) -> str:
        if self.images:
            return f"PromptBundle(prompt_len={len(self.prompt)}, images={len(self.images)})"
        return f"PromptBundle(prompt_len={len(self.prompt)})"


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


def _clean_system_chunk_impl(raw: str) -> str:
    if not raw or not raw.strip():
        return ""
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
    return "\n\n".join(dict.fromkeys(parts)).strip()


@lru_cache(maxsize=64)
def _clean_system_chunk_cached(raw: str, filter_key: tuple[str, int, int] | None) -> str:
    return _clean_system_chunk_impl(raw)


def _clean_system_chunk(
    raw: str,
    *,
    _filter_enabled: bool | None = None,
    _filter_key: tuple[str, int, int] | None = None,
) -> str:
    if not raw:
        return ""
    if _filter_enabled is None:
        _filter_enabled = prompt_filter.is_enabled()
        _filter_key = prompt_filter.cache_key() if _filter_enabled else None
    if len(raw) <= _MAX_CACHE_TEXT_LEN and (not _filter_enabled or _filter_key is not None):
        return _clean_system_chunk_cached(raw, _filter_key)
    return _clean_system_chunk_impl(raw)


def _clean_user_text_no_plugin(text: str) -> str:
    if "<" not in text or not _REMINDER_TAG_HINT_RE.search(text):
        return text.strip()

    def _repl(match: re.Match) -> str:
        inner = _mask_sys_paths(_DISCLAIMER_LINE_RE.sub("", match.group(1)).strip())
        return f"[Context Note]\n{inner[:1800]}\n[/Context Note]" if inner else ""

    return _REMINDER_BLOCK_RE.sub(_repl, text).strip()


def _clean_user_text_impl(
    text: str,
    role: str,
    view: str,
    use_plugin: bool,
) -> str:
    cleaned = prompt_filter.filter_message(text, role=role, view=view) if use_plugin else text
    return _clean_user_text_no_plugin(cleaned)


@lru_cache(maxsize=64)
def _clean_user_text_cached(
    text: str,
    role: str,
    view: str,
    filter_key: tuple[str, int, int] | None,
) -> str:
    return _clean_user_text_impl(text, role, view, filter_key is not None)


def _clean_user_text(
    text: str,
    *,
    is_latest: bool,
    role: str = "user",
    _filter_enabled: bool | None = None,
    _filter_key: tuple[str, int, int] | None = None,
    bypass_cache: bool = False,
) -> str:
    if not text:
        return ""
    if _filter_enabled is None:
        _filter_enabled = prompt_filter.is_enabled()
        _filter_key = prompt_filter.cache_key() if _filter_enabled else None
    if not _filter_enabled:
        if "<" not in text:
            return text.strip()
        if not bypass_cache and len(text) <= _MAX_CACHE_TEXT_LEN:
            return _clean_user_text_cached(text, "", "", None)
        return _clean_user_text_no_plugin(text)

    view = "latest" if is_latest else "full"
    if not bypass_cache and _filter_key is not None and len(text) <= _MAX_CACHE_TEXT_LEN:
        return _clean_user_text_cached(text, role, view, _filter_key)
    return _clean_user_text_impl(text, role, view, True)


def _content_has_images(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for part in content:
        if isinstance(part, InboundImage):
            return True
        if isinstance(part, dict):
            ptype = part.get("type")
            if ptype == "image" and isinstance(part.get("image"), InboundImage):
                return True
            if ptype == "image_url":
                return True
    return False


def _extract_user_content(content: Any, *, keep_images: bool) -> tuple[str, list[InboundImage]]:
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return str(content), []
    text_parts: list[str] = []
    images: list[InboundImage] = []
    for part in content:
        if isinstance(part, InboundImage):
            if keep_images:
                images.append(part)
            else:
                text_parts.append(EARLIER_IMAGE_OMITTED)
        elif isinstance(part, dict):
            ptype = part.get("type")
            if ptype == "image" and isinstance(part.get("image"), InboundImage):
                if keep_images:
                    images.append(part["image"])
                else:
                    text_parts.append(EARLIER_IMAGE_OMITTED)
            elif ptype == "image_url":
                if keep_images:
                    img_obj = part.get("image_url")
                    url = img_obj.get("url") if isinstance(img_obj, dict) else None
                    images.append(parse_image_data_url(url))
                else:
                    text_parts.append(EARLIER_IMAGE_OMITTED)
            elif part.get("text"):
                text_parts.append(str(part["text"]))
        elif part:
            text_parts.append(str(part))
    return "\n".join(text_parts), images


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
    full_turns: list[str] = []
    retained_images: list[InboundImage] = []

    keep_recent = _env_nonneg_int(TOOL_OUTPUT_KEEP_RECENT_ENV, _DEFAULT_TOOL_OUTPUT_KEEP_RECENT)
    max_tool_chars = _env_nonneg_int(TOOL_OUTPUT_MAX_CHARS_ENV, _DEFAULT_TOOL_OUTPUT_MAX_CHARS)
    filter_enabled = prompt_filter.is_enabled()
    filter_key = prompt_filter.cache_key() if filter_enabled else None

    last_user_idx = -1
    last_image_user_idx = -1
    tool_indices: list[int] = []
    for i, m in enumerate(messages):
        r = (m.get("role") or "").lower()
        if r == "user":
            last_user_idx = i
            if _content_has_images(m.get("content")):
                last_image_user_idx = i
        elif r == "tool":
            tool_indices.append(i)

    truncatable_tool_indices: set[int] = (
        set(tool_indices[:-keep_recent])
        if keep_recent > 0 and max_tool_chars > 0 and len(tool_indices) > keep_recent
        else set()
    )

    for idx, msg in enumerate(messages):
        role = (msg.get("role") or "user").lower()
        content = msg.get("content")
        if role in ("system", "developer"):
            raw_text = _text_from_content(content)
            cleaned_sys = _clean_system_chunk(
                raw_text,
                _filter_enabled=filter_enabled,
                _filter_key=filter_key,
            )
            if cleaned_sys:
                sys_chunks.append(cleaned_sys)
            continue

        label = _ROLE_LABELS.get(role, f"[{role.capitalize()}]")
        is_latest = idx == last_user_idx
        has_images = role == "user" and _content_has_images(content)
        msg_images: list[InboundImage] = []
        if has_images:
            keep_images = idx == last_image_user_idx
            raw_text, msg_images = _extract_user_content(content, keep_images=keep_images)
            if keep_images and msg_images:
                retained_images.extend(msg_images)
        else:
            raw_text = _text_from_content(content)

        text_full = _clean_user_text(
            raw_text,
            is_latest=is_latest,
            role=role,
            _filter_enabled=filter_enabled,
            _filter_key=filter_key,
            bypass_cache=has_images,
        )
        if msg_images and not text_full:
            text_full = _IMAGE_ONLY_PLACEHOLDER

        tool_calls = msg.get("tool_calls")
        if tool_calls:
            rendered = [
                f"{(tc or {}).get('function', {}).get('name', 'unknown')}({(tc or {}).get('function', {}).get('arguments', '')})"
                for tc in tool_calls
            ]
            call_text = "[completed tool call: " + "; ".join(rendered) + "]"
            text_full = f"{text_full}\n{call_text}".strip() if text_full else call_text

        if role == "tool":
            tool_name = str(msg.get("name") or msg.get("tool_call_id") or "tool")
            if idx in truncatable_tool_indices and len(text_full) > max_tool_chars:
                text_full = _truncate_earlier_tool_output(text_full, max_tool_chars)
            text_full = f"({tool_name})\n{text_full}".strip()

        if text_full or tool_calls:
            full_turns.append(f"{label}\n{text_full}")

    if len(retained_images) > MAX_IMAGES_PER_REQUEST:
        raise ValueError(f"At most {MAX_IMAGES_PER_REQUEST} images may be uploaded per request.")

    full_sections = list(full_turns)
    if sys_chunks:
        full_sections.insert(0, "[Workspace Context]\n" + "\n\n".join(dict.fromkeys(sys_chunks)))

    prompt = "\n\n".join(full_sections).strip() or "(empty conversation)"
    return PromptBundle(prompt=prompt, images=tuple(retained_images))
