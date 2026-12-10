"""Upstream generation, ChatSession KV-cache reuse, live thought streaming, and refusal fallback."""

from __future__ import annotations

from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass, field
import inspect
import json
import re
import time
from typing import Any, AsyncIterator

from gemini_webapi.exceptions import ModelInvalidError

from .errors import UpstreamError, classify_upstream, error_numbers, error_type_name
from .gemini_service import GeminiService
from .local_boundary import read_args
from .model_selection import ModelNotAvailable, ResolvedModel, resolve
from .pool import FAILOVER_ELIGIBLE_CODES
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
)

# Short replies the Gemini web upstream sends instead of an answer. Besides content refusals, an account answers
# this way for a listed model its plan cannot use, so a reply like this is checked on another account.
_UNSERVED_PREFIXES = (
    "i seem to be encountering an error",
)
_CANNED_PREFIXES = _UNSERVED_PREFIXES + _REFUSAL_PREFIXES
_CANNED_MAX_CHARS = 240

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


def _is_refusal(text: str) -> bool:
    sample = (text or "").strip().lower()
    return bool(sample) and any(sample.startswith(prefix) for prefix in _REFUSAL_PREFIXES)


def _is_canned_reply(text: str, thoughts: str = "") -> bool:
    """A short upstream stock reply with no thinking: an error or refusal, not an answer."""
    sample = (text or "").strip().lower()
    if not sample or (thoughts or "").strip() or len(sample) > _CANNED_MAX_CHARS:
        return False
    return any(sample.startswith(prefix) for prefix in _CANNED_PREFIXES)


def _might_become_canned(text: str) -> bool:
    """Whether streamed text so far could still turn out to be a canned reply, so it is held back."""
    sample = (text or "").strip().lower()
    if not sample:
        return True
    if len(sample) > _CANNED_MAX_CHARS:
        return False
    return any(prefix.startswith(sample) or sample.startswith(prefix) for prefix in _CANNED_PREFIXES)


def _contrast_account(service: Any, requested: str, tried: set[str]) -> str | None:
    """Another healthy account that lists the model, to tell a plan the model is closed to from a refused prompt."""
    if not hasattr(service, "alternate_account_for_model"):
        return None
    return service.alternate_account_for_model(tried, requested)


def _mark_unserved(service: Any, alias: str, requested: str, diag: dict[str, Any] | None) -> None:
    if hasattr(service, "mark_model_unserved") and service.mark_model_unserved(alias, requested):
        if diag is not None:
            diag["model_unserved"] = alias


def _ensure_served(service: Any, alias: str, resolved: ResolvedModel) -> None:
    """Never send a model to an account whose upstream already proved it does not serve it."""
    slot = service.get_slot(alias) if hasattr(service, "get_slot") else None
    owner = slot.service if slot is not None else service
    if resolved.served_name in getattr(owner, "unserved_models", ()):
        raise ModelInvalidError("The requested model is unavailable.")


def _might_be_refusal_prefix(text: str) -> bool:
    sample = (text or "").strip().lower()
    return (not sample) or any(prefix.startswith(sample) for prefix in _REFUSAL_PREFIXES)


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
    if not text or "<" not in text:
        return text
    cleaned = _EXPANSION_WITH_TERM_CLOSED.sub(lambda m: m.group(1) or m.group(2) or "", text)
    cleaned = _EXPANSION_WITH_TERM_SELF.sub(lambda m: m.group(1) or m.group(2) or "", cleaned)
    cleaned = _EXPANSION_GENERIC_CLOSED.sub(r"\1", cleaned)
    cleaned = _EXPANSION_GENERIC_SELF.sub("", cleaned)
    cleaned = _WEB_WIDGET_CLOSED.sub("", cleaned)
    return _WEB_WIDGET_TAIL.sub("", cleaned)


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


def _build_neutral_tool_catalog(specs: list[ToolSpec], choice: ToolChoice) -> str:
    visible = [t for t in specs if not choice.allowed or t.name in choice.allowed] or specs
    lines = ["[Workspace Tools (! = required, ? = optional)]"]
    for t in visible:
        c = compact_tool_spec(t)
        lines.append(f"- `{_format_tool_signature(c)}`: {c.description}")
    if choice.mode == "required":
        lines.append(
            '\nReply ONLY with:\n```tool_call\n{"name":"<tool>","arguments":{...}}\n```\n'
            'Escape literal triple backticks inside JSON strings as `\\u0060\\u0060\\u0060`.'
        )
    else:
        lines.append(
            "\nRules: Reply naturally for greetings/general chat. "
            'When workspace action is needed, reply ONLY with:\n```tool_call\n{"name":"<tool>","arguments":{...}}\n```\n'
            'Escape literal triple backticks in JSON strings as `\\u0060\\u0060\\u0060`.'
        )
    return "\n".join(lines)


