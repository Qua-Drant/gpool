from __future__ import annotations

import json
import math
import re
from fastapi import HTTPException, Request
import orjson

MAX_BODY = 16 * 1024 * 1024
MAX_TOOLS = 128
NAME = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
CALL_ID = re.compile(r"^[\x21-\x7E]{1,128}$")
CONTENT_TYPE = re.compile(r"^application/json(?:\s*;.*)?$", re.I)
READ_FIELDS = {"path", "filePath", "offset", "limit"}
_BAD_TEXT_CHARS_RE = re.compile(r"[\x00\ud800-\udfff]")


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


def read_args(arguments, read_target) -> bool:
    if not read_target or not isinstance(arguments, dict) or not arguments or arguments.keys() - READ_FIELDS:
        return False
    paths = arguments.keys() & {"path", "filePath"}
    if len(paths) != 1 or arguments[next(iter(paths))] != read_target:
        return False
    return all(type(arguments[key]) is int and 0 <= arguments[key] <= 10000 for key in arguments.keys() - paths)


def reject_constant(_):
    raise ValueError("Non-finite JSON number.")


def decode_json(text: str | bytes | bytearray | memoryview):
    try:
        return orjson.loads(text)
    except orjson.JSONDecodeError:
        s = bytes(text).decode("utf-8") if isinstance(text, (bytes, bytearray, memoryview)) else text
        return json.loads(s, parse_constant=reject_constant)


def normalize_content(content, *, _no_surrogates: bool = False) -> str:
    if content is None:
        return ""
    cleaned = clean_text(content, _no_surrogates=_no_surrogates)
    if cleaned is not None:
        return cleaned
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(clean_text(part, _no_surrogates=_no_surrogates) or "")
            elif isinstance(part, dict):
                ptype = part.get("type", "text")
                if ptype in ("text", "input_text", "output_text") and isinstance(part.get("text"), str):
                    parts.append(clean_text(part["text"], _no_surrogates=_no_surrogates) or "")
                else:
                    reject("Only text content blocks are supported.")
            else:
                reject("Invalid message content block.")
        return "\n".join(parts)
    reject("Invalid message content.")


def validate_tool_item(tool, read_target: str | None) -> None:
    if not isinstance(tool, dict) or tool.get("type", "function") != "function":
        reject("Unsupported tool definition.")
    fn = tool.get("function") or tool
    if not isinstance(fn, dict):
        reject("Missing tool function specification.")
    name = fn.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        reject("Invalid tool function name.")
    if read_target is not None and name != "read":
        reject("Scoped mode only allows the read tool.")
    params = fn.get("parameters")
    if params is not None and not isinstance(params, dict):
        reject("Tool parameters must be a JSON Schema object.")


def validate_call_item(call, read_target: str | None) -> str:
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
    if read_target is not None:
        try:
            parsed_args = decode_json(args_raw) if args_raw.strip() else {}
        except (ValueError, RecursionError):
            parsed_args = {}
        if name != "read" or not read_args(parsed_args, read_target):
            reject("Scoped mode rejected tool_call arguments.")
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

    read_target = request.app.state.read_target
    tools = body.get("tools")
    if tools is not None:
        if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
            reject("Invalid tools list.")
        if read_target is not None and len(tools) > 1:
            reject("Scoped mode allows at most one tool.")
        for t in tools:
            validate_tool_item(t, read_target)

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        reject("Field 'messages' must be a non-empty list.")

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
                validate_call_item(call, read_target)
        content = message.get("content")
        if content is None and role == "assistant" and calls:
            message["content"] = None
        else:
            message["content"] = normalize_content(content, _no_surrogates=used_orjson)
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id:
                reject("Tool result message requires tool_call_id.")
    return body
