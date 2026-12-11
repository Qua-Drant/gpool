from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Any

from fastapi import HTTPException, Request
import orjson

MAX_BODY = 24 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGES_PER_REQUEST = 4
_MAX_IMAGE_B64_LEN = ((MAX_IMAGE_BYTES + 2) // 3) * 4
ALLOWED_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
IMAGE_MIME_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
MAX_TOOLS = 128
NAME = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
CONTENT_TYPE = re.compile(r"^application/json(?:\s*;.*)?$", re.I)
_BAD_TEXT_CHARS_RE = re.compile(r"[\x00\ud800-\udfff]")
_DATA_IMAGE_HEADER_RE = re.compile(r"^data:(image/[a-z0-9.+-]+);base64$", re.I)


@dataclass(frozen=True, slots=True)
class InboundImage:
    """Immutable in-memory validated image payload."""

    data: bytes
    mime_type: str
    sha256: str

    def __repr__(self) -> str:
        return (
            f"InboundImage(mime_type={self.mime_type!r}, "
            f"size={len(self.data)}, sha256={self.sha256[:12]!r})"
        )


def _matches_magic_bytes(data: bytes, mime_type: str) -> bool:
    if mime_type == "image/png":
        return len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n"
    if mime_type == "image/jpeg":
        return len(data) >= 3 and data[:3] == b"\xff\xd8\xff"
    if mime_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if mime_type == "image/gif":
        return len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a")
    return False


def parse_image_data_url(url: Any) -> InboundImage:
    """Strictly validate and decode a data:image/{png,jpeg,webp,gif};base64 URL purely in memory."""
    if not isinstance(url, str) or not url:
        raise ValueError("Image URL must be a non-empty base64 data URI.")
    header, sep, b64_payload = url.partition(",")
    if not sep:
        raise ValueError("Only base64 data:image/{png,jpeg,webp,gif} URLs are supported.")
    match = _DATA_IMAGE_HEADER_RE.fullmatch(header)
    if match is None:
        raise ValueError("Only base64 data:image/{png,jpeg,webp,gif} URLs are supported.")
    mime_type = match.group(1).lower()
    if mime_type not in ALLOWED_IMAGE_MIMES:
        raise ValueError(f"Unsupported image MIME type: {mime_type}.")
    if not b64_payload:
        raise ValueError("Image base64 payload must not be empty.")
    if len(b64_payload) > _MAX_IMAGE_B64_LEN:
        raise ValueError("Image exceeds the 8 MiB per-image limit.")
    if not b64_payload.isascii():
        raise ValueError("Invalid base64 image data.")
    try:
        raw = base64.b64decode(b64_payload, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Invalid base64 image data.") from None
    if not raw:
        raise ValueError("Image data must not be empty.")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds the 8 MiB per-image limit.")
    if not _matches_magic_bytes(raw, mime_type):
        raise ValueError("Image binary header does not match declared MIME type.")
    digest = hashlib.sha256(raw).hexdigest()
    return InboundImage(data=raw, mime_type=mime_type, sha256=digest)


def fail(status: int, code: str, message: str):
    raise HTTPException(status, detail={"message": message, "code": code})


def reject(detail: str = "Invalid OpenAI chat completion request."):
    fail(400, "invalid_request", detail)


def clean_text(value, *, _no_surrogates: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    if not value:
        return ""
    if _no_surrogates or value.isascii():
        return value.replace("\x00", "") if "\x00" in value else value
    if not _BAD_TEXT_CHARS_RE.search(value):
        return value
    return _BAD_TEXT_CHARS_RE.sub("", value)


def reject_constant(_):
    raise ValueError("Non-finite JSON number.")


def decode_json(text: str | bytes | bytearray | memoryview):
    try:
        return orjson.loads(text)
    except orjson.JSONDecodeError:
        s = bytes(text).decode("utf-8") if isinstance(text, (bytes, bytearray, memoryview)) else text
        return json.loads(s, parse_constant=reject_constant)


def normalize_content(
    content,
    *,
    role: str = "user",
    _no_surrogates: bool = False,
) -> str | list[dict[str, Any]]:
    if content is None:
        return ""
    cleaned = clean_text(content, _no_surrogates=_no_surrogates)
    if cleaned is not None:
        return cleaned
    if isinstance(content, list):
        parts: list[str] = []
        blocks: list[dict[str, Any]] = []
        has_image = False
        for part in content:
            if isinstance(part, str):
                text = clean_text(part, _no_surrogates=_no_surrogates) or ""
                parts.append(text)
                blocks.append({"type": "text", "text": text})
            elif isinstance(part, dict):
                ptype = part.get("type", "text")
                if ptype in ("text", "input_text", "output_text") and isinstance(part.get("text"), str):
                    text = clean_text(part["text"], _no_surrogates=_no_surrogates) or ""
                    parts.append(text)
                    blocks.append({"type": "text", "text": text})
                elif ptype == "image_url":
                    if role != "user":
                        reject("Image content blocks are only supported for user messages.")
                    image_obj = part.get("image_url")
                    if not isinstance(image_obj, dict) or not isinstance(image_obj.get("url"), str):
                        reject("Malformed image_url content block.")
                    try:
                        inbound = parse_image_data_url(image_obj["url"])
                    except ValueError as exc:
                        reject(str(exc))
                    has_image = True
                    blocks.append({"type": "image", "image": inbound})
                else:
                    reject("Only text and user data:image/* image_url content blocks are supported.")
            else:
                reject("Invalid message content block.")
        return blocks if has_image else "\n".join(parts)
    reject("Invalid message content.")


def validate_tool_item(tool) -> None:
    if not isinstance(tool, dict) or tool.get("type", "function") != "function":
        reject("Unsupported tool definition.")
    fn = tool.get("function") or tool
    if not isinstance(fn, dict):
        reject("Missing tool function specification.")
    name = fn.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        reject("Invalid tool function name.")
    params = fn.get("parameters")
    if params is not None and not isinstance(params, dict):
        reject("Tool parameters must be a JSON Schema object.")


def validate_call_item(call) -> str:
    if not isinstance(call, dict) or call.get("type", "function") != "function":
        reject("Invalid assistant tool_calls item.")
    call_id = call.get("id")
    fn = call.get("function")
    if not isinstance(call_id, str) or not call_id or not isinstance(fn, dict):
        reject("Malformed tool_call id or function.")
    name = fn.get("name")
    args_raw = fn.get("arguments", "{}")
    if not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(args_raw, str):
        reject("Malformed tool_call function name or arguments.")
    return call_id


async def validated_body(request: Request) -> dict:
    types = request.headers.getlist("content-type")
    if len(types) != 1 or not CONTENT_TYPE.fullmatch(types[0].strip()):
        fail(415, "content_type", "Use application/json with UTF-8 encoding.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY:
            fail(413, "body_too_large", "The request body exceeds the local limit.")
        raw.extend(chunk)
    used_orjson = False
    try:
        body = orjson.loads(raw)
        used_orjson = True
    except orjson.JSONDecodeError:
        try:
            body = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
        except (ValueError, RecursionError):
            reject("Malformed UTF-8 JSON body.")
    if not isinstance(body, dict):
        reject("JSON body must be an object.")

    model = body.get("model")
    if not isinstance(model, str) or not NAME.fullmatch(model):
        fail(400, "unknown_model", "Supply a valid model name from the model list.")

    if "stream" in body and type(body["stream"]) is not bool:
        reject("Field 'stream' must be a boolean.")

    if "reasoning_effort" in body and body["reasoning_effort"] is not None:
        effort = body["reasoning_effort"]
        if not isinstance(effort, str) or effort.strip().lower() not in {"none", "minimal", "low", "medium", "high"}:
            reject("Invalid reasoning_effort value.")

    for num_field in ("max_tokens", "max_completion_tokens", "temperature", "top_p", "frequency_penalty", "presence_penalty", "seed"):
        if num_field in body and body[num_field] is not None:
            val = body[num_field]
            if type(val) not in (int, float) or (type(val) is float and not math.isfinite(val)):
                reject(f"Invalid numeric parameter: {num_field}")

    tools = body.get("tools")
    if tools is not None:
        if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
            reject("Invalid tools list.")
        for t in tools:
            validate_tool_item(t)

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        reject("Field 'messages' must be a non-empty list.")

    last_image_turn_count = 0
    for message in messages:
        if not isinstance(message, dict):
            reject("Each message must be an object.")
        role = message.get("role")
        if role not in ("system", "developer", "user", "assistant", "tool"):
            reject(f"Unsupported message role: {role}")
        calls = message.get("tool_calls")
        if calls is not None:
            if role != "assistant" or not isinstance(calls, list):
                reject("Invalid tool_calls on message.")
            for call in calls:
                validate_call_item(call)
        content = message.get("content")
        if content is None and role == "assistant" and calls:
            message["content"] = None
        else:
            normalized = normalize_content(content, role=role, _no_surrogates=used_orjson)
            message["content"] = normalized
            if role == "user" and isinstance(normalized, list):
                img_count = sum(
                    1
                    for item in normalized
                    if isinstance(item, dict) and item.get("type") == "image"
                )
                if img_count > 0:
                    last_image_turn_count = img_count
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                reject("Tool result message requires tool_call_id.")
    if last_image_turn_count > MAX_IMAGES_PER_REQUEST:
        reject(f"At most {MAX_IMAGES_PER_REQUEST} images may be uploaded per request.")
    return body
