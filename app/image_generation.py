"""OpenAI-style image generation (b64_json only) over a dedicated, serialized, cleanup-safe path.

The route never shares the chat path's coalescer or media guard: it reads only Gemini generated images, fetches
their bytes in memory through ``gemini_webapi.utils.image_fetch``, deletes the temporary chat, and returns base64.
Diagnostics hold counts, durations, sizes, MIME types and status codes only.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import json
import os
import re
import time
from typing import Any
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
import orjson

from gemini_webapi.constants import ARTIFACTS_RE
from gemini_webapi.exceptions import ImageGenerationError
from gemini_webapi.utils.image_fetch import (
    ImageFetchCookieRewrite,
    ImageFetchError,
    ImageFetchRateLimited,
    ImageGenerationResult,
)

from .errors import FAILED, QUEUE_TIMEOUT, UNAVAILABLE, UpstreamError, detached, error_numbers, error_type_name
from .gemini_service import SessionState
from .generation import _canon_refusal_text, _is_refusal
from .local_boundary import (
    CONTENT_TYPE,
    MAX_IMAGES_PER_REQUEST,
    NAME,
    InboundImage,
    clean_text,
    parse_image_data_url,
    reject_constant,
)

SIZE_SUFFIX_BY_NAME: dict[str, str] = {"s2048": "=s2048", "s512": "=s512", "s0": "=s0", "raw": ""}
DEFAULT_SIZE = "s2048"
# The account's mode-1 (fast) model, whatever Google currently names it.
DEFAULT_IMAGE_MODEL = "gemini-mode1"
MAX_PROMPT_CHARS = 32_000
_MAX_IMAGE_B64_CHARS = ((8 * 1024 * 1024 + 2) // 3) * 4
MAX_IMAGE_BODY = MAX_IMAGES_PER_REQUEST * (_MAX_IMAGE_B64_CHARS + 64) + 1024 * 1024
DEFAULT_UPLOAD_SETTLE_S = 1.5
DEFAULT_LOCK_WAIT_S = 120.0
CONTRACT_STATUSES = frozenset({400, 401, 404, 429, 502, 503})
# Generation-stage faults that belong to one account; the next account in order may serve the request.
_FAILOVER_CODES = frozenset({
    "session_missing",
    "session_expired",
    "server_verification_required",
    "session_circuit_open",
    "usage_limit",
    "rate_limited",
    "model_unavailable",
    "upstream_overloaded",
    "account_busy",
    "upstream_busy",
    "gateway_queue_full",
    "gateway_queue_timeout",
})
# Generation-stage faults recorded on the failed account before trying the next one, with the chat path's
# bookkeeping: cooldown / renew markers (record_failover_fault), 503 backoff (record_upstream_overloaded), and
# the consecutive upstream-error count (record_upstream_error). Image-host fetch faults are never recorded.
_RECORDED_FAULT_CODES = frozenset({
    "rate_limited",
    "usage_limit",
    "session_expired",
    "server_verification_required",
    "session_circuit_open",
})
# Recorded canned reply when the model does not see the uploaded reference image (Phase-0 probe sample).
_NO_ACCESS_PREFIXES = ("normally i can help with things like this, but i don't seem to have access to that content",)
_RESIDUE_LINE_RE = re.compile(r"(?m)^[ \t]*_\d{1,6}[ \t]*$")
_BLANK_RUN_RE = re.compile(r"\n{3,}")

IMAGE_FETCH_FAILED = UpstreamError("The generated image could not be downloaded.", 502, "image_fetch_failed")
IMAGE_FETCH_RATE = UpstreamError("The image host rate-limited the download. Retry later.", 429, "image_rate_limited")
IMAGE_COOKIE_REWRITE = UpstreamError(
    "The image download was aborted by a session safety check.", 502, "image_fetch_aborted"
)
NO_IMAGE = UpstreamError("Gemini returned no generated image for this prompt.", 502, "no_image_generated")
NO_ACCOUNT = UpstreamError("No account is available for image generation.", 503, "image_account_unavailable")
OUTPUT_GUARD = UpstreamError("The upstream reply failed a local safety check.", 502, "upstream_error")


@dataclass(frozen=True, slots=True)
class ImageRequest:
    prompt: str
    images: tuple[InboundImage, ...]
    size_suffix: str
    model: str

    def __repr__(self) -> str:
        return (
            f"ImageRequest(prompt_chars={len(self.prompt)}, images={len(self.images)}, "
            f"size_suffix={self.size_suffix!r}, model={self.model!r})"
        )


def _bad(message: str, code: str = "invalid_request", status: int = 400):
    raise HTTPException(status, detail={"message": message, "type": "invalid_request_error", "code": code})


def upload_settle_s() -> float:
    raw = os.environ.get("GPOOL_IMAGE_UPLOAD_SETTLE_S", "").strip()
    if not raw:
        return DEFAULT_UPLOAD_SETTLE_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_UPLOAD_SETTLE_S
    if value != value or value < 0:
        return DEFAULT_UPLOAD_SETTLE_S
    return min(value, 10.0)


def default_image_model() -> str:
    raw = os.environ.get("GPOOL_IMAGE_DEFAULT_MODEL", "").strip()
    return raw if raw and NAME.fullmatch(raw) else DEFAULT_IMAGE_MODEL


def parse_account_order(raw: str | None) -> tuple[str, ...]:
    """GPOOL_IMAGE_ACCOUNT_ORDER: comma-separated aliases; when set it is both the priority order and the allowlist."""
    if not raw:
        return ()
    out: list[str] = []
    for part in raw.split(","):
        alias = part.strip()
        if alias and re.fullmatch(r"[A-Za-z0-9_-]{1,24}", alias, re.ASCII) and alias not in out:
            out.append(alias)
    return tuple(out)


def candidate_aliases(service: Any, allowed_aliases: tuple[str, ...] | None, order: tuple[str, ...]) -> list[str]:
    """Accounts to try, in order: scoped routes never leave their scope; explicit order lists may name reserved slots."""
    if not hasattr(service, "slots"):
        alias = getattr(service, "alias", "main")
        if allowed_aliases is not None and alias not in allowed_aliases:
            return []
        if order and alias not in order:
            return []
        return [alias]
    known = [slot.alias for slot in service.slots]
    if allowed_aliases is not None:
        base = [a for a in allowed_aliases if a in known]
    elif order:
        base = [a for a in order if a in known]
    else:
        base = [slot.alias for slot in service.default_pool_slots()]
    if not order:
        return base
    return [a for a in order if a in base]


async def read_image_request(request: Request) -> ImageRequest:
    types = request.headers.getlist("content-type")
    if len(types) != 1 or not CONTENT_TYPE.fullmatch(types[0].strip()):
        _bad("Use application/json with UTF-8 encoding.", "content_type", 400)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_IMAGE_BODY:
            _bad("The request body exceeds the local limit.", "body_too_large", 400)
        raw.extend(chunk)
    try:
        body = orjson.loads(raw)
    except orjson.JSONDecodeError:
        try:
            body = json.loads(bytes(raw).decode("utf-8"), parse_constant=reject_constant)
        except (ValueError, RecursionError):
            _bad("Malformed UTF-8 JSON body.")
    if not isinstance(body, dict):
        _bad("JSON body must be an object.")

    prompt = clean_text(body.get("prompt"))
    if not prompt or not prompt.strip():
        _bad("Field 'prompt' must be a non-empty string.")
    if len(prompt) > MAX_PROMPT_CHARS:
        _bad("Field 'prompt' is too long.")

    raw_images = body.get("images")
    images: list[InboundImage] = []
    if raw_images is not None:
        if not isinstance(raw_images, list) or len(raw_images) > MAX_IMAGES_PER_REQUEST:
            _bad(f"Field 'images' must be a list of at most {MAX_IMAGES_PER_REQUEST} data URLs.")
        for item in raw_images:
            try:
                images.append(parse_image_data_url(item))
            except ValueError as exc:
                _bad(str(exc))

    size = body.get("size")
    if size is None:
        size = DEFAULT_SIZE
    if not isinstance(size, str) or size not in SIZE_SUFFIX_BY_NAME:
        _bad("Field 'size' must be one of s2048, s512, s0, raw.")

    fmt = body.get("response_format")
    if fmt is not None and fmt != "b64_json":
        _bad("Only response_format 'b64_json' is supported.")

    n = body.get("n")
    if n is not None and (type(n) is not int or n != 1):
        _bad("Only n=1 is supported.")

    model = body.get("model")
    if model is None:
        model = default_image_model()
    elif not isinstance(model, str) or not NAME.fullmatch(model):
        _bad("Supply a valid model name from the model list.", "unknown_model")

    return ImageRequest(prompt=prompt, images=tuple(images), size_suffix=SIZE_SUFFIX_BY_NAME[size], model=model)


def clean_reply_text(service: Any, text: str) -> str:
    """Drop attachment placeholders and their numeric residue, then pass the shared credential guard."""
    if not text:
        return ""
    cleaned = ARTIFACTS_RE.sub("", text)
    cleaned = _RESIDUE_LINE_RE.sub("", cleaned)
    cleaned = _BLANK_RUN_RE.sub("\n\n", cleaned).strip()
    if cleaned and hasattr(service, "guard_output"):
        try:
            service.guard_output(cleaned)
        except ValueError:
            raise detached(OUTPUT_GUARD) from None
    return cleaned


def classify_no_image_reply(text: str) -> str:
    """Category of the text that came back without a generated image; the text itself is never kept."""
    if not text or not text.strip():
        return "empty"
    cleaned = _RESIDUE_LINE_RE.sub("", ARTIFACTS_RE.sub("", text)).strip()
    if not cleaned:
        return "placeholder_only"
    if _canon_refusal_text(cleaned).startswith(_NO_ACCESS_PREFIXES):
        return "no_access_to_content"
    if _is_refusal(cleaned):
        return "canned_refusal"
    return "other_text"


def contract_error(exc: UpstreamError) -> UpstreamError:
    """Keep the documented status set (400/401/404/429/502/503) with fixed, credential-free messages."""
    if exc.status_code in CONTRACT_STATUSES:
        return exc
    status = 502 if exc.status_code in (500, 504) else 503
    return UpstreamError(exc.message, status, exc.code, cause=exc.cause, retry_after=exc.retry_after)


def _map_local_fault(exc: BaseException) -> UpstreamError:
    if isinstance(exc, ImageFetchRateLimited):
        return detached(IMAGE_FETCH_RATE)
    if isinstance(exc, ImageFetchCookieRewrite):
        return detached(IMAGE_COOKIE_REWRITE)
    if isinstance(exc, ImageFetchError):
        return detached(IMAGE_FETCH_FAILED)
    if isinstance(exc, ImageGenerationError):
        return detached(NO_IMAGE)
    return detached(FAILED)


# Failures that stay local to this request: they never trip, cool down, or fail over the account.
_LOCAL_FAULTS = (ImageFetchError, ImageFetchRateLimited, ImageGenerationError)


async def _attempt(
    service: Any, alias: str, req: ImageRequest, settle_s: float, diag: dict[str, Any] | None = None
) -> ImageGenerationResult:
    """One generation on one account. Image-host faults are re-raised only after the session operation closes."""
    local_fault: BaseException | None = None
    result: ImageGenerationResult | None = None
    op = service.operation(generate=True, alias=alias) if hasattr(service, "slots") else service.operation(generate=True)
    async with op as (client, _published):
        try:
            result = await client.generate_image(
                req.prompt,
                model=req.model,
                images=[(img.data, img.mime_type) for img in req.images] or None,
                size_suffix=req.size_suffix,
                upload_settle_s=settle_s if req.images else 0.0,
            )
        except _LOCAL_FAULTS as exc:
            local_fault = exc
    if local_fault is not None:
        if isinstance(local_fault, ImageGenerationError) and diag is not None:
            reply = getattr(local_fault, "reply_text", "")
            reply = reply if isinstance(reply, str) else ""
            diag["no_image_reply"] = classify_no_image_reply(reply)
            diag["no_image_text_chars"] = len(reply)
        mapped = _map_local_fault(local_fault)
        mapped.local_fault = True  # image-host or no-image fault: never recorded against the account
        raise mapped from None
    assert result is not None
    return result


def record_generation_fault(service: Any, alias: str, exc: UpstreamError, model: str) -> bool:
    """Record a generation-stage fault on ``alias`` like the chat path; True when the next account may serve."""
    if exc.code == "upstream_overloaded":
        if hasattr(service, "record_upstream_overloaded"):
            service.record_upstream_overloaded(alias)
        return True
    if exc.code == "upstream_error":
        if not hasattr(service, "record_upstream_error"):
            return False
        err_code, http_status = error_numbers(exc)
        return bool(service.record_upstream_error(alias, error_code=err_code, http_status=http_status, model=model))
    if exc.code in _RECORDED_FAULT_CODES and hasattr(service, "record_failover_fault"):
        service.record_failover_fault(alias, exc.code, model=model)
    return exc.code in _FAILOVER_CODES


def next_candidate(service: Any, remaining: list[str], model: str) -> str:
    """First candidate in order that is not cooling; when every one is cooling, the one ready soonest.

    A cooling account is skipped only while another candidate is left, so a single-account list (``/a/main``)
    keeps queueing through its cooldown within the pinned budget exactly as before.
    """
    if len(remaining) <= 1 or not hasattr(service, "get_slot"):
        return remaining[0]
    now = time.monotonic()
    ready_at: dict[str, float] = {}
    for alias in remaining:
        slot = service.get_slot(alias)
        until = slot.effective_cooldown_until(model) if slot is not None else 0.0
        if until <= now:
            return alias
        ready_at[alias] = until
    return min(remaining, key=lambda a: ready_at[a])


async def generate(
    service: Any,
    req: ImageRequest,
    *,
    allowed_aliases: tuple[str, ...] | None,
    disconnect_check: Callable[[], Awaitable[bool]] | None = None,
    diag: dict[str, Any] | None = None,
    req_id: str | None = None,
) -> tuple[str, ImageGenerationResult]:
    """Try each candidate account at most once; stop at the first image-host fault (no blind replays)."""
    order = parse_account_order(os.environ.get("GPOOL_IMAGE_ACCOUNT_ORDER"))
    aliases = candidate_aliases(service, allowed_aliases, order)
    if not aliases:
        raise detached(NO_ACCOUNT)
    settle_s = upload_settle_s()
    last_error: UpstreamError | None = None
    tried: list[str] = []
    remaining = list(aliases)
    while remaining:
        alias = next_candidate(service, remaining, req.model)
        remaining.remove(alias)
        if hasattr(service, "slots"):
            slot = service.get_slot(alias)
            if slot is None:
                continue
            supports = getattr(slot.service, "supports_model", None)
            if callable(supports) and supports(req.model) is False:
                last_error = detached(UNAVAILABLE)
                continue
            if slot.service.state is SessionState.AWAITING_OPERATOR and getattr(slot, "psid", ""):
                await service.ensure_active(alias, quiet=True)
            try:
                lease = await service.acquire_slot(
                    sticky_alias=alias,
                    model=req.model,
                    allowed_aliases=(alias,),
                    disconnect_check=disconnect_check,
                    pinned=True,
                )
            except UpstreamError as exc:
                last_error = exc
                continue
        else:
            lease = None
        if tried and diag is not None:
            diag["failover_from"] = tried[-1]
        tried.append(alias)
        if diag is not None:
            diag["account"] = alias
            diag["accounts_tried"] = len(tried)
            if lease is not None:
                diag["queue_wait_ms"] = round(float(getattr(lease, "queue_wait_ms", 0.0) or 0.0), 1)
                diag["paced_ms"] = round(float(getattr(lease, "paced_ms", 0.0) or 0.0), 1)
            if hasattr(service, "slot_error_epoch"):
                diag["error_epoch"] = service.slot_error_epoch(alias)
        if req_id and hasattr(service, "mark_slot_acquired"):
            service.mark_slot_acquired(req_id, alias)
        try:
            result = await _attempt(service, alias, req, settle_s, diag)
            return alias, result
        except UpstreamError as exc:
            if getattr(exc, "local_fault", False):
                raise
            if record_generation_fault(service, alias, exc, req.model):
                last_error = exc
                continue
            raise
        finally:
            if lease is not None:
                service.release_slot(lease)
    raise last_error if last_error is not None else detached(NO_ACCOUNT)


def _image_lock(request: Request) -> asyncio.Lock:
    lock = getattr(request.app.state, "image_generation_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        request.app.state.image_generation_lock = lock
    return lock


def lock_wait_s() -> float:
    raw = os.environ.get("GPOOL_IMAGE_QUEUE_TIMEOUT_S", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_LOCK_WAIT_S
    except ValueError:
        value = DEFAULT_LOCK_WAIT_S
    return DEFAULT_LOCK_WAIT_S if value != value or value <= 0 else min(value, 600.0)


async def handle(
    request: Request,
    *,
    path_scope: str | None,
    resolve_scope: Callable[..., tuple[tuple[str, ...] | None, str, str]],
    diag_log: Any,
) -> JSONResponse:
    service = request.app.state.gemini
    allowed_aliases, route_scope, route_source = resolve_scope(request, service, path_scope=path_scope)
    req = await read_image_request(request)
    started = time.monotonic()
    req_id = uuid.uuid4().hex[:10]
    track = hasattr(service, "begin_request") and hasattr(service, "finish_request")
    if track:
        service.begin_request(req_id, req.model, None)
    diag: dict[str, Any] = {
        "time": time.strftime("%H:%M:%S"),
        "kind": "image",
        "account": "",
        "route_scope": route_scope,
        "route_source": route_source,
        "model": req.model,
        "stream": False,
        "msgs": 1,
        "images": len(req.images),
        "prompt_chars": len(req.prompt),
        "queue_wait_ms": 0.0,
        "paced_ms": 0.0,
        "accounts_tried": 0,
        "total_s": None,
        "status_code": 0,
        "status": "pending",
        "error_type": "",
        "error_code": None,
        "http_status": None,
        "image_bytes": 0,
        "image_mime": "",
        "image_hops": 0,
    }

    async def _disconnected() -> bool:
        return await request.is_disconnected()

    lock = _image_lock(request)
    try:
        try:
            async with asyncio.timeout(lock_wait_s()):
                await lock.acquire()
        except TimeoutError:
            raise detached(QUEUE_TIMEOUT) from None
        try:
            alias, result = await generate(
                service,
                req,
                allowed_aliases=allowed_aliases,
                disconnect_check=_disconnected,
                diag=diag,
                req_id=req_id if track else None,
            )
        finally:
            lock.release()
        text = clean_reply_text(service, result.text)
        image = result.image
        payload = {
            "created": int(time.time()),
            "data": [
                {
                    "b64_json": base64.b64encode(image.data).decode("ascii"),
                    "mime_type": image.mime_type,
                    "width": image.width,
                    "height": image.height,
                    "bytes": len(image.data),
                }
            ],
            "text": text,
        }
        diag.update(
            account=alias,
            status_code=200,
            status="ok",
            image_bytes=len(image.data),
            image_mime=image.mime_type,
            image_hops=image.hops,
        )
        return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})
    except UpstreamError as exc:
        mapped = contract_error(exc)
        code_num, http_num = error_numbers(exc)
        diag.update(
            status_code=mapped.status_code,
            status="error",
            error_type=error_type_name(exc),
            error_code=code_num,
            http_status=http_num,
        )
        if mapped is exc:
            raise
        raise mapped from None
    except HTTPException as exc:
        diag.update(status_code=exc.status_code, status="error", error_type="HTTPException")
        raise
    except asyncio.CancelledError:
        diag.update(status="cancelled")
        raise
    finally:
        diag["total_s"] = round(time.monotonic() - started, 3)
        epoch = diag.pop("error_epoch", None)
        if diag_log is not None:
            diag_log.append(diag)
        if track:
            _finish_request(service, req_id, diag, error_epoch=epoch)


def history_note(diag: dict[str, Any]) -> str:
    """Request-history note from counts and sizes only: never the prompt, image bytes, URLs or reply text."""
    parts = ["生图"]
    if diag.get("route_scope"):
        parts.insert(0, f"[{diag['route_scope']}]")
    if diag.get("images"):
        parts.append(f"参考图{int(diag['images'])}")
    if diag.get("image_bytes"):
        parts.append(f"{int(diag['image_bytes'])}B")
    if diag.get("failover_from"):
        parts.append(f"切号成功<-{diag['failover_from']}" if diag.get("status") == "ok" else f"切号<-{diag['failover_from']}")
    if diag.get("status") not in ("ok", "pending") and diag.get("error_type"):
        parts.append(str(diag["error_type"]))
    if diag.get("no_image_reply"):
        parts.append(f"无图:{diag['no_image_reply']}/{int(diag.get('no_image_text_chars') or 0)}字")
    return " ".join(parts)


def _finish_request(service: Any, req_id: str, diag: dict[str, Any], *, error_epoch: int | None) -> None:
    try:
        service.finish_request(
            req_id,
            path="/v1/images/generations",
            account=str(diag.get("account") or getattr(service, "active_alias", "") or "main"),
            model=str(diag.get("model") or ""),
            status_code=int(diag.get("status_code") or (499 if diag.get("status") == "cancelled" else 500)),
            status_text=str(diag.get("status") if diag.get("status") != "pending" else "error"),
            ttft_s=None,
            total_s=diag.get("total_s"),
            note=history_note(diag),
            tokens_est=0,
            expected_error_epoch=error_epoch,
        )
    except Exception:
        # Bookkeeping must never mask the request's own result.
        pass
