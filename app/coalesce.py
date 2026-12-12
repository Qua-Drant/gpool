"""Micro-batch coalescing for scoped, non-streaming background batch requests.

Two request shapes are merged into one upstream generation when several of them arrive within
``batch_coalesce_ms`` for the same scope, model and reasoning effort:

* JSON array requests: the prompt ends with a top-level ``[{"id": int, "input": str, ...}]`` array. The items of
  all requests are renumbered ``0..M-1`` behind the shared prompt lines and the reply is split back by id.
* Single-text requests sharing an instruction header: a long header ending in an instruction line (a line ending
  with ``:``) followed by one short passage. The passages become one JSON array behind a single copy of the shared
  header; header lines a request does not share travel with its own item as ``context``, so nothing is dropped.

A window holding one request sends it unchanged. A merged reply that cannot be split exactly (bad JSON, a missing,
duplicate or out-of-range id, an empty or canned output, an error card) is never returned: every request still
connected is then generated on its own. A client that disconnects only ends its own request.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from difflib import SequenceMatcher
import json
import logging
import re
from typing import Any, Awaitable, Callable

from .errors import ClientDisconnectedError, UpstreamError, detached
from .generation import GenerationResult, ToolContext, _is_canned_reply, _is_refusal
from .tools import ToolChoice
from .translation import PromptBundle

ARRAY = "array"
TEXT = "text"
MIN_COMMON_LINE_RATIO = 0.8
TEXT_MIN_HEADER_CHARS = 200
# A single-text body is one paragraph, or several paragraphs within this many characters.
TEXT_MAX_MULTI_PARAGRAPH_CHARS = 1000
TEXT_REPLY_NOTE = (
    'Apply the instructions above to the "input" of every item in this JSON array. An item\'s "context", when '
    "present, holds extra instructions for that item only. Reply with only a JSON array of the form "
    '[{"id": <id>, "output": "<result>"}] that contains every id exactly once.'
)
_POLL_S = 0.1
_FENCE_RE = re.compile(r"^```[A-Za-z0-9_-]*[ \t]*\r?\n(.*?)\r?\n?```$", re.S)
_logger = logging.getLogger("gpool.coalesce")

RunGeneration = Callable[..., Awaitable[GenerationResult]]


@dataclass(frozen=True)
class ArrayPrompt:
    prefix: str
    items: list[dict[str, Any]]


@dataclass(frozen=True)
class TextPrompt:
    lines: list[str]
    header_end: int  # lines[:header_end] is the header; its last line is the instruction line


@dataclass(frozen=True)
class _Plan:
    prompt: str
    owners: list[tuple[int, int]]  # merged id -> (request index, the request's own id)


def parse_trailing_array(prompt: str) -> ArrayPrompt | None:
    """The prompt's trailing top-level ``[{"id": int, "input": str, ...}]`` array, or None for any other shape."""
    body = (prompt or "").rstrip()
    if not body.endswith("]"):
        return None
    decoder = json.JSONDecoder()
    pos = body.find("[")
    while pos != -1:
        if body[pos + 1:].lstrip()[:1] == "{":
            try:
                value, end = decoder.raw_decode(body, pos)
            except ValueError:
                end = -1
            if end == len(body):
                return ArrayPrompt(body[:pos], value) if _valid_items(value) else None
        pos = body.find("[", pos + 1)
    return None


