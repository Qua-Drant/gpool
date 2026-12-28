"""Upstream generation, live thought streaming, tool calling, and refusal fallback."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass, field
from functools import lru_cache
import inspect
import itertools
import json
import math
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
    error_numbers,
    pinned_busy_error,
    retryable_503_enabled,
)
from .gemini_service import GeminiService, SessionState
from .model_selection import ModelNotAvailable, ResolvedModel, resolve
from .pool import FAILOVER_ELIGIBLE_CODES, UPSTREAM_ERROR_1095_CODE
from .tools import ParsedToolCall, ToolChoice, ToolSpec, parse_tool_calls
from .translation import InboundImage, PromptBundle, _mask_sys_paths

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
# Rule names reported by /v1/diag, in the order `_is_refusal` checks them.
_REFUSAL_RULE_GROUPS = (
    ("sentence", _REFUSAL_PREFIXES),
    ("zh_stem", _REFUSAL_ZH_STEMS),
    ("zh_text_ai_stem", _REFUSAL_ZH_TEXT_AI_STEMS),
)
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


def _refusal_rule(result: GenerationResult) -> str:
    """Name what marked a canned reply: `error_card` or `<group>:<1-based position>`, never any reply text."""
    if result.error_card:
        return "error_card"
    sample = _canon_refusal_text(result.text)
    for group, openings in _REFUSAL_RULE_GROUPS:
        for position, opening in enumerate(openings, 1):
            if sample.startswith(opening):
                return f"{group}:{position}"
    return "unknown"


def _note_canned_reply(diag: dict[str, Any] | None, result: GenerationResult) -> None:
    """Record one canned reply; `refusal_rules` lists the rule behind each of them in call order."""
    if diag is None:
        return
    if result.error_card:
        diag["error_card"] = True
    diag.setdefault("refusal_rules", []).append(_refusal_rule(result))


def _note_refusal_retry(diag: dict[str, Any] | None) -> None:
    if diag is not None:
        diag["refusal_retried"] = True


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
    quota_retry: bool = False,
) -> str:
    base = bundle.prompt
    if not tools.active:
        return base
    suffix = _TOOL_QUOTA_RETRY_NOTE if quota_retry else ""
    return f"{base}\n\n---\n\n{_build_neutral_tool_catalog(tools.specs, tools.choice)}\n{suffix}"


def _note_stream_end(diag: dict[str, Any] | None, stream_diag: dict[str, Any] | None) -> None:
    if diag is not None and stream_diag is not None:
        diag["stream_exit"] = str(stream_diag.get("stream_exit") or "")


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


def _client_gen_kwargs(
    fn: Any,
    stream_diag: dict[str, Any] | None = None,
    images: tuple[InboundImage, ...] = (),
) -> dict[str, Any]:
    extra_kw: dict[str, Any] = {}
    if stream_diag is not None and _supports_kwarg(fn, "stream_diag"):
        extra_kw["stream_diag"] = stream_diag
    if images:
        if _supports_kwarg(fn, "images"):
            extra_kw["images"] = tuple((img.data, img.mime_type) for img in images)
        else:
            raise ModelInvalidError("The active upstream client does not support image inputs.")
    return extra_kw


def finalize_tools(result: GenerationResult, tools: ToolContext) -> GenerationResult:
    if tools.active:
        calls, visible = parse_tool_calls(result.text)
        if calls:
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


def _max_attempts_for(service: Any, allowed_aliases: tuple[str, ...] | None) -> int:
    if allowed_aliases is not None:
        return max(1, len(allowed_aliases))
    if hasattr(service, "default_pool_slots"):
        return max(1, len(service.default_pool_slots()))
    return max(1, len(getattr(service, "slots", [None])))


async def _acquire_attempt_slot(
    service: Any,
    requested: str,
    *,
    allowed_aliases: tuple[str, ...] | None,
    pinned_alias: str | None,
    queue_scope_key: str,
    disconnect_check: Callable[[], Awaitable[bool]] | None,
    diag: dict[str, Any] | None,
    pinned_route: bool = False,
    batch_options: dict[str, Any] | None = None,
) -> tuple[str, Any]:
    if hasattr(service, "acquire_slot"):
        extra = batch_options or {}
        if pinned_route:
            lease = await service.acquire_slot(
                sticky_alias=allowed_aliases[0],
                model=requested,
                allowed_aliases=allowed_aliases,
                queue_scope_key=queue_scope_key,
                disconnect_check=disconnect_check,
                pinned=True,
                **extra,
            )
        elif pinned_alias is not None:
            lease = await service.acquire_slot(
                sticky_alias=pinned_alias,
                model=requested,
                allowed_aliases=(pinned_alias,),
                queue_scope_key=queue_scope_key,
                disconnect_check=disconnect_check,
                **extra,
            )
        else:
            lease = await service.acquire_slot(
                model=requested,
                allowed_aliases=allowed_aliases,
                queue_scope_key=queue_scope_key,
                disconnect_check=disconnect_check,
                **extra,
            )
        if diag is not None:
            diag["queue_wait_ms"] = round(float(diag.get("queue_wait_ms") or 0.0) + float(lease.queue_wait_ms or 0.0), 1)
            diag["paced_ms"] = round(float(diag.get("paced_ms") or 0.0) + float(lease.paced_ms or 0.0), 1)
        return lease.alias, lease
    if pinned_alias is not None:
        return pinned_alias, None
    if allowed_aliases:
        return allowed_aliases[0], None
    return getattr(service, "active_alias", None) or getattr(service, "alias", "main"), None


def _is_pinned_route(service: Any, allowed_aliases: tuple[str, ...] | None) -> bool:
    """A single-account scope: it cannot fail over, so upstream pressure is reported as 429."""
    return allowed_aliases is not None and len(allowed_aliases) == 1 and hasattr(service, "record_pinned_fault")


def _is_batch_route(service: Any, allowed_aliases: tuple[str, ...] | None) -> bool:
    """A scoped non-streaming request: background batch traffic that answers pressure with 429, never 502/503."""
    return allowed_aliases is not None and hasattr(service, "record_subpool_fault")


def _is_subpool_route(service: Any, allowed_aliases: tuple[str, ...] | None) -> bool:
    """A multi-account scope: a non-streaming request may try every account in it once."""
    return _is_batch_route(service, allowed_aliases) and len(allowed_aliases) > 1


def _subpool_failover_eligible(exc: UpstreamError) -> bool:
    return exc.code in ("upstream_overloaded", "upstream_error") or exc.code in FAILOVER_ELIGIBLE_CODES


# After upstream pressure on a sub-pool these only mean "this account cannot help": skip it, keep the 429 contract.
_SUBPOOL_SKIP_AFTER_PRESSURE = frozenset({"model_unavailable", "session_missing"})


def _can_serve(slot: Any, model: str) -> bool:
    state = slot.service.state
    if state is SessionState.TRIPPED or state is SessionState.CLOSED:
        return False
    if state is SessionState.AWAITING_OPERATOR:
        return bool(slot.psid)
    return not model or slot.service.supports_model(model) is not False


def _subpool_exclusions(service: Any, allowed_aliases: tuple[str, ...], tried: set[str], model: str) -> frozenset[str]:
    """Accounts a sub-pool request must not try next: those it already tried, and, once it has tried one,
    accounts that cannot serve the model."""
    if not tried:
        return frozenset()
    return frozenset(tried) | {
        slot.alias for slot in service.scoped_slots(allowed_aliases) if not _can_serve(slot, model)
    }


def _untried_in_scope(service: Any, allowed_aliases: tuple[str, ...], tried: set[str], model: str) -> bool:
    return any(
        slot.alias not in tried and _can_serve(slot, model) for slot in service.scoped_slots(allowed_aliases)
    )


def _scope_busy(service: Any, allowed_aliases: tuple[str, ...], model: str, diag: dict[str, Any] | None) -> UpstreamError:
    busy = pinned_busy_error(UPSTREAM_BUSY, retry_after=service.subpool_retry_after_s(allowed_aliases, model=model))
    if diag is not None:
        diag["retry_after_s"] = busy.retry_after
    return busy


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
    reasoning_effort: str | None = None,
    diag: dict[str, Any] | None = None,
    req_id: str = "",
    allowed_aliases: tuple[str, ...] | None = None,
    disconnect_check: Callable[[], Awaitable[bool]] | None = None,
    keep_canned_reply: bool = False,
) -> GenerationResult:
    """Non-streaming generation with failover.

    A scoped request is background batch traffic. On a multi-account scope it tries each account at most once
    on failover-eligible errors, healthy accounts first, and answers an exhausted scope under upstream pressure
    with 429 + Retry-After. On any scope a canned reply (error card or canned error sentence) that survives the
    usual retry is never returned with 200: the request moves on to another account or answers 429, unless
    ``keep_canned_reply`` asks for the reply itself.
    """
    max_attempts = _max_attempts_for(service, allowed_aliases)
    if diag is not None and hasattr(service, "accounts_without_model"):
        if allowed_aliases is not None:
            diag["model_skipped"] = service.accounts_without_model(requested, allowed_aliases=allowed_aliases)
        else:
            diag["model_skipped"] = service.accounts_without_model(requested)
    # One extra upstream request per client request at most: a tool-quota retry or 1x upstream failover.
    # The canned-refusal retry has its own single-use budget, capped by _MAX_REFUSAL_RETRY_CALLS.
    extra_used = False
    upstream_failover_used = False
    failover_used = False
    refusal_retry_used = False
    upstream_calls = 0
    pinned_alias: str | None = None
    pinned_route = _is_pinned_route(service, allowed_aliases)
    batch_route = _is_batch_route(service, allowed_aliases)
    subpool_route = _is_subpool_route(service, allowed_aliases)
    canned_is_busy = batch_route and not keep_canned_reply
    tried: set[str] = set()
    pressure_seen = False
    deadline_at = (time.monotonic() + service.pinned_queue_budget_s()) if subpool_route else None
    queue_scope_key = "" if allowed_aliases is None else ",".join(sorted(allowed_aliases))
    for attempt in itertools.count():
        if attempt >= max_attempts:
            break
        batch_options: dict[str, Any] | None = None
        if batch_route:
            batch_options = {"batch": True}
            if subpool_route:
                batch_options.update(
                    bounded=True,
                    exclude=_subpool_exclusions(service, allowed_aliases, tried, requested),
                    deadline_at=deadline_at,
                )
        used_alias, lease = await _acquire_attempt_slot(
            service,
            requested,
            allowed_aliases=allowed_aliases,
            pinned_alias=pinned_alias,
            queue_scope_key=queue_scope_key,
            disconnect_check=disconnect_check,
            diag=diag,
            pinned_route=pinned_route,
            batch_options=batch_options,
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

                    wire = prompt_with_tools(bundle, tools)
                    if diag is not None:
                        diag["wire_chars"] = len(wire)

                    bundle_images = getattr(bundle, "images", ()) or ()
                    stream_diag: dict[str, Any] = {}
                    extra_kw = _client_gen_kwargs(client.generate_content, stream_diag, bundle_images)
                    upstream_calls += 1
                    output = await client.generate_content(
                        wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                    )
                    text, thoughts = check_output(service, output)
                    final_res = finalize_tools(
                        GenerationResult(text, resolved, thoughts=thoughts, error_card=_output_error_card(output)), tools
                    )
                    if tools.active and not final_res.tool_calls and _is_false_tool_quota_refusal(final_res.text):
                        if not extra_used:
                            extra_used = True
                            if diag is not None:
                                diag["tool_quota_retried"] = True
                            stream_diag = {}
                            extra_kw = _client_gen_kwargs(client.generate_content, stream_diag, bundle_images)
                            wire_retry = prompt_with_tools(bundle, tools, quota_retry=True)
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
                    # A sub-pool does not retry a canned reply here: it moves on to an untried account below,
                    # chosen by the scheduler like any other attempt.
                    if (
                        not subpool_route
                        and not refusal_retry_used
                        and upstream_calls < _MAX_REFUSAL_RETRY_CALLS
                        and _is_canned_reply(final_res)
                    ):
                        _note_canned_reply(diag, final_res)
                        refusal_retry_used = True
                        _note_refusal_retry(diag)
                        alt_alias = _refusal_retry_alias(service, used_alias, requested, allowed_aliases)
                        if alt_alias is not None:
                            # Retry on another healthy account; the refusing account gets no fault and no cooldown.
                            if diag is not None:
                                diag["refusal_retry_from"] = used_alias
                            pinned_alias = alt_alias
                            max_attempts += 1
                            continue
                        stream_diag = {}
                        extra_kw = _client_gen_kwargs(client.generate_content, stream_diag, bundle_images)
                        wire_same = prompt_with_tools(bundle, tools)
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
                    _note_stream_end(diag, stream_diag)
                    # A canned reply on a scoped route is neither a fault nor a success for the account. Unless
                    # the caller keeps it, it is handled after the upstream operation closes.
                    canned_reply = batch_route and _is_canned_reply(final_res)
                    if not canned_reply:
                        if hasattr(service, "record_upstream_success"):
                            service.record_upstream_success(
                                used_alias,
                                expected_error_epoch=attempt_error_epoch,
                                model=served_model,
                            )
                        if pinned_route:
                            service.record_pinned_success(used_alias, lease_epoch=getattr(lease, "pinned_epoch", 0))
                    if not canned_is_busy or not canned_reply:
                        if diag is not None:
                            diag["retry_after_s"] = None
                        return final_res
            finally:
                _release_attempt_slot(service, lease)
        except UpstreamError as exc:
            skip_after_pressure = pressure_seen and exc.code in _SUBPOOL_SKIP_AFTER_PRESSURE
            if subpool_route and (_subpool_failover_eligible(exc) or skip_after_pressure):
                if not skip_after_pressure:
                    err_code, http_status = error_numbers(exc)
                    service.record_subpool_fault(
                        used_alias,
                        exc.code,
                        error_code=err_code,
                        http_status=http_status,
                        model=served_model if exc.code == "upstream_error" else requested,
                    )
                tried.add(used_alias)
                pressure_seen = pressure_seen or _is_upstream_pressure(exc)
                if diag is not None:
                    diag["failover_from"] = used_alias
                if attempt + 1 < max_attempts and _untried_in_scope(service, allowed_aliases, tried, requested):
                    pinned_alias = None
                    continue
                if pressure_seen:
                    raise _scope_busy(service, allowed_aliases, requested, diag)
                raise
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
        # Reached only for a canned reply on a scoped route: try an untried account, else answer 429.
        tried.add(used_alias)
        pressure_seen = True
        if subpool_route and attempt + 1 < max_attempts and _untried_in_scope(service, allowed_aliases, tried, requested):
            pinned_alias = None
            continue
        raise _scope_busy(service, allowed_aliases, requested, diag)
    if subpool_route and pressure_seen:
        raise _scope_busy(service, allowed_aliases, requested, diag)
    raise UpstreamError("No healthy account available for generation.", 502, "upstream_error")


async def stream_generation(
    service: Any,
    requested: str,
    bundle: PromptBundle,
    tools: ToolContext,
    response_started: list[bool],
    *,
    reasoning_effort: str | None = None,
    diag: dict[str, Any] | None = None,
    req_id: str = "",
    allowed_aliases: tuple[str, ...] | None = None,
    disconnect_check: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[tuple[GenerationResult, bool]]:
    max_attempts = _max_attempts_for(service, allowed_aliases)
    if diag is not None and hasattr(service, "accounts_without_model"):
        if allowed_aliases is not None:
            diag["model_skipped"] = service.accounts_without_model(requested, allowed_aliases=allowed_aliases)
        else:
            diag["model_skipped"] = service.accounts_without_model(requested)
    # One extra upstream request per client request at most: a tool-quota retry or 1x upstream failover.
    # The canned-refusal retry has its own single-use budget, capped by _MAX_REFUSAL_RETRY_CALLS.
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

                        wire = prompt_with_tools(
                            bundle,
                            tools,
                            quota_retry=attempt_quota_retry,
                        )
                        if diag is not None:
                            diag["wire_chars"] = len(wire)

                        bundle_images = getattr(bundle, "images", ()) or ()
                        stream_diag: dict[str, Any] = {}
                        extra_kw = _client_gen_kwargs(client.generate_content_stream, stream_diag, bundle_images)
                        widget_stripper = _IncrementalWidgetStripper()
                        text_guard = _IncrementalOutputGuard()
                        thought_guard = _IncrementalOutputGuard()
                        upstream_calls += 1
                        can_retry_refusal = not refusal_retry_used and upstream_calls < _MAX_REFUSAL_RETRY_CALLS
                        stream = client.generate_content_stream(
                            wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                        )
                        async with aclosing(stream):
                            async for output in stream:
                                text, thoughts = check_output_incremental(
                                    service, output, widget_stripper, text_guard, thought_guard
                                )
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
                                        if diag is not None:
                                            diag["tool_quota_retried"] = True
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
                            if diag is not None:
                                diag["tool_quota_retried"] = True
                            if local_thoughts_emitted:
                                emitted_thoughts_prefix = final_res.thoughts
                            retry_mode = "tool_quota"
                            continue
                        if diag is not None:
                            diag["thought_chars"] = len(final_res.thoughts)
                            if _is_canned_reply(final_res, attempt_thoughts):
                                _note_canned_reply(diag, final_res)
                                diag["refusal_unresolved"] = True
                        _note_stream_end(diag, stream_diag)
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