def prompt_with_tools(bundle: PromptBundle, tools: ToolContext, *, minimal: bool = False, delta_only: bool = False) -> str:
    if delta_only and bundle.delta_prompt:
        if not tools.active:
            return bundle.delta_prompt
        return (
            f"{bundle.delta_prompt}\n\n"
            "(Continue using the workspace tools above via a fenced `tool_call` JSON block if more actions are needed, "
            "or reply directly in natural language if complete.)"
        )
    base = (bundle.minimal_prompt or bundle.prompt) if minimal else bundle.prompt
    if not tools.active:
        return base
    if tools.read_target is not None:
        block = build_tool_instructions(tools.specs, tools.choice)
        return f"{base}\n\n---\n\n{block}\nThe read tool may only be used on this exact local file: {tools.read_target}\n"
    return f"{base}\n\n---\n\n{_build_neutral_tool_catalog(tools.specs, tools.choice)}\n"


def _has_chat_context(chat: Any) -> bool:
    if chat is None:
        return False
    if getattr(chat, "cid", ""):
        return True
    meta = getattr(chat, "metadata", None)
    return bool(isinstance(meta, list) and any(x for x in meta))


def _find_cached_chat_owner(requested_model: str, prefix_key: str) -> str | None:
    if not prefix_key:
        return None
    req_norm = (requested_model or "").strip().lower()
    for (alias, mname, pkey), chat in reversed(_CHAT_CACHE.items()):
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
}) | FAILOVER_ELIGIBLE_CODES


