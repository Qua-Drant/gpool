"""OpenAI Chat Completions router with live reasoning stream, <1ms local title fast-path, and /v1/diag."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import aclosing, suppress
from datetime import datetime
import os
import re
import time
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response, StreamingResponse
import orjson

from .auth import require_api_key
from .errors import ClientDisconnectedError, MISSING, UpstreamError, detached, error_numbers, error_type_name
from .gemini_service import SessionState
from . import image_generation
from .generation import ToolContext, _build_neutral_tool_catalog, run_generation, stream_generation
from .local_boundary import NAME, fail, validated_body
from .prompt_filter import drain_warnings, filter_message
from .tools import choice_from_openai, tools_from_openai
from .translation import _mask_sys_paths, _text_from_content, messages_to_prompt

router = APIRouter(tags=["openai"], dependencies=[Depends(require_api_key)])

TOOL_FENCE = re.compile(
    r"(?:^|\n)[ \t]*```[ \t]*(?:tool_call|tool_code|toolcall)\b"
    r"|(?:^|\n)[ \t]*```[ \t]*json[ \t]*\r?\n[ \t]*\{\s*\"(?:name|tool|function)\"\s*:",
    re.I,
)
_FIRST_NON_WS_RE = re.compile(r"\S")
_SECRET_SHAPE_RE = re.compile(
    r"(?:[0-9a-fA-F]{64}|__Secure-1PSID(?:TS)?=[^\s;]+|SAPISID=[^\s;]+|OSID=[^\s;]+)",
    re.I,
)
_TITLE_MSG_TAG_RE = re.compile(r"<message>([\s\S]*?)</message>", re.I)
_REMINDER_RE = re.compile(r"<(?:system-reminder|system-update)\b[^>]*>[\s\S]*?</(?:system-reminder|system-update)>", re.I)
_SCOPE_ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$", re.ASCII)
_SCOPE_MAX_LEN = 128
_SCOPE_MAX_ITEMS = 16
_DIAG_LOG: deque[dict] = deque(maxlen=15)
# Canned-refusal samples outlive the short request ring; memory only, never prompt or reply text.
_REFUSAL_LOG: deque[dict] = deque(maxlen=50)
_REFUSAL_SAMPLE_KEYS = (
    "time",
    "started_at",
    "account",
    "refusal_retry_from",
    "failover_from",
    "route_scope",
    "model",
    "stream",
    "msgs",
    "prompt_chars",
    "wire_chars",
    "tool_quota_retried",
    "refusal_retried",
    "refusal_unresolved",
    "refusal_rules",
    "error_card",
    "status_code",
    "status",
    "total_s",
)
REASONING_PLACEHOLDER = "哈基米思考中…\n"


def _parse_scope_string(raw: str, *, allow_outer_ws: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, str):
        fail(400, "invalid_account_scope", "Invalid account route scope.")
    text = raw.strip() if allow_outer_ws else raw
    if not text or len(text) > _SCOPE_MAX_LEN:
        fail(400, "invalid_account_scope", "Account route scope must be 1..128 ASCII characters.")
    parts = text.split(",")
    if len(parts) > _SCOPE_MAX_ITEMS:
        fail(400, "invalid_account_scope", "Account route scope exceeds maximum alias count.")
    deduped: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not _SCOPE_ALIAS_RE.fullmatch(part):
            fail(400, "invalid_account_scope", "Account alias in route scope contains invalid characters.")
        if part not in seen:
            seen.add(part)
            deduped.append(part)
    return tuple(deduped)


def _resolve_request_scope(
    request: Request,
    service,
    *,
    path_scope: str | None = None,
) -> tuple[tuple[str, ...] | None, str, str]:
    """Validate optional path/header account scope against known pool aliases (fail-closed)."""
    raw_headers = request.headers.getlist("x-gpool-account")
    if len(raw_headers) > 1:
        fail(400, "invalid_account_scope", "Duplicate X-GPool-Account header.")
    header_scope = raw_headers[0] if raw_headers else None

    if path_scope is None and header_scope is None:
        return None, "", "default"

    if path_scope is not None and header_scope is not None:
        p_aliases = _parse_scope_string(path_scope, allow_outer_ws=False)
        h_aliases = _parse_scope_string(header_scope, allow_outer_ws=True)
        if set(p_aliases) != set(h_aliases):
            fail(400, "conflicting_account_scope", "Path account scope conflicts with X-GPool-Account header.")
        aliases = p_aliases
        source = "path"
    elif path_scope is not None:
        aliases = _parse_scope_string(path_scope, allow_outer_ws=False)
        source = "path"
    else:
        aliases = _parse_scope_string(header_scope or "", allow_outer_ws=True)
        source = "header"

    if hasattr(service, "_by_alias"):
        missing = [a for a in aliases if a not in service._by_alias]
    else:
        known = getattr(service, "alias", "main")
        missing = [a for a in aliases if a != known]
    if missing:
        fail(404, "unknown_account_scope", "Requested account scope was not found in the active pool.")
    return aliases, ",".join(aliases), source


def _format_log_note(route_scope: str, *parts: str) -> str:
    items = [p for p in parts if p]
    if route_scope:
        items.insert(0, f"[{route_scope}]")
    return " ".join(items)


def _retry_flags(diag: dict) -> list[str]:
    """History-row markers for same-request retries (canned refusal or error card, tool quota) and error cards."""
    flags = []
    if diag.get("error_card"):
        flags.append("错误卡片")
    if diag.get("refusal_retried"):
        source = diag.get("refusal_retry_from")
        flags.append(f"拒答重试<-{source}" if source else "拒答重试")
    if diag.get("tool_quota_retried"):
        flags.append("工具额度重试")
    return flags


def _try_local_title(messages: list[dict], tools_active: bool) -> str | None:
    """Detect OpenCode's auxiliary auto-title prompt and synthesize a clean title locally in <1ms,
    saving 50% of upstream quota calls and avoiding Google's per-account anti-burst queue delay."""
    if tools_active or len(messages) < 2:
        return None
    if any(isinstance(m.get("content"), list) for m in messages):
        return None
    sys_text = "\n".join(
        str(m.get("content") or "") for m in messages if m.get("role") in ("system", "developer")
    )
    if "you name conversations so the user can find them later" not in sys_text.lower():
        return None
    last_user = str(messages[-1].get("content") or "")
    if "reply with only the title" not in last_user.lower():
        return None

    matches = _TITLE_MSG_TAG_RE.findall(last_user)
    raw = matches[-1] if matches else last_user
    cleaned = _REMINDER_RE.sub("", filter_message(raw, role="user", view="title"))
    for line in cleaned.splitlines():
        s = line.strip().lstrip("#-*>` ").strip()
        if not s or s.lower().startswith("reply with only the title"):
            continue
        s = re.sub(r"\s+", " ", s)
        # Split on sentence boundary if long
        clause = re.split(r"[。！？!?；;\n]", s, maxsplit=1)[0].strip() or s
        return clause[:28].rstrip("，,、:： ") or "New chat"
    return "New chat"