def _valid_items(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    seen: set[int] = set()
    for item in value:
        if not isinstance(item, dict) or type(item.get("id")) is not int or not isinstance(item.get("input"), str):
            return False
        if item["id"] in seen:
            return False
        seen.add(item["id"])
    return True


def _is_instruction_line(line: str) -> bool:
    return line.rstrip().endswith(":")


def _short_or_single(body: str) -> bool:
    return bool(body) and ("\n\n" not in body or len(body) <= TEXT_MAX_MULTI_PARAGRAPH_CHARS)


def parse_single_text(prompt: str) -> TextPrompt | None:
    """Split a prompt into an instruction header (>= 200 characters) and one short passage, or None.

    The split is the last instruction line followed by a non-empty passage; when requests are merged it moves back
    to the last instruction line all of them share, so a passage line ending with ``:`` stays in the passage.
    """
    lines = (prompt or "").split("\n")
    for idx in range(len(lines) - 2, -1, -1):
        if not _is_instruction_line(lines[idx]):
            continue
        body = "\n".join(lines[idx + 1:]).strip()
        if not body:
            continue
        if len("\n".join(lines[:idx + 1])) < TEXT_MIN_HEADER_CHARS or not _short_or_single(body):
            return None
        return TextPrompt(lines, idx + 1)
    return None


def _common_lines(seqs: list[list[str]]) -> list[str]:
    common = list(seqs[0])
    for seq in seqs[1:]:
        matcher = SequenceMatcher(None, common, seq, autojunk=False)
        common = [line for a, _, size in matcher.get_matching_blocks() for line in common[a:a + size]]
    return common


def _matched_positions(common: list[str], lines: list[str]) -> list[int]:
    """Positions in ``lines`` of the subsequence ``common`` (earliest match)."""
    out: list[int] = []
    idx = 0
    for pos, line in enumerate(lines):
        if idx < len(common) and line == common[idx]:
            out.append(pos)
            idx += 1
    return out if idx == len(common) else []


def _shares_enough(common: list[str], seqs: list[list[str]]) -> bool:
    return len(common) >= MIN_COMMON_LINE_RATIO * max(len(seq) for seq in seqs)


def _renumber(items_by_request: list[list[dict[str, Any]]]) -> tuple[list[dict[str, Any]], list[tuple[int, int]]]:
    merged: list[dict[str, Any]] = []
    owners: list[tuple[int, int]] = []
    for idx, items in enumerate(items_by_request):
        for item in items:
            owners.append((idx, item["id"]))
            merged.append({**item, "id": len(merged)})
    return merged, owners


def _array_plan(shapes: list[ArrayPrompt]) -> _Plan | None:
    heads = [shape.prefix.rstrip().split("\n") for shape in shapes]
    common = _common_lines(heads)
    if not _shares_enough(common, heads):
        return None
    first = shapes[0].prefix
    sep = first[len(first.rstrip()):] or "\n"
    merged, owners = _renumber([shape.items for shape in shapes])
    return _Plan("\n".join(common) + sep + json.dumps(merged, ensure_ascii=False), owners)


def _text_plan(shapes: list[TextPrompt]) -> _Plan | None:
    common = _common_lines([shape.lines[:shape.header_end] for shape in shapes])
    last = next((k for k in range(len(common) - 1, -1, -1) if _is_instruction_line(common[k])), None)
    if last is None:
        return None
    header = common[:last + 1]
    items: list[list[dict[str, Any]]] = []
    heads: list[list[str]] = []
    for shape in shapes:
        positions = _matched_positions(header, shape.lines[:shape.header_end])
        if not positions:
            return None
        split = positions[-1] + 1
        head = shape.lines[:split]
        body = "\n".join(shape.lines[split:]).strip()
        if len("\n".join(head)) < TEXT_MIN_HEADER_CHARS or not _short_or_single(body):
            return None
        shared = set(positions)
        context = [line for pos, line in enumerate(head) if pos not in shared and line.strip()]
        item: dict[str, Any] = {"id": 0, "input": body}
        if context:
            item["context"] = "\n".join(context)
        items.append([item])
        heads.append(head)
    if not _shares_enough(header, heads):
        return None
    merged, owners = _renumber(items)
    prompt = "\n".join(header) + "\n" + json.dumps(merged, ensure_ascii=False) + "\n\n" + TEXT_REPLY_NOTE
    return _Plan(prompt, owners)


def _build_plan(kind: str, shapes: list[Any]) -> _Plan | None:
    return _array_plan(shapes) if kind == ARRAY else _text_plan(shapes)


def _reply_array(text: str) -> list[Any] | None:
    body = (text or "").strip()
    fenced = _FENCE_RE.match(body)
    if fenced is not None:
        body = fenced.group(1).strip()
    try:
        value = json.loads(body)
    except ValueError:
        return None
    return value if isinstance(value, list) else None


def split_coalesced_output(
    text: str,
    owners: list[tuple[int, int]],
    requests: int,
    *,
    plain_text: bool = False,
) -> list[str] | None:
    """Split a merged reply back per request, or None unless every merged id is answered exactly once.

    Array requests get their own JSON array with their own ids; single-text requests get the stripped output.
    """
    value = _reply_array(text)
    if value is None:
        return None
    by_id: dict[int, dict[str, Any]] = {}
    for item in value:
        if not isinstance(item, dict):
            return None
        gid, out = item.get("id"), item.get("output")
        if type(gid) is not int or not 0 <= gid < len(owners) or gid in by_id or not isinstance(out, str):
            return None
        if (plain_text and not out.strip()) or _is_refusal(out):
            return None
        by_id[gid] = item
    if len(by_id) != len(owners):
        return None
    parts: list[list[dict[str, Any]]] = [[] for _ in range(requests)]
    for gid, (idx, local_id) in enumerate(owners):
        parts[idx].append({**by_id[gid], "id": local_id})
    if plain_text:
        return [part[0]["output"].strip() for part in parts]
    return [json.dumps(part, ensure_ascii=False) for part in parts]


def classify(prompt: str, max_chars: int) -> tuple[str, Any] | None:
    """The coalescing shape of a prompt, or None when it must pass through at once."""
    if len(prompt) > max_chars:
        return None
    array = parse_trailing_array(prompt)
    if array is not None:
        return ARRAY, array
    text = parse_single_text(prompt)
    return (TEXT, text) if text is not None else None


_SOLO = object()
_FALLBACK = object()
_DIAG_KEYS = ("account", "queue_wait_ms", "paced_ms", "error_epoch", "failover_from", "refusal_retry_from")


class _Member:
    __slots__ = ("shape", "diag", "future", "gone")

    def __init__(self, shape: Any, diag: dict[str, Any] | None) -> None:
        self.shape = shape
        self.diag = diag
        self.future: asyncio.Future = asyncio.get_running_loop().create_future()
        self.gone = False

    def resolve(self, value: Any) -> None:
        if not self.future.done():
            self.future.set_result(value)


class _Group:
    __slots__ = ("key", "kind", "context", "members", "flush")

    def __init__(self, key: tuple, kind: str, context: tuple) -> None:
        self.key = key
        self.kind = kind
        self.context = context
        self.members: list[_Member] = []
        self.flush = asyncio.Event()

    def live(self) -> list[_Member]:
        return [m for m in self.members if not m.gone]


class BatchCoalescer:
    """Collects coalescible requests per (scope, model, reasoning effort, shape) and dispatches them together."""

    def __init__(self) -> None:
        self._open: dict[tuple, list[_Group]] = {}
        self._tasks: set[asyncio.Task] = set()

    async def generate(
        self,
        run: RunGeneration,
        service: Any,
        requested: str,
        bundle: PromptBundle,
        tools: ToolContext,
        *,
        reasoning_effort: str | None,
        diag: dict[str, Any] | None,
        req_id: str,
        allowed_aliases: tuple[str, ...],
        disconnect_check: Callable[[], Awaitable[bool]] | None,
    ) -> GenerationResult:
        async def alone() -> GenerationResult:
            return await run(
                service,
                requested,
                bundle,
                tools,
                reasoning_effort=reasoning_effort,
                diag=diag,
                req_id=req_id,
                allowed_aliases=allowed_aliases,
                disconnect_check=disconnect_check,
            )

        window_s = float(getattr(service, "batch_coalesce_ms", 0.0) or 0.0) / 1000.0
        max_chars = int(getattr(service, "batch_coalesce_max_chars", 0) or 0)
        max_items = int(getattr(service, "batch_coalesce_max_items", 0) or 0)
        shape = classify(bundle.prompt, max_chars) if window_s > 0.0 and max_chars > 0 and max_items > 0 else None
        if shape is None:
            return await alone()
        kind, parsed = shape
        member = _Member(parsed, diag)
        key = (",".join(sorted(allowed_aliases)), requested, reasoning_effort or "", kind)
        self._join(key, kind, member, (run, service, requested, reasoning_effort, allowed_aliases),
                   window_s, max_chars, max_items)
        outcome = await self._wait(member, disconnect_check)
        if outcome is _SOLO or outcome is _FALLBACK:
            return await alone()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def _join(self, key: tuple, kind: str, member: _Member, context: tuple,
              window_s: float, max_chars: int, max_items: int) -> None:
        for group in list(self._open.get(key, ())):
            plan = _build_plan(kind, [m.shape for m in group.live()] + [member.shape])
            if plan is None:
                continue
            if len(plan.prompt) > max_chars or len(plan.owners) > max_items:
                self._close(group)
                continue
            group.members.append(member)
            if len(plan.prompt) >= max_chars or len(plan.owners) >= max_items:
                self._close(group)
            return
        group = _Group(key, kind, context)
        group.members.append(member)
        self._open.setdefault(key, []).append(group)
        task = asyncio.create_task(self._run_group(group, window_s))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        own_items = len(member.shape.items) if kind == ARRAY else 1
        if own_items >= max_items:
            self._close(group)

    def _close(self, group: _Group) -> None:
        groups = self._open.get(group.key)
        if groups is not None and group in groups:
            groups.remove(group)
            if not groups:
                self._open.pop(group.key, None)
        group.flush.set()

    @staticmethod
    async def _wait(member: _Member, disconnect_check: Callable[[], Awaitable[bool]] | None) -> Any:
        try:
            while True:
                await asyncio.wait((member.future,), timeout=_POLL_S)
                if member.future.done():
                    return member.future.result()
                if disconnect_check is not None and await disconnect_check():
                    raise ClientDisconnectedError()
        except BaseException:
            member.gone = True
            raise

    async def _run_group(self, group: _Group, window_s: float) -> None:
        try:
            await asyncio.wait_for(group.flush.wait(), timeout=window_s)
        except asyncio.TimeoutError:
            pass
        self._close(group)
        await self._dispatch(group)

    async def _dispatch(self, group: _Group) -> None:
        live = group.live()
        if not live:
            return
        if len(live) == 1:
            live[0].resolve(_SOLO)
            return
        plan = _build_plan(group.kind, [m.shape for m in live])
        if plan is None:
            for m in live:
                m.resolve(_FALLBACK)
            return
        run, service, requested, reasoning_effort, allowed_aliases = group.context
        merged_diag: dict[str, Any] = {}

        async def all_gone() -> bool:
            return all(m.gone for m in live)

        try:
            res = await run(
                service,
                requested,
                PromptBundle(prompt=plan.prompt),
                ToolContext(specs=[], choice=ToolChoice()),
                reasoning_effort=reasoning_effort,
                diag=merged_diag,
                req_id="",
                allowed_aliases=allowed_aliases,
                disconnect_check=all_gone,
                keep_canned_reply=True,
            )
        except asyncio.CancelledError:
            for m in live:
                m.resolve(_FALLBACK)
            raise
        except ClientDisconnectedError:
            for m in live:
                m.resolve(ClientDisconnectedError())
            return
        except UpstreamError as exc:
            # Backpressure applies to every merged request alike; anything else is retried request by request.
            for m in live:
                m.resolve(detached(exc) if exc.status_code == 429 else _FALLBACK)
            return
        except Exception as exc:
            _logger.warning("coalesced generation failed (%s); generating each request on its own", type(exc).__name__)
            for m in live:
                m.resolve(_FALLBACK)
            return

        parts = None
        if not _is_canned_reply(res):
            parts = split_coalesced_output(res.text, plan.owners, len(live), plain_text=group.kind == TEXT)
        if parts is None:
            for m in live:
                m.resolve(_FALLBACK)
            return
        for m, text in zip(live, parts):
            if m.diag is not None:
                for k in _DIAG_KEYS:
                    if k in merged_diag:
                        m.diag[k] = merged_diag[k]
                m.diag["coalesced"] = len(live)
            m.resolve(GenerationResult(text, res.resolved))
