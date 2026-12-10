"""OpenAI Chat Completions router with live reasoning stream, <1ms local title fast-path, and /v1/diag."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import aclosing, suppress
import re
import time
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
import orjson

from .auth import require_api_key
from .errors import UpstreamError, error_numbers, error_type_name
from .generation import ToolContext, run_generation, stream_generation
from .local_boundary import NAME, validated_body
from .prompt_filter import drain_warnings, filter_message
from .tools import choice_from_openai, tools_from_openai
from .translation import _mask_sys_paths, messages_to_prompt

router = APIRouter(tags=["openai"], dependencies=[Depends(require_api_key)])

TOOL_FENCE = re.compile(
    r"(?:^|\n)[ \t]*```[ \t]*(?:tool_call|tool_code|toolcall)\b"
    r"|(?:^|\n)[ \t]*```[ \t]*json[ \t]*\r?\n[ \t]*\{\s*\"(?:name|tool|function)\"\s*:",
    re.I,
)
_LINE_START_RE = re.compile(r"(?:^|\n)[ \t]*$")
_FIRST_NON_WS_RE = re.compile(r"\S")
_FENCE_CANDIDATE_PREFIXES = (
    "tool_call", "tool_code", "toolcall",
    'json\n{"name"', 'json\r\n{"name"', 'json\n{\n"name"', 'json\r\n{\r\n"name"',
)
_SECRET_SHAPE_RE = re.compile(
    r"(?:[0-9a-fA-F]{64}|__Secure-1PSID(?:TS)?=[^\s;]+|SAPISID=[^\s;]+|OSID=[^\s;]+)",
    re.I,
)
_TITLE_MSG_TAG_RE = re.compile(r"<message>([\s\S]*?)</message>", re.I)
_REMINDER_RE = re.compile(r"<(?:system-reminder|system-update)\b[^>]*>[\s\S]*?</(?:system-reminder|system-update)>", re.I)
_DIAG_LOG: deque[dict] = deque(maxlen=15)


def _try_local_title(messages: list[dict], tools_active: bool) -> str | None:
    """Detect OpenCode's auxiliary auto-title prompt and synthesize a clean title locally in <1ms,
    saving 50% of upstream quota calls and avoiding Google's per-account anti-burst queue delay."""
    if tools_active or len(messages) < 2:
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
    """Zero-copy equivalent of `_LINE_START_RE.search(text[:pos])`."""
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
        if _at_line_start(text, abs_idx):
            after = tail[idx + 3 :].lstrip(" \t").lower()
            if any(cand.startswith(after) for cand in _FENCE_CANDIDATE_PREFIXES):
                return len(tail) - idx
        return 0
    if text.endswith("``") and _at_line_start(text, len(text) - 2):
        return 2
    if text.endswith("`") and _at_line_start(text, len(text) - 1):
        return 1
    return 0


def _safe_diag_preview(service, snippet: str) -> str:
    if not snippet:
        return ""
    cleaned = _SECRET_SHAPE_RE.sub("<redacted>", _mask_sys_paths(snippet))
    try:
        service.guard_output(cleaned)
    except Exception:
        return "[redacted]"
    return cleaned


@router.get("/v1/diag")
async def get_diagnostics() -> dict:
    return {"count": len(_DIAG_LOG), "recent_requests": list(_DIAG_LOG)}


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


@router.get("/v1/models")
async def list_models(request: Request) -> dict:
    service = request.app.state.gemini
    async with service.operation() as (client, _):
        data = []
        for model in client.list_models() or []:
            if NAME.fullmatch(model.model_name) and model.is_available:
                service.guard_output(model.model_name)
                data.append({"id": model.model_name, "object": "model", "created": 0, "owned_by": "gemini"})
    return {"object": "list", "data": data}


def tool_payload(result):
    return [
        {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": call.arguments_json}}
        for call in result.tool_calls
    ]


def completion(result) -> dict:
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
    }


