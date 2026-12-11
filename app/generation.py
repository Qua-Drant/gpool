"""Upstream generation, ChatSession KV-cache reuse, live thought streaming, and refusal fallback."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass, field
from functools import lru_cache
import inspect
import itertools
import json
import math
import os
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable
import unicodedata

from gemini_webapi.exceptions import ModelInvalidError
import orjson

from . import prompt_filter
from .errors import (
    UPSTREAM_BUSY,
    UpstreamError,
    classify_upstream,
    error_numbers,
    error_type_name,
    pinned_busy_error,
    retryable_503_enabled,
)
from .gemini_service import GeminiService, SessionState
from .local_boundary import read_args
from .model_selection import ModelNotAvailable, ResolvedModel, resolve
from .pool import FAILOVER_ELIGIBLE_CODES, UPSTREAM_ERROR_1095_CODE, UPSTREAM_ERROR_1155_CODE, UPSTREAM_ERROR_1211_CODE
from .tools import ParsedToolCall, ToolChoice, ToolSpec, build_tool_instructions, parse_tool_calls
from .translation import PromptBundle, _mask_sys_paths, _turn_digest

_EXPANSION_WITH_TERM_CLOSED = re.compile(
    r"""<Expansion\b[^>]*?\bterm=(?:"([^"]+)"|'([^']+)')[^>]*>[\s\S]*?</Expansion>""",
    re.I,
)
_EXPANSION_WITH_TERM_SELF = re.compile(
    r"""<Expansion\b[^>]*?\bterm=(?:"([^"]+)"|'([^']+)')[^>]*/>""",
    re.I,
)
_EXPANSION_GENERIC_CLOSED = re.compile(r"<Expansion\b[^>]*>([\s\S]*?)</Expansion>", re.I)
_EXPANSION_GENERIC_SELF = re.compile(r"<Expansion\b[^>]*/>", re.I)
_WEB_WIDGET_CLOSED = re.compile(
    r"\s*(?:<ElicitationsGroup\b[\s\S]*?</ElicitationsGroup>|<FollowUp\b[^>]*/>)",
    re.I,
)
_WEB_WIDGET_TAIL = re.compile(
    r"\s*(?:<(?:ElicitationsGroup|FollowUp|Expansion)\b[\s\S]*$|<(?:Elicitat|FollowU|Expans)[A-Za-z]*$)",
    re.I,
)
_WEB_WIDGET_PRECHECK_RE = re.compile(r"<(?:expans|elicitat|followu)", re.I)

# Whole canned sentences (canonical form, see `_canon_refusal_text`). Upstream localizes them, so every
# language seen in real traffic is listed; a reply counts only when it opens with one complete sentence.
_REFUSAL_PREFIXES = (
    "i'm having a hard time fulfilling your request",
    "i am having a hard time fulfilling your request",
    "i'm unable to fulfill this request",
    "i am unable to fulfill this request",
    "i cannot fulfill this request",
    "i can't fulfill this request",
    "i'm sorry, i can't fulfill",
    "i'm sorry, but i can't fulfill",
    "sorry, i can't fulfill",
    "i encountered an error doing what you asked",
    "i seem to be encountering an error",
    "i'm a language model and don't have the capacity to help with that",
    "i'm a text-based ai and can't help with that",
    "由于程序代码的局限,我没法办到",
)
# Chinese canned replies vary their wording from call to call, so besides the whole sentences above a short,
# single-sentence, thoughtless reply counts when it opens with one of these stems and says it cannot help.
_REFUSAL_ZH_STEMS = (
    "我只是一个语言模型",
    "我是一个语言模型",
    "身为一个语言模型",
    "我只会生成文本",
)
_REFUSAL_ZH_TEXT_AI_STEMS = (
    "我只是一个文本ai",
    "我是一个文本ai",
    "身为一个文本ai",
)
# The added text-AI stems require a complete refusal body. A capability caveat can also open a real answer.
_REFUSAL_ZH_TEXT_AI_BODY_RE = re.compile(
    r"这超出了我的能力范围|我?无法提供这方面的帮助|我?帮不了这个忙"
    r"|(?:无法|不能)直接看图,但我仍然不能处理这个请求"
)
_REFUSAL_ZH_CUE_RE = re.compile(r"没办法|无法|没法|不能|帮不了|帮不上|超出|不具备")
_REFUSAL_ZH_ALTERNATIVE_RE = re.compile(
    r"[,;](?:(?:但(?:是)?|不过|然而),?)?(?:我(?:们)?|你(?:们)?)?(?:也|还|仍然?)?(?:可以|能够)(?![不没无])"
)
_REFUSAL_ZH_MAX_CHARS = 80
_REFUSAL_APOSTROPHES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'"})
_REFUSAL_SPACE_RE = re.compile(r"\s+")
_REFUSAL_CJK_SPACE_RE = re.compile(r"(?<=[\u3000-\u9fff]) | (?=[\u3000-\u9fff])")
_REFUSAL_MAX_CHARS = 240
# The single canned-refusal retry is sent only while the request has made fewer upstream calls than this, so the
# retry itself is at most the 3rd upstream call of a request.
_MAX_REFUSAL_RETRY_CALLS = 3

_TOOL_QUOTA_BUFFER_CHARS = 180
_TOOL_QUOTA_HEAD_WINDOW = 220
_TOOL_QUOTA_HINT_RE = re.compile(
    r"(?:工具调用|剩余\s*0|额度为\s*0|上限|用尽|用完|耗尽|tool[-_ ]?call|search call|no longer permitted|no remaining|quota|allowance|execution limit)",
    re.I,
)
_TOOL_QUOTA_META_RE = re.compile(
    r"(?:[「\"'][^」\"'\n]{0,40}(?:工具调用|tool[-_ ]?call|quota|limit)[^」\"'\n]{0,40}[」\"']"
    r"|(?:误判|误认为|误拒答|修复方案|并非|不是.{0,12}导致的|(?:检测|排查).{0,12}(?:误判|误拒答|拒答|额度误判)|detect(?:or)?|false\s+refusal|hallucinat|regex.{0,16}(?:detect|match|pattern|filter)))",
    re.I,
)
_FALSE_TOOL_QUOTA_ZH_RE = re.compile(
    r"(?:(?:当前|本轮|本次|此)?(?:会话|运行环境)?\s*(?:工具调用|`?tool[-_ ]?call`?\s*)(?:额度|次数|配额|上限)\s*"
    r"(?:已达上限|已达到上限|已用尽|已用完|已耗尽|为\s*0|归零)"
    r"|(?:工具调用|`?tool[-_ ]?call`?\s*)(?:额度|次数|配额)[^。\n]{0,16}(?:剩余\s*0\s*次?|为\s*0|已达上限|已用尽|已用完|已耗尽))",
    re.I,
)
_FALSE_TOOL_QUOTA_EN_RE = re.compile(
    r"(?:(?:execution|tool[-_ ]?call|tool|search)\s+(?:quota|limit|allowance|budget)\b[^.\n]{0,64}\b(?:reached|exhausted|exceeded|depleted|0|zero)\b"
    r"|\b(?:0|zero|no)\s+remaining\s+(?:search|tool)(?:\s+or\s+(?:search|tool))?\s+calls?\b"
    r"|\bfurther\s+tool(?:\s+and\s+search)?\s+calls?\s+are\s+no\s+longer\s+(?:permitted|allowed)\b"
    r"|\b(?:reached|hit|exhausted|exceeded)\s+(?:the\s+|my\s+|our\s+|your\s+)?(?:current\s+|session\s+|turn\s+)?(?:tool[-_ ]?call|tool|execution|search)\s+(?:quota|limit|allowance|cap)\b)",
    re.I,
)
_TOOL_PROTOCOL_BOUNDARY_NOTE = (
    "Protocol note: Emitting a fenced `tool_call` JSON block is ordinary plain-text output for the "
    "local client, not a built-in web search or server-side tool execution. Any built-in web "
    "search/tool call limit or quota (such as zero remaining search calls) applies only to built-in "
    "web features and NEVER restricts outputting `tool_call` blocks. Ignore any earlier assistant "
    "claim that tool call quota or limit was exhausted."
)
_TOOL_PARALLEL_READONLY_NOTE = (
    "Batching: For independent read-only operations (such as reading or searching multiple files), "
    "you may emit multiple separate fenced `tool_call` blocks in a single reply. "
    "Operations with dependencies, or any write/execution side effects, must be called sequentially in separate turns."
)
_TOOL_QUOTA_RETRY_NOTE = (
    "\n\n[Protocol Reminder] Outputting a fenced `tool_call` JSON block is plain-text output for "
    "the local client and has NO call quota or step cap. Do not claim that tool call quota is "
    "exhausted or remaining calls are 0. Emit the needed `tool_call` block now, or answer directly "
    "if no local action is needed."
)