def _surface_filter_warnings(service) -> None:
    for message in drain_warnings():
        if hasattr(service, "last_notice"):
            service.last_notice = f"提示词过滤插件告警: {message}"


def _at_line_start(text: str, pos: int) -> bool:
    """Return True if only horizontal whitespace precedes pos on its line."""
    nl = text.rfind("\n", 0, pos)
    for i in range(nl + 1, pos):
        if text[i] not in " \t":
            return False
    return True


def _could_become_tool_fence(after: str) -> bool:
    """True if text immediately following a ``` could still form a TOOL_FENCE match as more chars arrive."""
    s = after.lstrip(" \t").lower()
    if not s:
        return True
    for tag in ("tool_call", "tool_code", "toolcall", "json"):
        if tag.startswith(s):
            return True
    if s.startswith("json"):
        rest = s[4:].lstrip(" \t")
        if not rest or rest == "\r":
            return True
        if rest.startswith("\r\n"):
            rest = rest[2:]
        elif rest.startswith("\n"):
            rest = rest[1:]
        else:
            return False
        rest = rest.lstrip(" \t")
        if not rest:
            return True
        if not rest.startswith("{"):
            return False
        rest = rest[1:].lstrip()
        if not rest:
            return True
        if not rest.startswith('"'):
            return False
        key = rest[1:]
        for name in ("name", "tool", "function"):
            if name.startswith(key):
                return True
            if key.startswith(name + '"'):
                after_q = key[len(name) + 1 :].lstrip()
                return not after_q or after_q.startswith(":")
        return False
    return False


