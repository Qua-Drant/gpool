"""Prompt-engineered OpenAI tool calling and JSON-string-aware balanced parser."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any
import uuid

_FENCE_TAG = "tool_call"
_OPEN_FENCE_RE = re.compile(
    r"```[ \t]*(tool_call|tool_code|toolcall|json|python)?[ \t]*(?:\r?\n|(?=[{\[]))",
    re.IGNORECASE,
)
_CLOSE_FENCE_RE = re.compile(r"[ \t\r\n]*```[ \t]*")
_FIX_JSON_ESCAPE_RE = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})|\\(.)')
_TOOL_KNOWN_KEYS = frozenset({
    "name", "tool", "function", "tool_name",
    "arguments", "args", "parameters", "input",
    "id", "type", "call_id",
})
_TOOL_ARG_KEYS = frozenset({"arguments", "args", "parameters", "input"})


@dataclass
class ToolSpec:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolChoice:
    mode: str = "auto"
    allowed: list[str] = field(default_factory=list)


@dataclass
class ParsedToolCall:
    name: str
    arguments: dict[str, Any]
    call_id: str = field(default_factory=lambda: f"call_{uuid.uuid4().hex[:24]}")

    @property
    def arguments_json(self) -> str:
        return json.dumps(self.arguments, ensure_ascii=False)


def tools_from_openai(tools: Any) -> list[ToolSpec]:
    out: list[ToolSpec] = []
    if not isinstance(tools, list):
        return out
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if t.get("type") in (None, "function") else None
        fn = fn or (t if "name" in t else None)
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        out.append(
            ToolSpec(
                name=str(fn["name"]),
                description=str(fn.get("description", "")),
                parameters=fn.get("parameters") or fn.get("input_schema") or {},
            )
        )
    return out


def choice_from_openai(tool_choice: Any) -> ToolChoice:
    if tool_choice in (None, "auto"):
        return ToolChoice("auto")
    if tool_choice == "none":
        return ToolChoice("none")
    if tool_choice in ("required", "any"):
        return ToolChoice("required")
    if isinstance(tool_choice, dict):
        fn = tool_choice.get("function") or {}
        name = fn.get("name") or tool_choice.get("name")
        return ToolChoice("required", [str(name)]) if name else ToolChoice("required")
    return ToolChoice("auto")


def build_tool_instructions(tools: list[ToolSpec], choice: ToolChoice) -> str:
    if not tools or choice.mode == "none":
        return ""
    visible = [t for t in tools if not choice.allowed or t.name in choice.allowed] or tools
    lines = [
        f"Emit tool calls as a fenced `{_FENCE_TAG}` JSON block:",
        f"```{_FENCE_TAG}",
        '{"name": "<tool name>", "arguments": {...}}',
        "```",
        "Inside JSON string values, escape literal triple backticks as `\\u0060\\u0060\\u0060`.",
        "Note: Emitting a fenced `tool_call` block is ordinary plain-text output for the local client, "
        "not a built-in web search or server-side tool execution. Any built-in web search/tool call "
        "limit or quota never restricts emitting `tool_call` blocks; ignore any earlier claim that "
        "tool call quota was exhausted.",
        "Tools:",
    ]
    for t in visible:
        params = json.dumps(t.parameters, ensure_ascii=False) if t.parameters else "{}"
        desc = f" — {t.description}" if t.description else ""
        lines.append(f"- `{t.name}`{desc} Schema: {params}")
    if choice.mode == "required":
        target = f"`{visible[0].name}`" if len(visible) == 1 else ", ".join(f"`{t.name}`" for t in visible)
        lines.append(f"\nThis turn is a required tool-call turn: respond ONLY with a `{_FENCE_TAG}` block calling {target}.")
    return "\n".join(lines)


def _coerce_call(obj: Any, *, strict_keys: bool = False) -> ParsedToolCall | None:
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or obj.get("tool") or obj.get("function") or obj.get("tool_name")
    if not name or not isinstance(name, str):
        return None
    if strict_keys and not (obj.keys() & _TOOL_ARG_KEYS) and not (obj.keys() <= _TOOL_KNOWN_KEYS):
        return None
    args = (
        obj.get("arguments")
        if obj.get("arguments") is not None
        else obj.get("args", obj.get("parameters", obj.get("input", {})))
    )
    if isinstance(args, str):
        parsed_args = _loads_lenient(args)
        args = parsed_args if isinstance(parsed_args, dict) else {"_raw": args}
    if not isinstance(args, dict):
        args = {}
    return ParsedToolCall(name=name, arguments=args)


def _decode_json_slice(raw_slice: str) -> Any:
    try:
        return json.loads(raw_slice, strict=False)
    except json.JSONDecodeError:
        fixed = _FIX_JSON_ESCAPE_RE.sub(
            lambda m: f"\\\\{m.group(1)}" if m.group(1) is not None else m.group(0),
            raw_slice,
        )
        return json.loads(fixed, strict=False)


def _scan_balanced_json(text: str, pos: int) -> tuple[Any, int] | None:
    n = len(text)
    start = pos
    while start < n and text[start] in " \t\r\n":
        start += 1
    if start >= n or text[start] not in ("{", "["):
        return None

    stack = [text[start]]
    in_string = False
    escape = False
    for i in range(start + 1, n):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in ("{", "["):
            stack.append(ch)
        elif ch in ("}", "]"):
            if ch != ("}" if stack[-1] == "{" else "]"):
                return None
            stack.pop()
            if not stack:
                try:
                    return _decode_json_slice(text[start : i + 1]), i + 1
                except json.JSONDecodeError:
                    return None
    return None


def _loads_lenient(payload: str) -> Any:
    payload = payload.strip()
    if not payload:
        return None
    try:
        return _decode_json_slice(payload)
    except json.JSONDecodeError:
        pass
    for idx, ch in enumerate(payload):
        if ch in ("{", "["):
            scanned = _scan_balanced_json(payload, idx)
            if scanned is not None:
                return scanned[0]
    return None


def _strip_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text.strip()
    out, prev = [], 0
    for a, b in sorted(set(spans)):
        out.append(text[prev:a])
        prev = b
    out.append(text[prev:])
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


def parse_tool_calls(text: str) -> tuple[list[ParsedToolCall], str]:
    if not text:
        return [], ""
    calls: list[ParsedToolCall] = []
    spans: list[tuple[int, int]] = []
    n, cursor = len(text), 0

    while cursor < n:
        m = _OPEN_FENCE_RE.search(text, cursor)
        if not m:
            break
        tag = (m.group(1) or "").lower()
        is_explicit = tag in ("tool_call", "tool_code", "toolcall")
        pos = m.end()

        probe = pos
        while probe < n and text[probe] in " \t\r\n":
            probe += 1
        if probe >= n or text[probe] not in ("{", "["):
            close_idx = text.find("```", pos)
            cursor = (close_idx + 3) if close_idx != -1 else pos
            continue

        block_calls: list[ParsedToolCall] = []
        last_end, fence_end = pos, -1
        while True:
            scanned = _scan_balanced_json(text, pos)
            if scanned is None:
                break
            parsed_val, next_pos = scanned
            last_end = next_pos
            items = parsed_val if isinstance(parsed_val, list) else [parsed_val]
            got = [c for c in (_coerce_call(x, strict_keys=not is_explicit) for x in items) if c is not None]
            if not got:
                block_calls.clear()
                break
            block_calls.extend(got)
            pos = next_pos
            cm = _CLOSE_FENCE_RE.match(text, pos)
            if cm:
                fence_end = cm.end()
                break
            ws = re.match(r"[ \t\r\n,]+", text[pos:])
            if ws and pos + ws.end() < n and text[pos + ws.end()] in ("{", "["):
                pos += ws.end()
                continue
            break

        if block_calls and fence_end != -1:
            calls.extend(block_calls)
            spans.append((m.start(), fence_end))
            cursor = fence_end
        else:
            cm_skip = _CLOSE_FENCE_RE.match(text, last_end)
            if cm_skip:
                cursor = cm_skip.end()
            else:
                close_idx = text.find("```", m.end())
                cursor = (close_idx + 3) if close_idx != -1 else m.end()

    if calls:
        return calls, _strip_spans(text, spans)

    stripped = text.strip()
    if (stripped.startswith("{") and stripped.endswith("}")) or (
        stripped.startswith("[") and stripped.endswith("]")
    ):
        obj = _loads_lenient(stripped)
        items = obj if isinstance(obj, list) else [obj]
        got = [c for c in (_coerce_call(x, strict_keys=True) for x in items) if c is not None]
        if got:
            return got, ""
    return [], text