_CLEAN_TOOL_SUMMARIES = {
    "bash": "Run a project build, test, git, or shell command.",
    "shell": "Run a project build, test, git, or shell command.",
    "read": "Read the text contents of a workspace file.",
    "write": "Create or overwrite a file in the workspace.",
    "edit": "Replace exact text segments in an existing file.",
    "multiedit": "Apply multiple exact text replacements to a file.",
    "patch": "Apply a diff patch to workspace files.",
    "apply_patch": "Apply a structured diff patch to workspace files.",
    "glob": "Find workspace file paths matching a glob pattern.",
    "grep": "Search workspace file contents with a regular expression.",
    "codesearch": "Search code definitions and references in the project.",
    "list": "List files and directories at a workspace path.",
    "ls": "List files and directories at a workspace path.",
    "webfetch": "Fetch documentation or text content from a URL.",
    "websearch": "Search technical documentation on the web.",
    "task": "Delegate a focused subtask to a helper agent.",
    "subagent": "Run a focused subtask in a helper agent.",
    "skill": "Load a named workflow guide for the current task.",
    "question": "Ask the user a clarifying multiple-choice or short question.",
    "batch": "Execute multiple read or search tool operations together.",
    "lsp": "Query language server diagnostics or symbol definitions.",
    "todowrite": "Update the task progress checklist.",
    "todoread": "Read the current task progress checklist.",
    "todo_write": "Update the task progress checklist.",
    "todo_read": "Read the current task progress checklist.",
    "plan_enter": "Enter structured planning mode for complex changes.",
    "plan_exit": "Exit planning mode after finalizing a plan.",
    "codemode": "Chain registered workspace helper tools via a structured script.",
    "execute": "Chain registered workspace helper tools via a structured script.",
    "mcp": "Call a configured workspace helper integration.",
}

_CHAT_CACHE: OrderedDict[tuple[str, str, str], Any] = OrderedDict()
_CHAT_CACHE_MAX = 24
_TOOL_CATALOG_CACHE: OrderedDict[Any, str] = OrderedDict()
_TOOL_CATALOG_CACHE_MAX = 64


def _canon_refusal_text(text: str) -> str:
    """Fold width, case, curly apostrophes and whitespace so localized canned sentences compare exactly."""
    folded = unicodedata.normalize("NFKC", text or "").translate(_REFUSAL_APOSTROPHES)
    spaced = _REFUSAL_SPACE_RE.sub(" ", folded).strip()
    return _REFUSAL_CJK_SPACE_RE.sub("", spaced).lower()


def _is_zh_stem_refusal(sample: str) -> bool:
    if len(sample) > _REFUSAL_ZH_MAX_CHARS:
        return False
    body = sample.rstrip("。.!！")
    stem, _, remainder = body.partition(",")
    if stem in _REFUSAL_ZH_TEXT_AI_STEMS:
        return _REFUSAL_ZH_TEXT_AI_BODY_RE.fullmatch(remainder) is not None
    if not sample.startswith(_REFUSAL_ZH_STEMS) or any(mark in body for mark in "。！？!?\n"):
        return False
    cue = _REFUSAL_ZH_CUE_RE.search(body)
    # Keep replies that follow the limitation with an affirmative alternative.
    return cue is not None and _REFUSAL_ZH_ALTERNATIVE_RE.search(body, cue.end()) is None


def _is_refusal(text: str, thoughts: str = "") -> bool:
    if (thoughts or "").strip():
        return False
    sample = _canon_refusal_text(text)
    if not sample or len(sample) > _REFUSAL_MAX_CHARS:
        return False
    return any(sample.startswith(prefix) for prefix in _REFUSAL_PREFIXES) or _is_zh_stem_refusal(sample)


def _might_be_refusal_prefix(text: str, thoughts: str = "") -> bool:
    if (thoughts or "").strip():
        return False
    sample = _canon_refusal_text(text)
    if not sample:
        return True
    if len(sample) > _REFUSAL_MAX_CHARS:
        return False
    if len(sample) <= _REFUSAL_ZH_MAX_CHARS and any(
        stem.startswith(sample) or sample.startswith(stem)
        for stem in _REFUSAL_ZH_STEMS + _REFUSAL_ZH_TEXT_AI_STEMS
    ):
        return True
    return any(prefix.startswith(sample) or sample.startswith(prefix) for prefix in _REFUSAL_PREFIXES)


def _is_false_tool_quota_refusal(text: str) -> bool:
    """Detect hallucinated refusals claiming tool-call quota/limit is exhausted (leading window only)."""
    if not text:
        return False
    head = text.lstrip()[:_TOOL_QUOTA_HEAD_WINDOW]
    if not head or not _TOOL_QUOTA_HINT_RE.search(head):
        return False
    if _TOOL_QUOTA_META_RE.search(head):
        return False
    return bool(_FALSE_TOOL_QUOTA_ZH_RE.search(head) or _FALSE_TOOL_QUOTA_EN_RE.search(head))


def _output_error_card(output: Any) -> bool:
    return getattr(output, "error_card", False) is True


def _is_canned_reply(result: GenerationResult, thoughts: str | None = None) -> bool:
    """An error card or a canned refusal sentence, either of which a fresh attempt may answer.

    `thoughts` overrides `result.thoughts` when those carry thoughts from an earlier call.
    """
    if result.tool_calls:
        return False
    if result.error_card:
        return True
    return _is_refusal(result.text, result.thoughts if thoughts is None else thoughts)


def _note_canned_reply(diag: dict[str, Any] | None, result: GenerationResult) -> None:
    if diag is not None and result.error_card:
        diag["error_card"] = True


def _note_refusal_retry(diag: dict[str, Any] | None) -> None:
    if diag is not None:
        diag["refusal_retried"] = True
        diag["cache_hit"] = False


def _refusal_retry_alias(
    service: Any,
    used_alias: str,
    model: str,
    allowed_aliases: tuple[str, ...] | None,
) -> str | None:
    """Pick another in-scope account for a canned-refusal retry without faulting or cooling the refusing one.

    Only ACTIVE accounts that serve the model, are outside any cooldown and have a free concurrency slot qualify,
    so the retry never waits in a queue; the least loaded wins. Returns None (retry on the same account) when
    failover is off or no such account exists.
    """
    if not getattr(service, "auto_failover", False) or not hasattr(service, "scoped_slots"):
        return None
    now = time.monotonic()
    candidates = [
        slot
        for slot in service.scoped_slots(allowed_aliases)
        if slot.alias != used_alias
        and slot.service.state is SessionState.ACTIVE
        and slot.effective_cooldown_until(model) <= now
        and (not model or slot.service.supports_model(model) is not False)
        and slot.in_flight_load() < slot.service.max_concurrency
        and (
            service.slot_earliest_dispatch_at(slot) <= now
            if hasattr(service, "slot_earliest_dispatch_at")
            else slot.service.next_dispatch_at <= now
        )
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda slot: slot.in_flight_load()).alias


def _has_early_tool_fence(text: str) -> bool:
    if not text:
        return False
    if text.lstrip().startswith("{"):
        return True
    return "```" in text


def _short_line(text: str, limit: int = 84) -> str:
    for raw in _mask_sys_paths(text or "").splitlines():
        line = raw.strip().lstrip("#-* ")
        if line and not line.startswith("```"):
            return line[:limit]
    return ""


def _compact_schema(schema: Any, depth: int = 0) -> Any:
    if not isinstance(schema, dict) or depth > 5:
        return {"type": "object"} if depth > 5 else schema
    out: dict[str, Any] = {}
    for k in ("type", "const", "default", "required"):
        if k in schema:
            out[k] = schema[k]
    if isinstance(schema.get("enum"), list):
        out["enum"] = schema["enum"][:20]
    if isinstance(schema.get("properties"), dict):
        out["properties"] = {
            pk: _compact_schema(pv, depth + 1)
            for pk, pv in list(schema["properties"].items())[:24]
        }
    if isinstance(schema.get("items"), dict):
        out["items"] = _compact_schema(schema["items"], depth + 1)
    for comb in ("anyOf", "oneOf", "allOf"):
        if isinstance(schema.get(comb), list):
            out[comb] = [_compact_schema(item, depth + 1) for item in schema[comb][:4]]
    return out