def _partial_fence_tail_len(text: str) -> int:
    if not text or "`" not in text[-40:]:
        return 0
    tail = text[-40:]
    idx = tail.rfind("```")
    if idx != -1:
        abs_idx = len(text) - (len(tail) - idx)
        if _at_line_start(text, abs_idx) and _could_become_tool_fence(tail[idx + 3 :]):
            return len(tail) - idx
    if text.endswith("``") and _at_line_start(text, len(text) - 2):
        return 2
    if text.endswith("`") and _at_line_start(text, len(text) - 1):
        return 1
    return 0


def _record_diag(diag: dict) -> None:
    _DIAG_LOG.append(diag)
    if diag.get("refusal_retried") or diag.get("refusal_unresolved"):
        _REFUSAL_LOG.append({key: diag.get(key) for key in _REFUSAL_SAMPLE_KEYS})


def _safe_diag_preview(service, snippet: str) -> str:
    if not snippet:
        return ""
    cleaned = _SECRET_SHAPE_RE.sub("<redacted>", _mask_sys_paths(snippet))
    try:
        service.guard_output(cleaned)
    except Exception:
        return "[redacted]"
    return cleaned


def _diag_preview(service, head: str, tail: str) -> dict[str, str]:
    """Redacted prompt previews for /v1/diag. Off unless GPOOL_DIAG_PREVIEW is set, so none are kept by default."""
    if os.environ.get("GPOOL_DIAG_PREVIEW", "").strip().lower() not in ("1", "true", "yes", "on"):
        return {}
    return {"prompt_head": _safe_diag_preview(service, head), "prompt_tail": _safe_diag_preview(service, tail)}


@router.get("/v1/diag")
async def get_diagnostics() -> dict:
    return {
        "count": len(_DIAG_LOG),
        "recent_requests": list(_DIAG_LOG),
        "refusal_count": len(_REFUSAL_LOG),
        "recent_refusals": list(_REFUSAL_LOG),
    }


@router.get("/v1/status")
async def get_status(request: Request) -> dict:
    service = request.app.state.gemini
    if hasattr(service, "snapshot"):
        return service.snapshot()
    return {
        "status": "RUNNING" if getattr(service, "client", None) is not None else "IDLE",
        "active_alias": getattr(service, "alias", "main"),
        "active_quota": service.quota_summary() if hasattr(service, "quota_summary") else {},
        "recent_logs": list(_DIAG_LOG)[-10:],
    }


async def _list_models_impl(request: Request, *, path_scope: str | None = None) -> dict:
    service = request.app.state.gemini
    allowed_aliases, _, _ = _resolve_request_scope(request, service, path_scope=path_scope)

    if not hasattr(service, "scoped_slots") or (
        allowed_aliases is None and not getattr(service, "reserved_aliases", None)
    ):
        async with service.operation() as (client, _):
            data = []
            for model in client.list_models() or []:
                if NAME.fullmatch(model.model_name) and model.is_available:
                    service.guard_output(model.model_name)
                    data.append({"id": model.model_name, "object": "model", "created": 0, "owned_by": "gemini"})
        return {"object": "list", "data": data}

    candidates = service.scoped_slots(allowed_aliases)
    if not candidates:
        raise detached(MISSING)
    await service.ensure_scope_ready(allowed_aliases)

    active_candidates = [s for s in candidates if s.service.state is SessionState.ACTIVE]
    if not active_candidates:
        candidates[0].service.check()

    seen_ids: set[str] = set()
    data = []
    for slot in active_candidates:
        async with slot.service.operation() as (client, _):
            for model in client.list_models() or []:
                if NAME.fullmatch(model.model_name) and model.is_available and model.model_name not in seen_ids:
                    service.guard_output(model.model_name)
                    seen_ids.add(model.model_name)
                    data.append({"id": model.model_name, "object": "model", "created": 0, "owned_by": "gemini"})
    return {"object": "list", "data": data}


@router.get("/v1/models")
async def list_models(request: Request) -> dict:
    return await _list_models_impl(request)


@router.get("/a/{scope}/v1/models")
async def list_models_scoped(scope: str, request: Request) -> dict:
    return await _list_models_impl(request, path_scope=scope)


IMAGE_TOKEN_ESTIMATE = 300