async def _local_title_frames(model_name: str, title: str):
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

    def frame(delta, finish=None) -> bytes:
        chunk_obj["model"] = model_name
        choice_obj["delta"] = delta
        choice_obj["finish_reason"] = finish
        return b"data: " + orjson.dumps(chunk_obj) + b"\n\n"

    yield frame({"role": "assistant", "content": ""})
    yield frame({"content": title})
    yield frame({}, "stop")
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
    t0 = time.monotonic()

    choice_obj: dict = {"index": 0, "delta": None, "finish_reason": None}
    chunk_obj: dict = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [choice_obj],
    }

    def frame(delta, finish=None) -> bytes:
        chunk_obj["model"] = model_name
        choice_obj["delta"] = delta
        choice_obj["finish_reason"] = finish
        return b"data: " + orjson.dumps(chunk_obj) + b"\n\n"

    published[0] = True
    yield frame({"role": "assistant", "content": ""})
    # Immediately trigger OpenCode / OpenAI clients' thinking state within <50ms instead of stalling on idle wait
    yield frame({"reasoning_content": "…\n"})

    _KEEPALIVE = object()
    _ITEM = 0
    _ERROR = 1
    _END = 2

    queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    last_activity = time.monotonic()
    loop = asyncio.get_running_loop()
    ka_handle: asyncio.TimerHandle | None = None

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

    pump_task = asyncio.create_task(_pump())
    ka_handle = loop.call_later(8.0, _on_keepalive)
    try:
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
                yield frame({}, "tool_calls" if calls else "stop")
                break
    except UpstreamError as exc:
        diag["status_code"] = exc.status_code
        diag["status"] = exc.code
        diag["error_type"] = error_type_name(exc)
        diag["error_code"], diag["http_status"] = error_numbers(exc)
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
        if not pump_task.done():
            pump_task.cancel()
            with suppress(BaseException):
                await pump_task
        diag["total_s"] = round(time.monotonic() - t0, 2)
        _DIAG_LOG.append(diag)
        if service is not None and hasattr(service, "finish_request"):
            note_parts = []
            if diag.get("failover_from"):
                note_parts.append(f"切号成功<-{diag['failover_from']}")
            if diag.get("cache_hit"):
                note_parts.append("cache")
            if diag.get("status") == "tool_calls":
                note_parts.append("tool")
            tokens_est = max(1, (int(diag.get("wire_chars") or 0) + emitted + emitted_thoughts) // 3)
            service.finish_request(
                req_id,
                account=str(diag.get("account") or getattr(service, "active_alias", "main")),
                model=model_name,
                status_code=int(diag.get("status_code") or 200),
                status_text=str(diag.get("status") or "ok"),
                ttft_s=diag.get("ttft_s"),
                total_s=diag.get("total_s"),
                note=" ".join(note_parts),
                tokens_est=tokens_est,
                expected_error_epoch=diag.get("error_epoch"),
            )
    yield b"data: [DONE]\n\n"


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await validated_body(request)
    service = request.app.state.gemini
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
        request.app.state.read_target,
    )
    req_id = uuid.uuid4().hex[:10]
    active_alias = getattr(service, "active_alias", None) or getattr(service, "alias", "main")

    local_title = _try_local_title(body["messages"], tools.active)
    _surface_filter_warnings(service)
    if local_title is not None:
        service.guard_output(local_title)
        _DIAG_LOG.append({
            "time": time.strftime("%H:%M:%S"),
            "account": active_alias,
            "model_skipped": [],
            "model": body["model"],
            "stream": bool(body.get("stream", False)),
            "msgs": len(body["messages"]),
            "prompt_chars": 0,
            "minimal_chars": 0,
            "wire_chars": 0,
            "thought_chars": 0,
            "tools": [],
            "refusal_retried": False,
            "ttft_s": 0.0,
            "total_s": 0.0,
            "status_code": 200,
            "status": "local_title",
            "error_type": "",
            "prompt_head": "[local-title-fastpath]",
            "prompt_tail": _safe_diag_preview(service, local_title),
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
                note="本地直出",
                is_local_title=True,
            )
        if not body.get("stream", False):
            return {
                "id": f"chatcmpl-{uuid.uuid4().hex}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": local_title}, "finish_reason": "stop"}],
            }
        return CompletionStream(_local_title_frames(body["model"], local_title))

    bundle = messages_to_prompt(body["messages"])
    _surface_filter_warnings(service)
    if not bundle.prompt:
        raise UpstreamError("The request must contain plain text.", 400, "text_only")

    if hasattr(service, "begin_request"):
        service.begin_request(req_id, body["model"], active_alias)

    diag = {
        "time": time.strftime("%H:%M:%S"),
        "account": active_alias,
        "model_skipped": [],
        "failover_from": "",
        "model": body["model"],
        "stream": bool(body.get("stream", False)),
        "msgs": len(body["messages"]),
        "prompt_chars": len(bundle.prompt),
        "minimal_chars": 0,
        "wire_chars": len(bundle.prompt),
        "thought_chars": 0,
        "cache_hit": False,
        "tools": [s.name for s in tools.specs[:32]],
        "refusal_retried": False,
        "ttft_s": None,
        "total_s": None,
        "status_code": 200,
        "status": "pending",
        "error_type": "",
        "error_code": None,
        "http_status": None,
        "stream_exit": "",
        "context_token": None,
        "delta_wire_chars": 0,
        "delta_fail_s": None,
        "delta_error_type": "",
        "delta_error_code": None,
        "delta_http_status": None,
        "prompt_head": _safe_diag_preview(service, bundle.prompt[:220]),
        "prompt_tail": _safe_diag_preview(service, bundle.prompt[-220:]),
    }
    effort = body.get("reasoning_effort")
    if not body.get("stream", False):
        t0 = time.monotonic()
        try:
            res = await run_generation(
                service,
                body["model"],
                bundle,
                tools,
                messages=body["messages"],
                reasoning_effort=effort,
                diag=diag,
                req_id=req_id,
            )
            diag["ttft_s"] = round(time.monotonic() - t0, 2)
            diag["status_code"] = 200
            diag["status"] = "tool_calls" if res.tool_calls else "ok"
            return completion(res)
        except UpstreamError as exc:
            diag["status_code"] = exc.status_code
            diag["status"] = exc.code
            diag["error_type"] = error_type_name(exc)
            diag["error_code"], diag["http_status"] = error_numbers(exc)
            raise
        except Exception as exc:
            diag["status_code"] = 502
            diag["status"] = "upstream_error"
            diag["error_type"] = error_type_name(exc)
            diag["error_code"], diag["http_status"] = error_numbers(exc)
            raise
        finally:
            diag["total_s"] = round(time.monotonic() - t0, 2)
            _DIAG_LOG.append(diag)
            if hasattr(service, "finish_request"):
                note = f"切号成功<-{diag['failover_from']}" if diag.get("failover_from") else ("cache" if diag.get("cache_hit") else "")
                tokens_est = max(1, (int(diag.get("wire_chars") or 0) + int(diag.get("thought_chars") or 0)) // 3)
                service.finish_request(
                    req_id,
                    account=str(diag.get("account") or active_alias),
                    model=body["model"],
                    status_code=int(diag.get("status_code") or 200),
                    status_text=str(diag.get("status") or "ok"),
                    ttft_s=diag.get("ttft_s"),
                    total_s=diag.get("total_s"),
                    note=note,
                    tokens_est=tokens_est,
                    expected_error_epoch=diag.get("error_epoch"),
                )

    published = [False]
    upstream = stream_generation(
        service,
        body["model"],
        bundle,
        tools,
        published,
        messages=body["messages"],
        reasoning_effort=effort,
        diag=diag,
        req_id=req_id,
    )
    return CompletionStream(
        chat_frames(upstream, body["model"], published, tools, diag, service=service, req_id=req_id),
        upstream,
    )