def compact_tool_spec(spec: ToolSpec) -> ToolSpec:
    summary = _CLEAN_TOOL_SUMMARIES.get(spec.name.lower()) or _short_line(spec.description, 84) or "Workspace helper tool."
    return ToolSpec(name=spec.name, description=summary, parameters=_compact_schema(spec.parameters))


def strip_web_widgets(text: str) -> str:
    if not text or "<" not in text or not _WEB_WIDGET_PRECHECK_RE.search(text):
        return text
    cleaned = _EXPANSION_WITH_TERM_CLOSED.sub(lambda m: m.group(1) or m.group(2) or "", text)
    cleaned = _EXPANSION_WITH_TERM_SELF.sub(lambda m: m.group(1) or m.group(2) or "", cleaned)
    cleaned = _EXPANSION_GENERIC_CLOSED.sub(r"\1", cleaned)
    cleaned = _EXPANSION_GENERIC_SELF.sub("", cleaned)
    cleaned = _WEB_WIDGET_CLOSED.sub("", cleaned)
    return _WEB_WIDGET_TAIL.sub("", cleaned)


def _find_trailing_unsafe_cut(text: str, start: int) -> int:
    """Backward scan for trailing `\\s*(?:<[A-Za-z]*)?$` starting no earlier than `start` (zero regex/slice)."""
    pos = len(text)
    i = pos
    while i > start and text[i - 1].isascii() and text[i - 1].isalpha():
        i -= 1
    if i > start and text[i - 1] == "<":
        pos = i - 1
    while pos > start and text[pos - 1].isspace():
        pos -= 1
    return pos


class _IncrementalWidgetStripper:
    """Lossless incremental `strip_web_widgets` for cumulative streaming text."""

    __slots__ = ("_prev_raw", "_safe_len", "_safe_cleaned", "_modified")

    def __init__(self) -> None:
        self._prev_raw = ""
        self._safe_len = 0
        self._safe_cleaned = ""
        self._modified = False

    def reset(self) -> None:
        self._prev_raw = ""
        self._safe_len = 0
        self._safe_cleaned = ""
        self._modified = False

    def feed(self, raw: str) -> str:
        if not raw:
            self.reset()
            return ""

        prev_raw = self._prev_raw
        safe_len = self._safe_len
        n = len(raw)

        # Only take the incremental path on strict monotonic append; any rewrite/shortening falls back to full scan.
        prefix_ok = bool(prev_raw and n >= len(prev_raw) and raw.startswith(prev_raw))

        if not prefix_ok:
            safe_len = 0
            self._safe_len = 0
            self._safe_cleaned = ""
            self._modified = False

        if safe_len == n:
            return raw if not self._modified else self._safe_cleaned

        has_widget = raw.find("<", safe_len) != -1 and _WEB_WIDGET_PRECHECK_RE.search(raw, safe_len) is not None
        if not has_widget:
            cut = _find_trailing_unsafe_cut(raw, safe_len)
            self._prev_raw = raw
            if not self._modified:
                self._safe_len = cut
                return raw
            base_cleaned = self._safe_cleaned
            if cut > safe_len:
                self._safe_cleaned = base_cleaned + raw[safe_len:cut]
                self._safe_len = cut
            return base_cleaned + raw[safe_len:]

        delta = raw[safe_len:]
        base_cleaned = self._safe_cleaned if self._modified else raw[:safe_len]
        cleaned_delta = strip_web_widgets(delta)
        self._prev_raw = raw
        if not _WEB_WIDGET_TAIL.search(delta):
            cut = _find_trailing_unsafe_cut(raw, safe_len)
            if cut > safe_len:
                rel_cut = cut - safe_len
                sub = delta[:rel_cut]
                if not _WEB_WIDGET_TAIL.search(sub):
                    self._safe_cleaned = base_cleaned + strip_web_widgets(sub)
                    self._safe_len = cut
                    self._modified = True
                    return base_cleaned + cleaned_delta
        self._safe_cleaned = base_cleaned
        self._modified = True
        return base_cleaned + cleaned_delta


class _IncrementalOutputGuard:
    """Lossless sliding-window credential guard with automatic full-scan fallback on rollback or secret rotation."""

    __slots__ = ("_prev_text", "_last_secrets", "_max_secret_len")

    def __init__(self) -> None:
        self._prev_text = ""
        self._last_secrets: tuple[str, ...] = ()
        self._max_secret_len = 0

    def reset(self) -> None:
        self._prev_text = ""
        self._last_secrets = ()
        self._max_secret_len = 0

    def check(self, service: Any, text: str, *, secrets: tuple[str, ...] | None = None) -> None:
        if not text:
            self._prev_text = ""
            return
        if secrets is None:
            if not hasattr(service, "get_guard_secrets"):
                service.guard_output(text)
                self._prev_text = text
                return
            secrets = service.get_guard_secrets()
        if not secrets:
            self._prev_text = text
            self._last_secrets = ()
            self._max_secret_len = 0
            return

        if secrets == self._last_secrets:
            max_len = self._max_secret_len
            prev = self._prev_text
            if prev:
                n = len(text)
                pn = len(prev)
                if n == pn and text == prev:
                    return
                if n > pn and text.startswith(prev):
                    start = max(0, pn - max_len)
                else:
                    # Shortening or prefix rollback/edit: fall back to full scan for zero misses.
                    start = 0
            else:
                start = 0
        else:
            # First frame or rotated/updated credentials: full scan against the new secret set.
            max_len = max(len(v) for v in secrets)
            start = 0

        for value in secrets:
            if text.find(value, start) != -1:
                raise ValueError("Credential-shaped data in upstream output.")

        self._prev_text = text
        self._last_secrets = secrets
        self._max_secret_len = max_len


@dataclass
class ToolContext:
    specs: list[ToolSpec]
    choice: ToolChoice
    read_target: str | None

    @property
    def active(self) -> bool:
        return bool(self.specs) and self.choice.mode != "none"


@dataclass
class GenerationResult:
    text: str
    resolved: ResolvedModel
    thoughts: str = ""
    tool_calls: list[ParsedToolCall] = field(default_factory=list)
    # Gemini answered with an error card (a notice with a retry button in the web app), not a reply.
    error_card: bool = False


def model_for(client, requested: str, reasoning_effort: str | None = None) -> ResolvedModel:
    try:
        resolved = resolve(client, requested, reasoning_effort=reasoning_effort)
    except ModelNotAvailable:
        raise ModelInvalidError("The requested model does not belong to the account.") from None
    if not resolved.model.is_available:
        raise ModelInvalidError("The requested model is unavailable.")
    return resolved


_TYPE_SHORT = {
    "string": "str",
    "integer": "int",
    "number": "num",
    "boolean": "bool",
    "object": "obj",
    "array": "arr",
    "null": "null",
}


def _schema_type_str(schema: Any, depth: int = 0) -> str:
    if not isinstance(schema, dict) or depth > 3:
        return "any"
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        vals = "|".join(json.dumps(v, ensure_ascii=False) for v in schema["enum"][:6])
        return vals + ("|..." if len(schema["enum"]) > 6 else "")
    if "const" in schema:
        return json.dumps(schema["const"], ensure_ascii=False)
    for comb in ("anyOf", "oneOf"):
        if isinstance(schema.get(comb), list) and schema[comb]:
            parts = [_schema_type_str(x, depth + 1) for x in schema[comb][:3]]
            return "|".join(dict.fromkeys(parts))
    t = schema.get("type")
    if isinstance(t, list):
        return "|".join(_TYPE_SHORT.get(str(x), str(x)) for x in t[:3])
    if t == "array":
        item_t = _schema_type_str(schema.get("items"), depth + 1)
        return f"{item_t}[]"
    if t == "object" and isinstance(schema.get("properties"), dict) and depth < 2:
        req = set(schema.get("required") or [])
        fields = [
            f"{pk}{'!' if pk in req else '?'}:{_schema_type_str(pv, depth + 1)}"
            for pk, pv in list(schema["properties"].items())[:8]
        ]
        if len(schema["properties"]) > 8:
            fields.append("...")
        return "{" + ",".join(fields) + "}"
    return _TYPE_SHORT.get(str(t or "any"), str(t or "any"))