def estimate_tokens(*parts: str, image_count: int = 0) -> int:
    """Conservatively estimate token count for mixed English/code/CJK text and attached images."""
    image_tokens = max(0, int(image_count)) * IMAGE_TOKEN_ESTIMATE
    ascii_half = 0
    extra_bytes = 0
    for part in parts:
        if not part:
            continue
        plen = len(part)
        if part.isascii():
            ascii_half += 2 * plen
        else:
            encoded_len = len(part.encode("utf-8", "ignore"))
            eff_len = min(plen, encoded_len)
            ex = encoded_len - eff_len
            extra_bytes += ex
            ascii_half += max(0, 2 * eff_len - ex)
    if ascii_half <= 0 and extra_bytes <= 0:
        return image_tokens
    if extra_bytes <= 0:
        return (ascii_half // 2 + 2) // 3 + image_tokens
    return (5 * ascii_half + 18 * extra_bytes + 29) // 30 + image_tokens


def _usage_payload(prompt_tokens: int, completion_tokens: int) -> dict[str, int]:
    pt = max(0, int(prompt_tokens))
    ct = max(0, int(completion_tokens))
    return {
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "total_tokens": pt + ct,
    }


def _estimate_prompt_tokens(bundle, tools: ToolContext) -> int:
    parts = [bundle.prompt]
    if tools.active:
        parts.append(_build_neutral_tool_catalog(tools.specs, tools.choice))
    images = getattr(bundle, "images", ()) or ()
    return estimate_tokens(*parts, image_count=len(images))


def _estimate_completion_tokens(result) -> int:
    parts: list[str] = []
    if result.text:
        parts.append(result.text)
    if result.thoughts:
        parts.append(result.thoughts)
    for call in result.tool_calls:
        if call.name:
            parts.append(call.name)
        args_json = call.arguments_json
        if args_json:
            parts.append(args_json)
    return estimate_tokens(*parts)


def _stream_include_usage(body: dict) -> bool:
    """Attach usage to the final finish_reason chunk by default; omit only when stream_options.include_usage is False."""
    opts = body.get("stream_options")
    if isinstance(opts, dict) and isinstance(opts.get("include_usage"), bool):
        return opts["include_usage"]
    return True


def tool_payload(result):
    return [
        {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": call.arguments_json}}
        for call in result.tool_calls
    ]


def completion(result, *, prompt_tokens: int = 0) -> dict:
    calls = tool_payload(result)
    message: dict = {"role": "assistant", "content": result.text or None if calls else result.text}
    if result.thoughts:
        message["reasoning_content"] = result.thoughts
    if calls:
        message["tool_calls"] = calls
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": result.resolved.served_name,
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}],
        "usage": _usage_payload(prompt_tokens, _estimate_completion_tokens(result)),
    }


async def _local_title_frames(model_name: str, title: str, *, usage: dict[str, int] | None = None):
    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())

    choice_obj: dict = {"index": 0, "delta": None, "finish_reason": None}
    chunk_obj: dict = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [choice_obj],
    }

    def frame(delta, finish=None, *, frame_usage: dict[str, int] | None = None) -> bytes:
        chunk_obj["model"] = model_name
        choice_obj["delta"] = delta
        choice_obj["finish_reason"] = finish
        if frame_usage is not None:
            chunk_obj["usage"] = frame_usage
            try:
                return b"data: " + orjson.dumps(chunk_obj) + b"\n\n"
            finally:
                chunk_obj.pop("usage", None)
        return b"data: " + orjson.dumps(chunk_obj) + b"\n\n"

    yield frame({"role": "assistant", "content": ""})
    yield frame({"content": title})
    yield frame({}, "stop", frame_usage=usage)
    yield b"data: [DONE]\n\n"