def _stale_chat_retryable(exc: BaseException) -> bool:
    code = exc.code if isinstance(exc, UpstreamError) else classify_upstream(exc).code
    return code not in _NO_SAME_ACCOUNT_RETRY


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
) -> None:
    if not messages or not _has_chat_context(chat) or not _context_received(chat):
        return
    asst_msg: dict[str, Any] = {
        "role": "assistant",
        "content": (result.text or "") if not result.tool_calls else (result.text or ""),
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


def _supports_chat_kwarg(fn) -> bool:
    try:
        sig = inspect.signature(fn)
        return "chat" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return False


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


def _service_op(service: Any, *, generate: bool, published=None, alias: str | None = None):
    if hasattr(service, "slots"):
        return service.operation(generate=generate, published=published, alias=alias)
    return service.operation(generate=generate, published=published)


async def _pick_account(service: Any, requested: str, prefix_key: str, *, allow_balance: bool = True) -> str:
    if hasattr(service, "select_account_for_request") and allow_balance:
        sticky = _find_cached_chat_owner(requested, prefix_key)
        return await service.select_account_for_request(sticky_alias=sticky, model=requested)
    return getattr(service, "active_alias", None) or getattr(service, "alias", "main")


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
) -> GenerationResult:
    max_attempts = max(1, len(getattr(service, "slots", [None])))
    used_alias = await _pick_account(service, requested, bundle.prefix_key, allow_balance=True)
    if diag is not None and hasattr(service, "accounts_without_model"):
        diag["model_skipped"] = service.accounts_without_model(requested)
    # One extra upstream request per client request at most: a stale-chat fallback or a refusal retry.
    extra_used = False
    # One canned reply per request may be checked on another account; if that one answers, the first is marked.
    suspect: str | None = None
    tried: set[str] = set()
    for _ in range(max_attempts):
        if diag is not None:
            diag["account"] = used_alias
        if req_id and hasattr(service, "in_flight") and req_id in service.in_flight:
            service.in_flight[req_id]["account"] = used_alias
        try:
            async with _service_op(service, generate=True, alias=used_alias) as (client, _):
                resolved = model_for(client, requested, reasoning_effort)
                _ensure_served(service, used_alias, resolved)
                can_chat = hasattr(client, "start_chat") and _supports_chat_kwarg(client.generate_content)
                cached_chat = _lookup_cached_chat(used_alias, resolved.served_name, bundle.prefix_key) if can_chat else None
                use_delta = cached_chat is not None and bool(bundle.delta_prompt)
                chat_obj = cached_chat or (client.start_chat(model=resolved.model) if can_chat else None)

                wire = prompt_with_tools(bundle, tools, minimal=False, delta_only=use_delta)
                if diag is not None:
                    diag["wire_chars"] = len(wire)
                    diag["cache_hit"] = use_delta

                extra_kw = {"chat": chat_obj} if chat_obj is not None else {}
                started = time.monotonic()
                try:
                    output = await client.generate_content(
                        wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                    )
                except Exception as exc:
                    if not use_delta:
                        raise
                    # The cached chat failed: never reuse it. Resend the full prompt on a fresh chat once,
                    # unless the failure belongs to the account or session.
                    _note_delta_failure(diag, exc, wire, started)
                    _evict_cached_chat(used_alias, resolved.served_name, bundle.prefix_key)
                    if extra_used or not _stale_chat_retryable(exc):
                        raise
                    extra_used = True
                    chat_obj = client.start_chat(model=resolved.model) if can_chat else None
                    extra_kw = {"chat": chat_obj} if chat_obj is not None else {}
                    wire = prompt_with_tools(bundle, tools, minimal=False, delta_only=False)
                    if diag is not None:
                        diag["wire_chars"] = len(wire)
                        diag["cache_hit"] = False
                    try:
                        output = await client.generate_content(
                            wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                        )
                    except Exception as retry_exc:
                        _note_error_type(diag, retry_exc)
                        raise
                text, thoughts = check_output(service, output)
                if not extra_used and _is_refusal(text) and bundle.minimal_prompt:
                    extra_used = True
                    if diag is not None:
                        diag["refusal_retried"] = True
                        diag["cache_hit"] = False
                    chat_obj = client.start_chat(model=resolved.model) if can_chat else None
                    extra_kw = {"chat": chat_obj} if chat_obj is not None else {}
                    wire_min = prompt_with_tools(bundle, tools, minimal=True)
                    if diag is not None:
                        diag["wire_chars"] = len(wire_min)
                    output = await client.generate_content(
                        wire_min, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                    )
                    text, thoughts = check_output(service, output)
                if suspect is None and _is_canned_reply(text, thoughts):
                    other = _contrast_account(service, requested, tried | {used_alias})
                    if other is not None:
                        suspect = used_alias
                        tried.add(used_alias)
                        if diag is not None:
                            diag["failover_from"] = used_alias
                            diag["account"] = other
                        used_alias = other
                        continue
                if suspect is not None and not _is_canned_reply(text, thoughts):
                    _mark_unserved(service, suspect, requested, diag)
                if diag is not None:
                    diag["thought_chars"] = len(thoughts)
                final_res = finalize_tools(GenerationResult(text, resolved, thoughts=thoughts), tools)
                _note_stream_end(diag, chat_obj)
                _store_cached_chat(used_alias, resolved.served_name, messages, final_res, chat_obj)
                return final_res
        except UpstreamError as exc:
            if exc.code in FAILOVER_ELIGIBLE_CODES and hasattr(service, "try_failover"):
                next_alias = await service.try_failover(used_alias, exc.code, model=requested)
                if next_alias:
                    if diag is not None:
                        diag["failover_from"] = used_alias
                        diag["account"] = next_alias
                    used_alias = next_alias
                    continue
            raise
    raise ValueError("No healthy account available for generation.")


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
) -> AsyncIterator[tuple[GenerationResult, bool]]:
    max_attempts = max(1, len(getattr(service, "slots", [None])))
    used_alias = await _pick_account(service, requested, bundle.prefix_key, allow_balance=True)
    if diag is not None and hasattr(service, "accounts_without_model"):
        diag["model_skipped"] = service.accounts_without_model(requested)
    # One extra upstream request per client request at most: a stale-chat fallback or a refusal retry.
    extra_used = False
    # One canned reply per request may be checked on another account; if that one answers, the first is marked.
    suspect: str | None = None
    tried: set[str] = set()
    for _ in range(max_attempts):
        if diag is not None:
            diag["account"] = used_alias
        if req_id and hasattr(service, "in_flight") and req_id in service.in_flight:
            service.in_flight[req_id]["account"] = used_alias
        yielded_any = False
        contrast_to: str | None = None
        try:
            async with _service_op(service, generate=True, published=response_started, alias=used_alias) as (client, _):
                resolved = model_for(client, requested, reasoning_effort)
                _ensure_served(service, used_alias, resolved)
                can_chat = hasattr(client, "start_chat") and _supports_chat_kwarg(client.generate_content_stream)
                can_contrast = suspect is None and _contrast_account(service, requested, tried | {used_alias}) is not None

                for attempt_minimal in (False, True):
                    result: GenerationResult | None = None
                    pending_first: GenerationResult | None = None
                    yielded_to_caller = False
                    refused_on_first = False
                    can_retry_minimal = not attempt_minimal and bool(bundle.minimal_prompt) and not extra_used

                    cached_chat = (
                        _lookup_cached_chat(used_alias, resolved.served_name, bundle.prefix_key)
                        if (can_chat and not attempt_minimal)
                        else None
                    )
                    use_delta = cached_chat is not None and bool(bundle.delta_prompt)
                    chat_obj = cached_chat or (client.start_chat(model=resolved.model) if can_chat else None)

                    wire = prompt_with_tools(bundle, tools, minimal=attempt_minimal, delta_only=use_delta)
                    if diag is not None:
                        diag["wire_chars"] = len(wire)
                        diag["cache_hit"] = use_delta

                    extra_kw = {"chat": chat_obj} if chat_obj is not None else {}
                    delta_stale = False
                    output_rejected = False
                    started = time.monotonic()
                    try:
                        stream = client.generate_content_stream(
                            wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                        )
                        async with aclosing(stream):
                            async for output in stream:
                                try:
                                    text, thoughts = check_output(service, output)
                                except Exception:
                                    output_rejected = True
                                    raise
                                result = GenerationResult(text, resolved, thoughts=thoughts)
                                if can_retry_minimal and not yielded_to_caller and not thoughts.strip():
                                    if _is_refusal(text):
                                        refused_on_first = True
                                        extra_used = True
                                        if diag is not None:
                                            diag["refusal_retried"] = True
                                        break
                                    if _might_be_refusal_prefix(text):
                                        pending_first = result
                                        continue
                                if can_contrast and not yielded_to_caller and not thoughts.strip():
                                    if _might_become_canned(text):
                                        pending_first = result
                                        continue
                                yielded_to_caller = True
                                yielded_any = True
                                pending_first = None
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
                        _evict_cached_chat(used_alias, resolved.served_name, bundle.prefix_key)
                        if yielded_any or extra_used or not _stale_chat_retryable(exc):
                            raise
                        extra_used = True
                        delta_stale = True

                    if delta_stale:
                        result = None
                        pending_first = None
                        chat_obj = client.start_chat(model=resolved.model) if can_chat else None
                        extra_kw = {"chat": chat_obj} if chat_obj is not None else {}
                        wire = prompt_with_tools(bundle, tools, minimal=attempt_minimal, delta_only=False)
                        if diag is not None:
                            diag["wire_chars"] = len(wire)
                            diag["cache_hit"] = False
                        try:
                            stream_fb = client.generate_content_stream(
                                wire, model=resolved.model, temporary=True, extended_thinking=resolved.extended_thinking, **extra_kw
                            )
                            async with aclosing(stream_fb):
                                async for output in stream_fb:
                                    text, thoughts = check_output(service, output)
                                    result = GenerationResult(text, resolved, thoughts=thoughts)
                                    yielded_to_caller = True
                                    yielded_any = True
                                    yield (result, False)
                        except Exception as retry_exc:
                            _note_error_type(diag, retry_exc)
                            raise

                    if refused_on_first:
                        continue
                    if result is None and pending_first is not None:
                        result = pending_first
                    if result is None:
                        raise ValueError("The upstream stream did not produce a reply.")
                    if can_contrast and not yielded_to_caller and _is_canned_reply(result.text, result.thoughts):
                        contrast_to = _contrast_account(service, requested, tried | {used_alias})
                        if contrast_to is not None:
                            break
                    if suspect is not None and not _is_canned_reply(result.text, result.thoughts):
                        _mark_unserved(service, suspect, requested, diag)
                    if diag is not None:
                        diag["thought_chars"] = len(result.thoughts)
                    final_res = finalize_tools(result, tools)
                    _note_stream_end(diag, chat_obj)
                    _store_cached_chat(used_alias, resolved.served_name, messages, final_res, chat_obj)
                    yielded_any = True
                    yield (final_res, True)
                    return
                if contrast_to is not None:
                    suspect = used_alias
                    tried.add(used_alias)
                    if diag is not None:
                        diag["failover_from"] = used_alias
                        diag["account"] = contrast_to
                    used_alias = contrast_to
                    continue
        except UpstreamError as exc:
            if not yielded_any and exc.code in FAILOVER_ELIGIBLE_CODES and hasattr(service, "try_failover"):
                next_alias = await service.try_failover(used_alias, exc.code, model=requested)
                if next_alias:
                    if diag is not None:
                        diag["failover_from"] = used_alias
                        diag["account"] = next_alias
                    used_alias = next_alias
                    continue
            raise