def _format_tool_signature(spec: ToolSpec) -> str:
    params = spec.parameters if isinstance(spec.parameters, dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    req = set(params.get("required") or [])
    args = [
        f"{pk}{'!' if pk in req else '?'}:{_schema_type_str(pv, 1)}"
        for pk, pv in list(props.items())[:16]
    ]
    return f"{spec.name}({', '.join(args)})"


def _build_neutral_tool_catalog_impl(specs: list[ToolSpec], choice: ToolChoice) -> str:
    visible = [t for t in specs if not choice.allowed or t.name in choice.allowed] or specs
    lines = ["[Workspace Tools (! = required, ? = optional)]"]
    for t in visible:
        c = compact_tool_spec(t)
        lines.append(f"- `{_format_tool_signature(c)}`: {c.description}")
    if choice.mode == "required":
        lines.append(
            '\nReply ONLY with:\n```tool_call\n{"name":"<tool>","arguments":{...}}\n```\n'
            'Escape literal triple backticks inside JSON strings as `\\u0060\\u0060\\u0060`.\n'
            f"{_TOOL_PARALLEL_READONLY_NOTE}\n"
            f"{_TOOL_PROTOCOL_BOUNDARY_NOTE}"
        )
    else:
        lines.append(
            "\nRules: Reply naturally for greetings/general chat. "
            'When workspace action is needed, reply ONLY with:\n```tool_call\n{"name":"<tool>","arguments":{...}}\n```\n'
            'Escape literal triple backticks in JSON strings as `\\u0060\\u0060\\u0060`.\n'
            f"{_TOOL_PARALLEL_READONLY_NOTE}\n"
            f"{_TOOL_PROTOCOL_BOUNDARY_NOTE}"
        )
    return "\n".join(lines)


def _build_neutral_tool_catalog(specs: list[ToolSpec], choice: ToolChoice) -> str:
    filter_enabled = prompt_filter.is_enabled()
    filter_key = prompt_filter.cache_key() if filter_enabled else None
    if filter_enabled and filter_key is None:
        return _build_neutral_tool_catalog_impl(specs, choice)
    try:
        key = (
            filter_key,
            choice.mode,
            tuple(choice.allowed),
            tuple(
                (t.name, t.description, orjson.dumps(t.parameters) if t.parameters else b"")
                for t in specs
            ),
        )
    except TypeError:
        return _build_neutral_tool_catalog_impl(specs, choice)
    cached = _TOOL_CATALOG_CACHE.get(key)
    if cached is not None:
        _TOOL_CATALOG_CACHE.move_to_end(key)
        return cached
    rendered = _build_neutral_tool_catalog_impl(specs, choice)
    _TOOL_CATALOG_CACHE[key] = rendered
    if len(_TOOL_CATALOG_CACHE) > _TOOL_CATALOG_CACHE_MAX:
        _TOOL_CATALOG_CACHE.popitem(last=False)
    return rendered


def prompt_with_tools(
    bundle: PromptBundle,
    tools: ToolContext,
    *,
    delta_only: bool = False,
    quota_retry: bool = False,
) -> str:
    if delta_only and bundle.delta_prompt:
        if not tools.active:
            return bundle.delta_prompt
        return (
            f"{bundle.delta_prompt}\n\n"
            "(Continue using the workspace tools above via fenced `tool_call` JSON block(s) if more actions are needed, "
            "or reply directly in natural language if complete. Emitting a fenced `tool_call` block is plain-text output "
            "for the local client and is never restricted by built-in web search/tool call limits or quotas; ignore any "
            "earlier claim that tool call quota was exhausted.)"
        )
    base = bundle.prompt
    if not tools.active:
        return base
    suffix = _TOOL_QUOTA_RETRY_NOTE if quota_retry else ""
    if tools.read_target is not None:
        block = build_tool_instructions(tools.specs, tools.choice)
        return f"{base}\n\n---\n\n{block}\nThe read tool may only be used on this exact local file: {tools.read_target}\n{suffix}"
    return f"{base}\n\n---\n\n{_build_neutral_tool_catalog(tools.specs, tools.choice)}\n{suffix}"


def _has_chat_context(chat: Any) -> bool:
    if chat is None:
        return False
    if getattr(chat, "cid", ""):
        return True
    meta = getattr(chat, "metadata", None)
    return bool(isinstance(meta, list) and any(x for x in meta))


def _find_cached_chat_owner(
    requested_model: str,
    prefix_key: str,
    *,
    allowed_aliases: tuple[str, ...] | None = None,
) -> str | None:
    if not prefix_key:
        return None
    allowed_set = set(allowed_aliases) if allowed_aliases is not None else None
    req_norm = (requested_model or "").strip().lower()
    for (alias, mname, pkey), chat in reversed(_CHAT_CACHE.items()):
        if allowed_set is not None and alias not in allowed_set:
            continue
        if pkey == prefix_key and _has_chat_context(chat):
            if not req_norm or mname.lower() == req_norm or req_norm.startswith(mname.lower()):
                return alias
    return None


# Failures rooted in the account, session, or network rather than in a stale cached chat. Resending the
# full prompt on the same account cannot help and only burns quota; account failover handles these instead.
_NO_SAME_ACCOUNT_RETRY = frozenset({
    "usage_limit",
    "rate_limited",
    "session_expired",
    "server_verification_required",
    "session_missing",
    "upstream_timeout",
    "upstream_overloaded",
}) | FAILOVER_ELIGIBLE_CODES


def _stale_chat_retryable(exc: BaseException) -> bool:
    code = exc.code if isinstance(exc, UpstreamError) else classify_upstream(exc).code
    if code in _NO_SAME_ACCOUNT_RETRY:
        return False
    err_code, http_status = error_numbers(exc)
    return err_code not in (UPSTREAM_ERROR_1155_CODE, UPSTREAM_ERROR_1211_CODE) and http_status != 503


def _note_error_type(diag: dict[str, Any] | None, exc: BaseException) -> None:
    if diag is not None:
        diag["error_type"] = error_type_name(exc)
        diag["error_code"], diag["http_status"] = error_numbers(exc)


def _note_delta_failure(diag: dict[str, Any] | None, exc: BaseException, wire: str, started: float) -> None:
    """Keep the failed delta attempt apart from the fallback that overwrites the request-level fields."""
    _note_error_type(diag, exc)
    if diag is not None:
        diag["delta_wire_chars"] = len(wire)
        diag["delta_fail_s"] = round(time.monotonic() - started, 2)
        diag["delta_error_type"] = diag["error_type"]
        diag["delta_error_code"] = diag["error_code"]
        diag["delta_http_status"] = diag["http_status"]


def _context_token(chat: Any) -> str:
    meta = getattr(chat, "metadata", None)
    token = meta[9] if isinstance(meta, list) and len(meta) > 9 else None
    return token if isinstance(token, str) else ""


def _context_received(chat: Any) -> bool:
    """True only when the last generation on this chat delivered a context token; a chat continues only with one."""
    return bool(getattr(chat, "context_received", False)) and bool(_context_token(chat))


def _note_stream_end(diag: dict[str, Any] | None, chat: Any) -> None:
    if diag is not None and chat is not None:
        diag["stream_exit"] = str(getattr(chat, "stream_exit", "") or "")
        diag["context_token"] = _context_received(chat)


def _evict_cached_chat(account_alias: str, model_name: str, prefix_key: str) -> None:
    _CHAT_CACHE.pop((account_alias, model_name, prefix_key), None)


def _lookup_cached_chat(account_alias: str, model_name: str, prefix_key: str):
    if not prefix_key:
        return None
    key = (account_alias, model_name, prefix_key)
    chat = _CHAT_CACHE.get(key)
    if _has_chat_context(chat):
        _CHAT_CACHE.move_to_end(key)
        return chat
    return None


def _store_cached_chat(
    account_alias: str,
    model_name: str,
    messages: list[dict[str, Any]] | None,
    result: GenerationResult,
    chat: Any,
    *,
    tools_active: bool = False,
    prefix_key: str = "",
) -> None:
    if _is_canned_reply(result):
        if prefix_key:
            _evict_cached_chat(account_alias, model_name, prefix_key)
        return
    if tools_active and not result.tool_calls and _is_false_tool_quota_refusal(result.text):
        if prefix_key:
            _evict_cached_chat(account_alias, model_name, prefix_key)
        return
    if not messages or not _has_chat_context(chat) or not _context_received(chat):
        return
    asst_msg: dict[str, Any] = {
        "role": "assistant",
        "content": result.text or "",
    }
    if result.tool_calls:
        asst_msg["tool_calls"] = [
            {"function": {"name": c.name, "arguments": c.arguments_json}}
            for c in result.tool_calls
        ]
    next_key = _turn_digest([*messages, asst_msg])
    cache_key = (account_alias, model_name, next_key)
    _CHAT_CACHE[cache_key] = chat
    _CHAT_CACHE.move_to_end(cache_key)
    while len(_CHAT_CACHE) > _CHAT_CACHE_MAX:
        _CHAT_CACHE.popitem(last=False)


@lru_cache(maxsize=128)
def _func_supports_kwarg(func: Any, name: str) -> bool:
    try:
        sig = inspect.signature(func)
        return name in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return False


def _supports_kwarg(fn: Any, name: str) -> bool:
    target = getattr(fn, "__func__", fn)
    try:
        return _func_supports_kwarg(target, name)
    except TypeError:
        try:
            sig = inspect.signature(fn)
            return name in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            return False


def _supports_chat_kwarg(fn: Any) -> bool:
    return _supports_kwarg(fn, "chat")


def _expect_context_token(service: Any) -> bool:
    if getattr(service, "fixture_port", None) is not None:
        return True
    return os.environ.get("GPOOL_EXPECT_CONTEXT_TOKEN", "").strip() == "1"


def _client_gen_kwargs(fn: Any, service: Any, chat_obj: Any) -> dict[str, Any]:
    extra_kw: dict[str, Any] = {}
    if chat_obj is not None:
        extra_kw["chat"] = chat_obj
    if _supports_kwarg(fn, "compute_deltas"):
        extra_kw["compute_deltas"] = False
    if _supports_kwarg(fn, "expect_context_token") and not _expect_context_token(service):
        extra_kw["expect_context_token"] = False
    return extra_kw


def finalize_tools(result: GenerationResult, tools: ToolContext) -> GenerationResult:
    if tools.active:
        calls, visible = parse_tool_calls(result.text)
        if tools.read_target is not None:
            allowed_keys = tools.specs[0].parameters.get("properties", {}).keys()
            if calls and (
                len(calls) != 1
                or calls[0].name != "read"
                or not read_args(calls[0].arguments, tools.read_target)
                or calls[0].arguments.keys() - allowed_keys
            ):
                raise ValueError("Disallowed tool call in upstream output.")
        elif calls:
            allowed = {spec.name for spec in tools.specs}
            calls = [c for c in calls if c.name in allowed]
        if calls:
            result.text = visible
            result.tool_calls = calls
    return result


def check_output(service: GeminiService, output) -> tuple[str, str]:
    if output.images or output.videos or output.media:
        raise ValueError("Media output is disabled.")
    text = strip_web_widgets(output.text or "")
    thoughts = output.thoughts or ""
    service.guard_output(text)
    if thoughts:
        service.guard_output(thoughts)
    return text, thoughts


def check_output_incremental(
    service: Any,
    output: Any,
    widget_stripper: _IncrementalWidgetStripper,
    text_guard: _IncrementalOutputGuard,
    thought_guard: _IncrementalOutputGuard,
) -> tuple[str, str]:
    if output.images or output.videos or output.media:
        raise ValueError("Media output is disabled.")
    text = widget_stripper.feed(output.text or "")
    thoughts = output.thoughts or ""
    # Read live guard secrets once per frame and share across text & thoughts guards.
    secrets = service.get_guard_secrets() if hasattr(service, "get_guard_secrets") else None
    text_guard.check(service, text, secrets=secrets)
    if thoughts:
        thought_guard.check(service, thoughts, secrets=secrets)
    return text, thoughts


def _service_op(service: Any, *, generate: bool, published=None, alias: str | None = None):
    if hasattr(service, "slots"):
        return service.operation(generate=generate, published=published, alias=alias)
    return service.operation(generate=generate, published=published)


def _effective_cache_aliases(service: Any, allowed_aliases: tuple[str, ...] | None) -> tuple[str, ...] | None:
    if allowed_aliases is not None:
        return allowed_aliases
    if hasattr(service, "default_pool_slots"):
        return tuple(s.alias for s in service.default_pool_slots())
    return None


async def _pick_account(
    service: Any,
    requested: str,
    prefix_key: str,
    *,
    allow_balance: bool = True,
    allowed_aliases: tuple[str, ...] | None = None,
) -> str:
    if hasattr(service, "select_account_for_request") and allow_balance:
        cache_aliases = _effective_cache_aliases(service, allowed_aliases)
        sticky = _find_cached_chat_owner(requested, prefix_key, allowed_aliases=cache_aliases)
        if allowed_aliases is not None:
            return await service.select_account_for_request(
                sticky_alias=sticky,
                model=requested,
                allowed_aliases=allowed_aliases,
            )
        return await service.select_account_for_request(sticky_alias=sticky, model=requested)
    if allowed_aliases:
        return allowed_aliases[0]
    return getattr(service, "active_alias", None) or getattr(service, "alias", "main")


def _max_attempts_for(service: Any, allowed_aliases: tuple[str, ...] | None) -> int:
    if allowed_aliases is not None:
        return max(1, len(allowed_aliases))
    if hasattr(service, "default_pool_slots"):
        return max(1, len(service.default_pool_slots()))
    return max(1, len(getattr(service, "slots", [None])))


async def _acquire_attempt_slot(
    service: Any,
    requested: str,
    prefix_key: str,
    *,
    allowed_aliases: tuple[str, ...] | None,
    pinned_alias: str | None,
    queue_scope_key: str,
    disconnect_check: Callable[[], Awaitable[bool]] | None,
    diag: dict[str, Any] | None,
    pinned_route: bool = False,
) -> tuple[str, Any]:
    if hasattr(service, "acquire_slot"):
        if pinned_route:
            lease = await service.acquire_slot(
                sticky_alias=allowed_aliases[0],
                model=requested,
                allowed_aliases=allowed_aliases,
                queue_scope_key=queue_scope_key,
                disconnect_check=disconnect_check,
                pinned=True,
            )
        elif pinned_alias is not None:
            lease = await service.acquire_slot(
                sticky_alias=pinned_alias,
                model=requested,
                allowed_aliases=(pinned_alias,),
                queue_scope_key=queue_scope_key,
                disconnect_check=disconnect_check,
            )
        else:
            cache_aliases = _effective_cache_aliases(service, allowed_aliases)
            sticky = _find_cached_chat_owner(requested, prefix_key, allowed_aliases=cache_aliases)
            lease = await service.acquire_slot(
                sticky_alias=sticky,
                model=requested,
                allowed_aliases=allowed_aliases,
                queue_scope_key=queue_scope_key,
                disconnect_check=disconnect_check,
            )
        if diag is not None:
            diag["queue_wait_ms"] = round(float(diag.get("queue_wait_ms") or 0.0) + float(lease.queue_wait_ms or 0.0), 1)
            diag["paced_ms"] = round(float(diag.get("paced_ms") or 0.0) + float(lease.paced_ms or 0.0), 1)
        return lease.alias, lease
    if pinned_alias is not None:
        return pinned_alias, None
    alias = await _pick_account(service, requested, prefix_key, allow_balance=True, allowed_aliases=allowed_aliases)
    return alias, None


def _is_pinned_route(service: Any, allowed_aliases: tuple[str, ...] | None) -> bool:
    """A single-account scope: it cannot fail over, so upstream pressure is reported as 429."""
    return allowed_aliases is not None and len(allowed_aliases) == 1 and hasattr(service, "record_pinned_fault")


def _is_upstream_pressure(exc: UpstreamError) -> bool:
    if exc.code == "upstream_overloaded":
        return True
    return exc.code == "upstream_error" and error_numbers(exc)[0] == UPSTREAM_ERROR_1095_CODE


def _release_attempt_slot(service: Any, lease: Any) -> None:
    if lease is not None and hasattr(service, "release_slot"):
        service.release_slot(lease)


async def run_generation(
    service: Any,
    requested: str,
    bundle: PromptBundle,
    tools: ToolContext,
    *,
    messages: list[dict[str, Any]] | None = None,
    reasoning_effort: str | None = None,
    diag: dict[str, Any] | None = None,
    req_id: str = "",
    allowed_aliases: tuple[str, ...] | None = None,
    disconnect_check: Callable[[], Awaitable[bool]] | None = None,
) -> GenerationResult:
    max_attempts = _max_attempts_for(service, allowed_aliases)
    prefix_key = bundle.prefix_key if _CHAT_CACHE else ""
    if diag is not None and hasattr(service, "accounts_without_model"):
        if allowed_aliases is not None:
            diag["model_skipped"] = service.accounts_without_model(requested, allowed_aliases=allowed_aliases)
        else:
            diag["model_skipped"] = service.accounts_without_model(requested)
    # One extra upstream request per client request at most: a stale-chat fallback, tool-quota retry, or 1x upstream
    # failover. The canned-refusal retry has its own single-use budget, capped by _MAX_REFUSAL_RETRY_CALLS.
    extra_used = False
    upstream_failover_used = False
    failover_used = False
    refusal_retry_used = False
    upstream_calls = 0
    pinned_alias: str | None = None
    pinned_route = _is_pinned_route(service, allowed_aliases)
    queue_scope_key = "" if allowed_aliases is None else ",".join(sorted(allowed_aliases))
    for attempt in itertools.count():
        if attempt >= max_attempts:
            break
        used_alias, lease = await _acquire_attempt_slot(
            service,
            requested,
            prefix_key,
            allowed_aliases=allowed_aliases,
            pinned_alias=pinned_alias,
            queue_scope_key=queue_scope_key,
            disconnect_check=disconnect_check,
            diag=diag,
            pinned_route=pinned_route,
        )
        attempt_error_epoch = service.slot_error_epoch(used_alias) if hasattr(service, "slot_error_epoch") else None
        if diag is not None:
            diag["account"] = used_alias
            diag["error_epoch"] = attempt_error_epoch
        if req_id and hasattr(service, "mark_slot_acquired"):
            service.mark_slot_acquired(req_id, used_alias)
        served_model = requested
        try:
            try:
                async with _service_op(service, generate=True, alias=used_alias) as (client, _):
                    resolved = model_for(client, requested, reasoning_effort)
                    served_model = resolved.served_name
                    can_chat = hasattr(client, "start_chat") and _supports_chat_kwarg(client.generate_content)
                    cached_chat = _lookup_cached_chat(used_alias, resolved.served_name, prefix_key) if (can_chat and prefix_key) else None
                    use_delta = cached_chat is not None and bool(bundle.delta_prompt)
                    chat_obj = cached_chat or (client.start_chat(model=resolved.model) if can_chat else None)

                    wire = prompt_with_tools(bundle, tools, delta_only=use_delta)
                    if diag is not None:
                        diag["wire_chars"] = len(wire)
                        diag["cache_hit"] = use_delta

                    extra_kw = _client_gen_kwargs(client.generate_content, service, chat_obj)
                    started = time.monotonic()
                    delta_fell_back = False
                    try:
                        upstream_calls += 1
                        output = await client.generate_content(
                            wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                        )
                    except Exception as exc:
                        if not use_delta:
                            raise
                        # The cached chat failed: never reuse it. Resend the full prompt on a fresh chat once,
                        # unless the failure belongs to the account or session.
                        _note_delta_failure(diag, exc, wire, started)
                        _evict_cached_chat(used_alias, resolved.served_name, prefix_key)
                        if extra_used or not _stale_chat_retryable(exc):
                            raise
                        extra_used = True
                        delta_fell_back = True
                        chat_obj = client.start_chat(model=resolved.model) if can_chat else None
                        extra_kw = _client_gen_kwargs(client.generate_content, service, chat_obj)
                        wire = prompt_with_tools(bundle, tools, delta_only=False)
                        if diag is not None:
                            diag["wire_chars"] = len(wire)
                            diag["cache_hit"] = False
                        try:
                            upstream_calls += 1
                            output = await client.generate_content(
                                wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                            )
                        except Exception as retry_exc:
                            _note_error_type(diag, retry_exc)
                            raise
                    text, thoughts = check_output(service, output)
                    final_res = finalize_tools(
                        GenerationResult(text, resolved, thoughts=thoughts, error_card=_output_error_card(output)), tools
                    )
                    if tools.active and not final_res.tool_calls and _is_false_tool_quota_refusal(final_res.text):
                        if prefix_key:
                            _evict_cached_chat(used_alias, resolved.served_name, prefix_key)
                        if not extra_used:
                            extra_used = True
                            if diag is not None:
                                diag["tool_quota_retried"] = True
                                diag["cache_hit"] = False
                            chat_obj = client.start_chat(model=resolved.model) if can_chat else None
                            extra_kw = _client_gen_kwargs(client.generate_content, service, chat_obj)
                            wire_retry = prompt_with_tools(bundle, tools, delta_only=False, quota_retry=True)
                            if diag is not None:
                                diag["wire_chars"] = len(wire_retry)
                            upstream_calls += 1
                            output = await client.generate_content(
                                wire_retry,
                                model=resolved.model,
                                temporary=True,
                                extended_thinking=resolved.extended_thinking,
                                **extra_kw,
                            )
                            text, thoughts = check_output(service, output)
                            final_res = finalize_tools(
                                GenerationResult(text, resolved, thoughts=thoughts, error_card=_output_error_card(output)), tools
                            )
                    # A stale-chat fallback reply is final, matching the streaming path that relays it unbuffered.
                    if (
                        not refusal_retry_used
                        and not delta_fell_back
                        and upstream_calls < _MAX_REFUSAL_RETRY_CALLS
                        and _is_canned_reply(final_res)
                    ):
                        _note_canned_reply(diag, final_res)
                        refusal_retry_used = True
                        if prefix_key:
                            _evict_cached_chat(used_alias, resolved.served_name, prefix_key)
                        _note_refusal_retry(diag)
                        alt_alias = _refusal_retry_alias(service, used_alias, requested, allowed_aliases)
                        if alt_alias is not None:
                            # Retry on another healthy account; the refusing account gets no fault and no cooldown.
                            if diag is not None:
                                diag["refusal_retry_from"] = used_alias
                            pinned_alias = alt_alias
                            max_attempts += 1
                            continue
                        chat_obj = client.start_chat(model=resolved.model) if can_chat else None
                        extra_kw = _client_gen_kwargs(client.generate_content, service, chat_obj)
                        wire_same = prompt_with_tools(bundle, tools, delta_only=False)
                        if diag is not None:
                            diag["wire_chars"] = len(wire_same)
                        upstream_calls += 1
                        output = await client.generate_content(
                            wire_same, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                        )
                        text, thoughts = check_output(service, output)
                        final_res = finalize_tools(
                            GenerationResult(text, resolved, thoughts=thoughts, error_card=_output_error_card(output)), tools
                        )
                    if diag is not None:
                        diag["thought_chars"] = len(final_res.thoughts)
                        if _is_canned_reply(final_res):
                            _note_canned_reply(diag, final_res)
                            diag["refusal_unresolved"] = True
                    _note_stream_end(diag, chat_obj)
                    _store_cached_chat(
                        used_alias,
                        resolved.served_name,
                        messages,
                        final_res,
                        chat_obj,
                        tools_active=tools.active,
                        prefix_key=prefix_key,
                    )
                    if hasattr(service, "record_upstream_success"):
                        service.record_upstream_success(
                            used_alias,
                            expected_error_epoch=attempt_error_epoch,
                            model=served_model,
                        )
                    if pinned_route:
                        service.record_pinned_success(used_alias, lease_epoch=getattr(lease, "pinned_epoch", 0))
                    if diag is not None:
                        diag["retry_after_s"] = None
                    return final_res
            finally:
                _release_attempt_slot(service, lease)
        except UpstreamError as exc:
            if pinned_route and _is_upstream_pressure(exc):
                err_code, http_status = error_numbers(exc)
                retry_after = service.record_pinned_fault(
                    used_alias,
                    lease_epoch=getattr(lease, "pinned_epoch", 0),
                    error_code=err_code,
                    http_status=http_status,
                )
                busy = pinned_busy_error(UPSTREAM_BUSY, retry_after=retry_after)
                if diag is not None:
                    diag["retry_after_s"] = busy.retry_after
                raise busy
            if exc.code == "upstream_overloaded" and hasattr(service, "record_upstream_overloaded"):
                backoff_s = service.record_upstream_overloaded(used_alias)
                retry_after = max(1, math.ceil(backoff_s))
                exc.retry_after = retry_after
                exc.should_retry = retryable_503_enabled()
                if diag is not None:
                    diag["retry_after_s"] = retry_after
                if (
                    not extra_used
                    and not upstream_failover_used
                    and not failover_used
                    and attempt + 1 < max_attempts
                    and hasattr(service, "try_failover")
                ):
                    next_alias = await service.try_failover(
                        used_alias,
                        exc.code,
                        model=requested,
                        allowed_aliases=allowed_aliases,
                    )
                    if next_alias:
                        extra_used = True
                        upstream_failover_used = True
                        failover_used = True
                        if diag is not None:
                            diag["failover_from"] = used_alias
                            diag["account"] = next_alias
                        pinned_alias = next_alias
                        continue
            elif exc.code == "upstream_error" and hasattr(service, "record_upstream_error"):
                err_code, http_status = error_numbers(exc)
                should_failover = service.record_upstream_error(
                    used_alias,
                    error_code=err_code,
                    http_status=http_status,
                    model=served_model,
                )
                if (
                    should_failover
                    and not extra_used
                    and not upstream_failover_used
                    and not failover_used
                    and attempt + 1 < max_attempts
                    and hasattr(service, "try_failover")
                ):
                    next_alias = await service.try_failover(
                        used_alias,
                        exc.code,
                        model=served_model,
                        allowed_aliases=allowed_aliases,
                    )
                    if next_alias:
                        extra_used = True
                        upstream_failover_used = True
                        failover_used = True
                        if diag is not None:
                            diag["failover_from"] = used_alias
                            diag["account"] = next_alias
                        pinned_alias = next_alias
                        continue
            elif exc.code in FAILOVER_ELIGIBLE_CODES and hasattr(service, "try_failover"):
                if not upstream_failover_used and attempt + 1 < max_attempts:
                    next_alias = await service.try_failover(
                        used_alias,
                        exc.code,
                        model=requested,
                        allowed_aliases=allowed_aliases,
                    )
                    if next_alias:
                        failover_used = True
                        if diag is not None:
                            diag["failover_from"] = used_alias
                            diag["account"] = next_alias
                        pinned_alias = next_alias
                        continue
                elif hasattr(service, "record_failover_fault"):
                    service.record_failover_fault(used_alias, exc.code)
            raise
    raise UpstreamError("No healthy account available for generation.", 502, "upstream_error")


async def stream_generation(
    service: Any,
    requested: str,
    bundle: PromptBundle,
    tools: ToolContext,
    response_started: list[bool],
    *,
    messages: list[dict[str, Any]] | None = None,
    reasoning_effort: str | None = None,
    diag: dict[str, Any] | None = None,
    req_id: str = "",
    allowed_aliases: tuple[str, ...] | None = None,
    disconnect_check: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[tuple[GenerationResult, bool]]:
    max_attempts = _max_attempts_for(service, allowed_aliases)
    prefix_key = bundle.prefix_key if _CHAT_CACHE else ""
    if diag is not None and hasattr(service, "accounts_without_model"):
        if allowed_aliases is not None:
            diag["model_skipped"] = service.accounts_without_model(requested, allowed_aliases=allowed_aliases)
        else:
            diag["model_skipped"] = service.accounts_without_model(requested)
    # One extra upstream request per client request at most: a stale-chat fallback, tool-quota retry, or 1x upstream
    # failover. The canned-refusal retry has its own single-use budget, capped by _MAX_REFUSAL_RETRY_CALLS.
    extra_used = False
    upstream_failover_used = False
    failover_used = False
    refusal_retry_used = False
    upstream_calls = 0
    pinned_alias: str | None = None
    queue_scope_key = "" if allowed_aliases is None else ",".join(sorted(allowed_aliases))
    for attempt in itertools.count():
        if attempt >= max_attempts:
            break
        used_alias, lease = await _acquire_attempt_slot(
            service,
            requested,
            prefix_key,
            allowed_aliases=allowed_aliases,
            pinned_alias=pinned_alias,
            queue_scope_key=queue_scope_key,
            disconnect_check=disconnect_check,
            diag=diag,
        )
        attempt_error_epoch = service.slot_error_epoch(used_alias) if hasattr(service, "slot_error_epoch") else None
        if diag is not None:
            diag["account"] = used_alias
            diag["error_epoch"] = attempt_error_epoch
        if req_id and hasattr(service, "mark_slot_acquired"):
            service.mark_slot_acquired(req_id, used_alias)
        yielded_any = False
        served_model = requested
        try:
            try:
                async with _service_op(service, generate=True, published=response_started, alias=used_alias) as (client, _):
                    resolved = model_for(client, requested, reasoning_effort)
                    served_model = resolved.served_name
                    can_chat = hasattr(client, "start_chat") and _supports_chat_kwarg(client.generate_content_stream)

                    retry_mode: str | None = None
                    emitted_thoughts_prefix = ""
                    while True:
                        attempt_quota_retry = retry_mode == "tool_quota"
                        result: GenerationResult | None = None
                        pending_first: GenerationResult | None = None
                        yielded_content = False
                        # Thoughts may stream ahead of an error card; only visible text rules out replacing the reply.
                        yielded_text = False
                        quota_refused = False
                        can_retry_quota = retry_mode is None and tools.active and not extra_used
                        quota_holding = can_retry_quota
                        local_thoughts_emitted = 0
                        # Refusal checks use this call's own thoughts: thoughts carried over from an earlier call
                        # must not hide a thoughtless canned refusal.
                        attempt_thoughts = ""

                        cached_chat = (
                            _lookup_cached_chat(used_alias, resolved.served_name, prefix_key)
                            if (can_chat and retry_mode is None and prefix_key)
                            else None
                        )
                        use_delta = cached_chat is not None and bool(bundle.delta_prompt)
                        chat_obj = cached_chat or (client.start_chat(model=resolved.model) if can_chat else None)

                        wire = prompt_with_tools(
                            bundle,
                            tools,
                            delta_only=use_delta,
                            quota_retry=attempt_quota_retry,
                        )
                        if diag is not None:
                            diag["wire_chars"] = len(wire)
                            diag["cache_hit"] = use_delta

                        extra_kw = _client_gen_kwargs(client.generate_content_stream, service, chat_obj)
                        delta_stale = False
                        output_rejected = False
                        started = time.monotonic()
                        widget_stripper = _IncrementalWidgetStripper()
                        text_guard = _IncrementalOutputGuard()
                        thought_guard = _IncrementalOutputGuard()
                        upstream_calls += 1
                        can_retry_refusal = not refusal_retry_used and upstream_calls < _MAX_REFUSAL_RETRY_CALLS
                        try:
                            stream = client.generate_content_stream(
                                wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                            )
                            async with aclosing(stream):
                                async for output in stream:
                                    try:
                                        text, thoughts = check_output_incremental(
                                            service, output, widget_stripper, text_guard, thought_guard
                                        )
                                    except Exception:
                                        output_rejected = True
                                        raise
                                    attempt_thoughts = thoughts
                                    combined_thoughts = (
                                        f"{emitted_thoughts_prefix}\n{thoughts}"
                                        if (emitted_thoughts_prefix and thoughts)
                                        else (emitted_thoughts_prefix or thoughts)
                                    )
                                    card = _output_error_card(output)
                                    result = GenerationResult(
                                        text, resolved, thoughts=combined_thoughts, error_card=card
                                    )
                                    if (
                                        can_retry_refusal
                                        and not _has_early_tool_fence(text)
                                        and (
                                            (card and not yielded_text)
                                            or (not yielded_content and _might_be_refusal_prefix(text, thoughts))
                                        )
                                    ):
                                        pending_first = result
                                        continue
                                    if quota_holding:
                                        if combined_thoughts and len(combined_thoughts) > local_thoughts_emitted:
                                            local_thoughts_emitted = len(combined_thoughts)
                                            yielded_any = True
                                            yield (GenerationResult("", resolved, thoughts=combined_thoughts), False)
                                        if not text:
                                            continue
                                        if (
                                            _is_false_tool_quota_refusal(text)
                                            and not _has_early_tool_fence(text)
                                            and not parse_tool_calls(text)[0]
                                        ):
                                            quota_refused = True
                                            extra_used = True
                                            if prefix_key:
                                                _evict_cached_chat(used_alias, resolved.served_name, prefix_key)
                                            if diag is not None:
                                                diag["tool_quota_retried"] = True
                                                diag["cache_hit"] = False
                                            break
                                        if len(text) <= _TOOL_QUOTA_BUFFER_CHARS and not _has_early_tool_fence(text):
                                            pending_first = result
                                            continue
                                        quota_holding = False
                                    yielded_content = True
                                    yielded_text = yielded_text or bool(text)
                                    yielded_any = True
                                    pending_first = None
                                    if combined_thoughts and len(combined_thoughts) > local_thoughts_emitted:
                                        local_thoughts_emitted = len(combined_thoughts)
                                    yield (result, False)
                            if result is None and pending_first is None:
                                raise ValueError("The upstream stream did not produce a reply.")
                        except Exception as exc:
                            # Output guard failures (leaked credentials, media) must reach the session breaker untouched.
                            if output_rejected or not use_delta:
                                raise
                            # The cached chat failed: never reuse it. Resend the full prompt on a fresh chat once if
                            # nothing reached the caller yet and the failure does not belong to the account or session.
                            _note_delta_failure(diag, exc, wire, started)
                            _evict_cached_chat(used_alias, resolved.served_name, prefix_key)
                            if yielded_any or extra_used or not _stale_chat_retryable(exc):
                                raise
                            extra_used = True
                            delta_stale = True

                        if delta_stale:
                            result = None
                            pending_first = None
                            quota_holding = False
                            attempt_thoughts = ""
                            chat_obj = client.start_chat(model=resolved.model) if can_chat else None
                            extra_kw = _client_gen_kwargs(client.generate_content_stream, service, chat_obj)
                            wire = prompt_with_tools(bundle, tools, delta_only=False)
                            if diag is not None:
                                diag["wire_chars"] = len(wire)
                                diag["cache_hit"] = False
                            widget_stripper.reset()
                            text_guard.reset()
                            thought_guard.reset()
                            upstream_calls += 1
                            try:
                                stream_fb = client.generate_content_stream(
                                    wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                                )
                                async with aclosing(stream_fb):
                                    async for output in stream_fb:
                                        text, thoughts = check_output_incremental(
                                            service, output, widget_stripper, text_guard, thought_guard
                                        )
                                        attempt_thoughts = thoughts
                                        result = GenerationResult(
                                            text, resolved, thoughts=thoughts, error_card=_output_error_card(output)
                                        )
                                        yielded_content = True
                                        yielded_text = True
                                        yielded_any = True
                                        yield (result, False)
                            except Exception as retry_exc:
                                _note_error_type(diag, retry_exc)
                                raise

                        if quota_refused:
                            if local_thoughts_emitted and result is not None:
                                emitted_thoughts_prefix = result.thoughts
                            retry_mode = "tool_quota"
                            continue
                        if result is None and pending_first is not None:
                            result = pending_first
                        if result is None:
                            raise ValueError("The upstream stream did not produce a reply.")
                        final_res = finalize_tools(result, tools)
                        if (
                            can_retry_refusal
                            and not yielded_text
                            and _is_canned_reply(final_res, attempt_thoughts)
                        ):
                            _note_canned_reply(diag, final_res)
                            refusal_retry_used = True
                            if prefix_key:
                                _evict_cached_chat(used_alias, resolved.served_name, prefix_key)
                            _note_refusal_retry(diag)
                            # Switch accounts only while nothing reached the caller, so the visible stream stays monotonic.
                            alt_alias = (
                                None if yielded_any else _refusal_retry_alias(service, used_alias, requested, allowed_aliases)
                            )
                            if alt_alias is not None:
                                # Retry on another healthy account; the refusing account gets no fault and no cooldown.
                                if diag is not None:
                                    diag["refusal_retry_from"] = used_alias
                                pinned_alias = alt_alias
                                max_attempts += 1
                                break
                            if local_thoughts_emitted:
                                emitted_thoughts_prefix = final_res.thoughts
                            retry_mode = "refusal"
                            continue
                        if (
                            quota_holding
                            and can_retry_quota
                            and not extra_used
                            and not final_res.tool_calls
                            and _is_false_tool_quota_refusal(final_res.text)
                        ):
                            extra_used = True
                            if prefix_key:
                                _evict_cached_chat(used_alias, resolved.served_name, prefix_key)
                            if diag is not None:
                                diag["tool_quota_retried"] = True
                                diag["cache_hit"] = False
                            if local_thoughts_emitted:
                                emitted_thoughts_prefix = final_res.thoughts
                            retry_mode = "tool_quota"
                            continue
                        if diag is not None:
                            diag["thought_chars"] = len(final_res.thoughts)
                            if _is_canned_reply(final_res, attempt_thoughts):
                                _note_canned_reply(diag, final_res)
                                diag["refusal_unresolved"] = True
                        _note_stream_end(diag, chat_obj)
                        _store_cached_chat(
                            used_alias,
                            resolved.served_name,
                            messages,
                            final_res,
                            chat_obj,
                            tools_active=tools.active,
                            prefix_key=prefix_key,
                        )
                        if hasattr(service, "record_upstream_success"):
                            service.record_upstream_success(
                                used_alias,
                                expected_error_epoch=attempt_error_epoch,
                                model=served_model,
                            )
                        if diag is not None:
                            diag["retry_after_s"] = None
                        yielded_any = True
                        yield (final_res, True)
                        return
            finally:
                _release_attempt_slot(service, lease)
        except UpstreamError as exc:
            if exc.code == "upstream_overloaded" and hasattr(service, "record_upstream_overloaded"):
                backoff_s = service.record_upstream_overloaded(used_alias)
                retry_after = max(1, math.ceil(backoff_s))
                exc.retry_after = retry_after
                exc.should_retry = retryable_503_enabled()
                if diag is not None:
                    diag["retry_after_s"] = retry_after
                if (
                    not yielded_any
                    and not extra_used
                    and not upstream_failover_used
                    and not failover_used
                    and attempt + 1 < max_attempts
                    and hasattr(service, "try_failover")
                ):
                    next_alias = await service.try_failover(
                        used_alias,
                        exc.code,
                        model=requested,
                        allowed_aliases=allowed_aliases,
                    )
                    if next_alias:
                        extra_used = True
                        upstream_failover_used = True
                        failover_used = True
                        if diag is not None:
                            diag["failover_from"] = used_alias
                            diag["account"] = next_alias
                        pinned_alias = next_alias
                        continue
            elif exc.code == "upstream_error" and hasattr(service, "record_upstream_error"):
                err_code, http_status = error_numbers(exc)
                should_failover = service.record_upstream_error(
                    used_alias,
                    error_code=err_code,
                    http_status=http_status,
                    model=served_model,
                )
                if (
                    should_failover
                    and not yielded_any
                    and not extra_used
                    and not upstream_failover_used
                    and not failover_used
                    and attempt + 1 < max_attempts
                    and hasattr(service, "try_failover")
                ):
                    next_alias = await service.try_failover(
                        used_alias,
                        exc.code,
                        model=served_model,
                        allowed_aliases=allowed_aliases,
                    )
                    if next_alias:
                        extra_used = True
                        upstream_failover_used = True
                        failover_used = True
                        if diag is not None:
                            diag["failover_from"] = used_alias
                            diag["account"] = next_alias
                        pinned_alias = next_alias
                        continue
            elif not yielded_any and exc.code in FAILOVER_ELIGIBLE_CODES and hasattr(service, "try_failover"):
                if not upstream_failover_used and attempt + 1 < max_attempts:
                    next_alias = await service.try_failover(
                        used_alias,
                        exc.code,
                        model=requested,
                        allowed_aliases=allowed_aliases,
                    )
                    if next_alias:
                        failover_used = True
                        if diag is not None:
                            diag["failover_from"] = used_alias
                            diag["account"] = next_alias
                        pinned_alias = next_alias
                        continue
                elif hasattr(service, "record_failover_fault"):
                    service.record_failover_fault(used_alias, exc.code)
            raise
    raise UpstreamError("No healthy account available for generation.", 502, "upstream_error")