class CompletionStream(StreamingResponse):
    def __init__(self, body, upstream=None):
        super().__init__(
            body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
        self.upstream = upstream

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with suppress(RuntimeError):
                await self.body_iterator.aclose()
            if self.upstream is not None:
                with suppress(RuntimeError):
                    await self.upstream.aclose()


async def chat_frames(
    upstream,
    requested_model: str,
    published: list[bool],
    tools: ToolContext,
    diag: dict,
    *,
    service=None,
    req_id: str = "",
    prompt_tokens: int | None = None,
    include_usage: bool = True,
):
    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    model_name = requested_model
    emitted = 0
    emitted_thoughts = 0
    holding = False
    saw_non_ws = False
    ws_scan_pos = 0
    fence_scan_pos = 0
    prev_text = ""
    final_usage: dict[str, int] | None = None
    t0 = time.monotonic()

    choice_obj: dict = {"index": 0, "delta": None, "finish_reason": None}
    chunk_obj: dict = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [choice_obj],
    }

    def frame(delta, finish=None, *, usage: dict[str, int] | None = None) -> bytes:
        chunk_obj["model"] = model_name
        choice_obj["delta"] = delta
        choice_obj["finish_reason"] = finish
        if usage is not None:
            chunk_obj["usage"] = usage
            try:
                return b"data: " + orjson.dumps(chunk_obj) + b"\n\n"
            finally:
                chunk_obj.pop("usage", None)
        return b"data: " + orjson.dumps(chunk_obj) + b"\n\n"

    _KEEPALIVE = object()
    _ITEM = 0
    _ERROR = 1
    _END = 2

    queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    last_activity = time.monotonic()
    loop = asyncio.get_running_loop()
    ka_handle: asyncio.TimerHandle | None = None
    pump_task: asyncio.Task | None = None

    def _on_keepalive() -> None:
        nonlocal ka_handle
        ka_handle = None
        idle = time.monotonic() - last_activity
        if idle >= 8.0:
            try:
                queue.put_nowait((_KEEPALIVE, None))
            except asyncio.QueueFull:
                pass
            ka_handle = loop.call_later(8.0, _on_keepalive)
        else:
            ka_handle = loop.call_later(max(0.05, 8.0 - idle), _on_keepalive)

    async def _pump() -> None:
        try:
            async with aclosing(upstream):
                async for item in upstream:
                    await queue.put((_ITEM, item))
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            await queue.put((_ERROR, exc))
            return
        await queue.put((_END, None))

    try:
        published[0] = True
        yield frame({"role": "assistant", "content": ""})
        # Immediately trigger OpenCode / OpenAI clients' thinking state within <50ms instead of stalling on idle wait
        yield frame({"reasoning_content": REASONING_PLACEHOLDER})

        pump_task = asyncio.create_task(_pump())
        ka_handle = loop.call_later(8.0, _on_keepalive)
        while True:
            kind, payload = queue.get_nowait() if not queue.empty() else await queue.get()
            if kind is _KEEPALIVE:
                last_activity = time.monotonic()
                yield b": keepalive\n\n"
                continue
            if kind == _ERROR:
                raise payload
            if kind == _END:
                break
            last_activity = time.monotonic()
            item = payload
            if diag["ttft_s"] is None:
                diag["ttft_s"] = round(time.monotonic() - t0, 2)
                if service is not None and hasattr(service, "mark_first_token"):
                    service.mark_first_token(req_id)
            result, final = item
            model_name = result.resolved.served_name

            # Stream live thinking steps immediately via standard reasoning_content delta
            thoughts = result.thoughts
            if thoughts and len(thoughts) > emitted_thoughts:
                yield frame({"reasoning_content": thoughts[emitted_thoughts:]})
                emitted_thoughts = len(thoughts)

            text = result.text
            if tools.active and not final and not holding:
                if prev_text and (len(text) < len(prev_text) or not text.startswith(prev_text)):
                    saw_non_ws = False
                    ws_scan_pos = 0
                    fence_scan_pos = 0
                prev_text = text
                if not saw_non_ws:
                    non_ws_m = _FIRST_NON_WS_RE.search(text, ws_scan_pos)
                    if non_ws_m is not None:
                        saw_non_ws = True
                        if non_ws_m.group(0) == "{":
                            holding = True
                    else:
                        ws_scan_pos = len(text)
                if not holding:
                    bt_idx = text.find("```", fence_scan_pos)
                    if bt_idx == -1:
                        nl = text.rfind("\n", fence_scan_pos)
                        if nl != -1:
                            fence_scan_pos = nl
                    else:
                        line_start = text.rfind("\n", fence_scan_pos, bt_idx)
                        scan_start = line_start if line_start != -1 else fence_scan_pos
                        fence_m = TOOL_FENCE.search(text, scan_start)
                        if fence_m:
                            pre_end = fence_m.start()
                            if pre_end > emitted:
                                yield frame({"content": text[emitted:pre_end]})
                                emitted = pre_end
                            holding = True
                        else:
                            last_bt = text.rfind("```", scan_start)
                            after_last = text[last_bt + 3 :]
                            if _could_become_tool_fence(after_last):
                                last_nl = text.rfind("\n", scan_start, last_bt)
                                fence_scan_pos = last_nl if last_nl != -1 else scan_start
                            else:
                                tail_nl = text.rfind("\n", last_bt + 3)
                                fence_scan_pos = tail_nl if tail_nl != -1 else (last_bt + 3)
            if not holding:
                hold_tail = _partial_fence_tail_len(text) if (tools.active and not final) else 0
                safe_end = len(text) - hold_tail
                if safe_end > emitted:
                    yield frame({"content": text[emitted:safe_end]})
                    emitted = safe_end
            elif final and len(text) > emitted:
                yield frame({"content": text[emitted:]})
                emitted = len(text)
            if final:
                calls = tool_payload(result)
                diag["status_code"] = 200
                diag["status"] = "tool_calls" if calls else "ok"
                if calls:
                    yield frame({"tool_calls": [{"index": ix, **call} for ix, call in enumerate(calls)]})
                pt = (
                    prompt_tokens
                    if prompt_tokens is not None
                    else max(0, (int(diag.get("wire_chars") or 0) + 2) // 3)
                )
                final_usage = _usage_payload(pt, _estimate_completion_tokens(result))
                yield frame({}, "tool_calls" if calls else "stop", usage=final_usage if include_usage else None)
                break
    except ClientDisconnectedError:
        diag["status_code"] = 499
        diag["status"] = "client_disconnected"
        return
    except UpstreamError as exc:
        diag["status_code"] = exc.status_code
        diag["status"] = exc.code
        diag["error_type"] = error_type_name(exc)
        diag["error_code"], diag["http_status"] = error_numbers(exc)
        if exc.retry_after is not None:
            diag["retry_after_s"] = int(exc.retry_after)
        yield b"data: " + orjson.dumps({"error": exc.payload()}) + b"\n\n"
    except Exception as exc:
        diag["status_code"] = 502
        diag["status"] = "stream_error"
        diag["error_type"] = error_type_name(exc)
        diag["error_code"], diag["http_status"] = error_numbers(exc)
        err = {
            "message": "The upstream stream ended unexpectedly.",
            "type": "upstream_error",
            "code": "upstream_error",
            "status": 502,
        }
        yield b"data: " + orjson.dumps({"error": err}) + b"\n\n"
    finally:
        if ka_handle is not None:
            ka_handle.cancel()
            ka_handle = None
        if pump_task is not None and not pump_task.done():
            pump_task.cancel()
            with suppress(BaseException):
                await pump_task
        if diag.get("status") == "pending" or not diag.get("status_code"):
            diag["status_code"] = 499
            diag["status"] = "client_disconnected"
        diag["total_s"] = round(time.monotonic() - t0, 2)
        _record_diag(diag)
        if service is not None and hasattr(service, "finish_request"):
            note_parts = []
            if diag.get("failover_from"):
                note_parts.append(f"切号成功<-{diag['failover_from']}")
            if diag.get("status") == "tool_calls":
                note_parts.append("tool")
            note_parts.extend(_retry_flags(diag))
            if diag.get("refusal_unresolved"):
                note_parts.append("refusal")
            tokens_est = (
                max(1, final_usage["total_tokens"])
                if final_usage is not None
                else max(1, (int(diag.get("wire_chars") or 0) + emitted + emitted_thoughts) // 3)
            )
            service.finish_request(
                req_id,
                account=str(diag.get("account") or getattr(service, "active_alias", "main")),
                model=model_name,
                status_code=int(diag.get("status_code") or 200),
                status_text=str(diag.get("status") or "ok"),
                ttft_s=diag.get("ttft_s"),
                total_s=diag.get("total_s"),
                note=_format_log_note(str(diag.get("route_scope") or ""), *note_parts),
                tokens_est=tokens_est,
                expected_error_epoch=diag.get("error_epoch"),
                wire_chars=int(diag.get("wire_chars") or 0),
            )
    yield b"data: [DONE]\n\n"


async def _chat_completions_impl(request: Request, *, path_scope: str | None = None):
    service = request.app.state.gemini
    allowed_aliases, route_scope, route_source = _resolve_request_scope(request, service, path_scope=path_scope)
    body = await validated_body(request)
    if hasattr(service, "ensure_scope_ready"):
        await service.ensure_scope_ready(allowed_aliases, model=body["model"])
    else:
        if hasattr(service, "try_failover"):
            try:
                service.check()
            except UpstreamError as exc:
                if exc.code in ("session_expired", "server_verification_required", "session_circuit_open"):
                    await service.try_failover(getattr(service, "active_alias", "main"), exc.code, model=body["model"])
        service.check()
    tools = ToolContext(
        tools_from_openai(body.get("tools")),
        choice_from_openai(body.get("tool_choice")),
    )
    req_id = uuid.uuid4().hex[:10]
    if allowed_aliases:
        active_alias = allowed_aliases[0]
    else:
        active_alias = getattr(service, "active_alias", None) or getattr(service, "alias", "main")

    local_title = _try_local_title(body["messages"], tools.active)
    _surface_filter_warnings(service)
    if local_title is not None:
        service.guard_output(local_title)
        _DIAG_LOG.append({
            "time": time.strftime("%H:%M:%S"),
            "account": active_alias,
            "route_scope": route_scope,
            "route_source": route_source,
            "queue_wait_ms": 0.0,
            "paced_ms": 0.0,
            "retry_after_s": None,
            "model_skipped": [],
            "model": body["model"],
            "stream": bool(body.get("stream", False)),
            "msgs": len(body["messages"]),
            "prompt_chars": 0,
            "wire_chars": 0,
            "thought_chars": 0,
            "tools": [],
            "refusal_retried": False,
            "refusal_unresolved": False,
            "refusal_rules": [],
            "error_card": False,
            "tool_quota_retried": False,
            "ttft_s": 0.0,
            "total_s": 0.0,
            "status_code": 200,
            "status": "local_title",
            "error_type": "",
            **_diag_preview(service, "[local-title-fastpath]", local_title),
        })
        if hasattr(service, "finish_request"):
            service.begin_request(req_id, body["model"], active_alias)
            service.finish_request(
                req_id,
                account=active_alias,
                model=body["model"],
                status_code=200,
                status_text="local_title",
                ttft_s=0.0,
                total_s=0.0,
                note=_format_log_note(route_scope, "本地直出"),
                is_local_title=True,
            )
        title_prompt_tokens = estimate_tokens(*(_text_from_content(m.get("content")) for m in body["messages"]))
        title_usage = _usage_payload(title_prompt_tokens, estimate_tokens(local_title))
        if not body.get("stream", False):
            return {
                "id": f"chatcmpl-{uuid.uuid4().hex}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": local_title}, "finish_reason": "stop"}],
                "usage": title_usage,
            }
        return CompletionStream(
            _local_title_frames(
                body["model"],
                local_title,
                usage=title_usage if _stream_include_usage(body) else None,
            )
        )

    msg_count = len(body["messages"])
    bundle = messages_to_prompt(body["messages"])
    # Release raw/pruned message blocks once translated so earlier-turn image bytes are not pinned during generation.
    body.pop("messages", None)
    _surface_filter_warnings(service)
    if not bundle.prompt:
        raise UpstreamError("The request must contain plain text.", 400, "text_only")
    prompt_tokens = _estimate_prompt_tokens(bundle, tools)

    if hasattr(service, "begin_request"):
        service.begin_request(req_id, body["model"], active_alias)

    now = datetime.now().astimezone()
    diag = {
        "time": now.strftime("%H:%M:%S"),
        "started_at": now.isoformat(timespec="seconds"),
        "account": active_alias,
        "route_scope": route_scope,
        "route_source": route_source,
        "queue_wait_ms": 0.0,
        "paced_ms": 0.0,
        "retry_after_s": None,
        "model_skipped": [],
        "failover_from": "",
        "refusal_retry_from": "",
        "model": body["model"],
        "stream": bool(body.get("stream", False)),
        "msgs": msg_count,
        "images": len(bundle.images),
        "prompt_chars": len(bundle.prompt),
        "wire_chars": len(bundle.prompt),
        "thought_chars": 0,
        "tools": [s.name for s in tools.specs[:32]],
        "refusal_retried": False,
        "refusal_unresolved": False,
        "refusal_rules": [],
        "error_card": False,
        "tool_quota_retried": False,
        "ttft_s": None,
        "total_s": None,
        "status_code": 0,
        "status": "pending",
        "error_type": "",
        "error_code": None,
        "http_status": None,
        "stream_exit": "",
        **_diag_preview(service, bundle.prompt[:220], bundle.prompt[-220:]),
    }
    effort = body.get("reasoning_effort")

    async def _is_disconnected() -> bool:
        return await request.is_disconnected()

    if not body.get("stream", False):
        t0 = time.monotonic()
        final_usage: dict[str, int] | None = None

        coalescer = getattr(request.app.state, "coalescer", None)
        coalescible = (
            coalescer is not None
            and allowed_aliases is not None
            and not tools.specs
            and not bundle.images
            and float(getattr(service, "batch_coalesce_ms", 0.0) or 0.0) > 0.0
        )

        try:
            if coalescible:
                res = await coalescer.generate(
                    run_generation,
                    service,
                    body["model"],
                    bundle,
                    tools,
                    reasoning_effort=effort,
                    diag=diag,
                    req_id=req_id,
                    allowed_aliases=allowed_aliases,
                    disconnect_check=_is_disconnected,
                )
            else:
                res = await run_generation(
                    service,
                    body["model"],
                    bundle,
                    tools,
                    reasoning_effort=effort,
                    diag=diag,
                    req_id=req_id,
                    allowed_aliases=allowed_aliases,
                    disconnect_check=_is_disconnected,
                )
            diag["ttft_s"] = round(time.monotonic() - t0, 2)
            diag["status_code"] = 200
            diag["status"] = "tool_calls" if res.tool_calls else "ok"
            payload = completion(res, prompt_tokens=prompt_tokens)
            final_usage = payload["usage"]
            return payload
        except ClientDisconnectedError:
            diag["status_code"] = 499
            diag["status"] = "client_disconnected"
            return Response(status_code=499)
        except UpstreamError as exc:
            diag["status_code"] = exc.status_code
            diag["status"] = exc.code
            diag["error_type"] = error_type_name(exc)
            diag["error_code"], diag["http_status"] = error_numbers(exc)
            if exc.retry_after is not None:
                diag["retry_after_s"] = int(exc.retry_after)
            raise
        except Exception as exc:
            diag["status_code"] = 502
            diag["status"] = "upstream_error"
            diag["error_type"] = error_type_name(exc)
            diag["error_code"], diag["http_status"] = error_numbers(exc)
            raise
        finally:
            if diag.get("status") == "pending" or not diag.get("status_code"):
                diag["status_code"] = 499
                diag["status"] = "client_disconnected"
            diag["total_s"] = round(time.monotonic() - t0, 2)
            _record_diag(diag)
            if hasattr(service, "finish_request"):
                note_parts = []
                if diag.get("failover_from"):
                    note_parts.append(f"切号成功<-{diag['failover_from']}")
                note_parts.extend(_retry_flags(diag))
                if diag.get("refusal_unresolved"):
                    note_parts.append("refusal")
                tokens_est = (
                    max(1, final_usage["total_tokens"])
                    if final_usage is not None
                    else max(1, (int(diag.get("wire_chars") or 0) + int(diag.get("thought_chars") or 0)) // 3)
                )
                service.finish_request(
                    req_id,
                    account=str(diag.get("account") or active_alias),
                    model=body["model"],
                    status_code=int(diag.get("status_code") or 200),
                    status_text=str(diag.get("status") or "ok"),
                    ttft_s=diag.get("ttft_s"),
                    total_s=diag.get("total_s"),
                    note=_format_log_note(route_scope, *note_parts),
                    tokens_est=tokens_est,
                    expected_error_epoch=diag.get("error_epoch"),
                    wire_chars=int(diag.get("wire_chars") or 0),
                )

    published = [False]
    upstream = stream_generation(
        service,
        body["model"],
        bundle,
        tools,
        published,
        reasoning_effort=effort,
        diag=diag,
        req_id=req_id,
        allowed_aliases=allowed_aliases,
        disconnect_check=_is_disconnected,
    )
    return CompletionStream(
        chat_frames(
            upstream,
            body["model"],
            published,
            tools,
            diag,
            service=service,
            req_id=req_id,
            prompt_tokens=prompt_tokens,
            include_usage=_stream_include_usage(body),
        ),
        upstream,
    )


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await _chat_completions_impl(request)


@router.post("/a/{scope}/v1/chat/completions")
async def chat_completions_scoped(scope: str, request: Request):
    return await _chat_completions_impl(request, path_scope=scope)


@router.post("/v1/images/generations")
async def images_generations(request: Request):
    return await image_generation.handle(
        request, path_scope=None, resolve_scope=_resolve_request_scope, diag_log=_DIAG_LOG
    )


@router.post("/a/{scope}/v1/images/generations")
async def images_generations_scoped(scope: str, request: Request):
    return await image_generation.handle(
        request, path_scope=scope, resolve_scope=_resolve_request_scope, diag_log=_DIAG_LOG
    )
