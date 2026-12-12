"""Offline tests for JSON array micro-batch coalescing on account-scoped, non-streaming routes.

Concurrent scoped requests whose prompt ends with a top-level ``[{"id": int, "input": str, ...}]`` array are
merged into one upstream generation and the reply is split back by id. Everything else (default ``/v1``,
streaming, tools, images, other prompt shapes) passes through unchanged.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from app.coalesce import BatchCoalescer, parse_trailing_array, split_coalesced_output
from app.errors import ClientDisconnectedError
from app.gemini_service import SessionState
from app.generation import ToolContext, run_generation
from app.main import create_app
from app.pool import AccountPool
from app.tools import ToolChoice
from app.translation import PromptBundle

MODEL = "gemini-4-hydrogen"
MODELS = (MODEL, "gemini-neon")
TOKEN = "e" * 64
HEADERS = {"Host": "127.0.0.1:48963", "Authorization": f"Bearer {TOKEN}"}
SCOPE = ("alt1", "alt2")
SCOPED_URL = "/a/alt1,alt2/v1/chat/completions"
SHARED_RULES = [f"Rule {i}: keep the original meaning and terminology." for i in range(10)]


def _output(text: str) -> SimpleNamespace:
    return SimpleNamespace(text=text, thoughts="", images=[], videos=[], media=[])


def _last_line_items(prompt: str) -> list[dict]:
    return json.loads(prompt.rsplit("\n", 1)[-1])


def _echo_reply(prompt: str) -> str:
    try:
        items = _last_line_items(prompt)
    except ValueError:
        return "plain reply"
    if not all(isinstance(it, dict) and "id" in it for it in items):
        return "plain reply"
    body = json.dumps([{"id": it["id"], "output": f"T:{it['input']}"} for it in items], ensure_ascii=False)
    return f"```json\n{body}\n```"


class _Upstream:
    """Mock upstream recording every prompt; ``reply`` maps a prompt to the reply text."""

    def __init__(self, alias: str, *, reply=_echo_reply, work_s: float = 0.0) -> None:
        self.alias = alias
        self.reply = reply
        self.work_s = work_s
        self.prompts: list[str] = []
        self.access_token = f"tok-{alias}"
        self.cookies = httpx.Cookies()
        self.client = None
        self._models = [
            SimpleNamespace(model_name=m, is_available=True, locked=False, capacity=2) for m in MODELS
        ]

    @property
    def calls(self) -> int:
        return len(self.prompts)

    def list_models(self):
        return list(self._models)

    def resolve_model(self, name: str):
        for m in self._models:
            if m.model_name == name:
                return m
        raise ValueError(f"unknown model {name}")

    async def close(self) -> None:
        return None

    async def generate_content(self, prompt, *, model, temporary, extended_thinking, **_kw):
        self.prompts.append(prompt)
        if self.work_s:
            await asyncio.sleep(self.work_s)
        return _output(self.reply(prompt))

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking, **_kw):
        yield await self.generate_content(
            prompt, model=model, temporary=temporary, extended_thinking=extended_thinking
        )


def _make_pool(*, coalesce_ms: float = 120.0, reply=_echo_reply, work_s: float = 0.0, **kwargs):
    opts = dict(
        fixture_port=None,
        port=48963,
        per_account_concurrency=4,
        max_queue_depth=24,
        queue_timeout_s=2.0,
        batch_coalesce_ms=coalesce_ms,
    )
    opts.update(kwargs)
    pool = AccountPool(**opts)
    now = time.monotonic()
    ups: dict[str, _Upstream] = {}
    for idx, alias in enumerate(("main", "alt1", "alt2")):
        up = _Upstream(alias, reply=reply, work_s=work_s)
        ups[alias] = up
        slot = pool.add_slot(alias, f"psid-{alias}", f"ts-{alias}", {})
        slot.service.client = up
        slot.service.state = SessionState.ACTIVE
        slot.service.rotate_at = now + 3600.0
        slot.service.last_used_at = now - (3 - idx) * 20.0
        slot.service._detect_tier()
    return pool, ups


def _http(pool: AccountPool) -> httpx.AsyncClient:
    app = create_app(token=TOKEN, service=pool)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000), raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:48963")


def _items(*inputs: str, start: int = 0) -> list[dict]:
    return [{"id": start + i, "input": text, "layout_label": "text"} for i, text in enumerate(inputs)]


def _content(items: list[dict], *, title: str = "Section: Methods", rules: list[str] | None = None) -> str:
    lines = list(SHARED_RULES if rules is None else rules) + [title]
    return "\n".join(lines) + "\n" + json.dumps(items, ensure_ascii=False)


def _body(content: str, *, stream: bool = False, **extra) -> dict:
    return {"model": MODEL, "stream": stream, "messages": [{"role": "user", "content": content}], **extra}


def _reply_items(resp: httpx.Response) -> list[dict]:
    assert resp.status_code == 200, (resp.status_code, resp.text)
    content = resp.json()["choices"][0]["message"]["content"].strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(content)


def _upstream_calls(ups: dict[str, _Upstream]) -> int:
    return sum(u.calls for u in ups.values())


def _all_prompts(ups: dict[str, _Upstream]) -> list[str]:
    return [p for u in ups.values() for p in u.prompts]


def _expected(items: list[dict]) -> list[dict]:
    return [{"id": it["id"], "output": f"T:{it['input']}"} for it in items]


# ---- 1. Merge and split back by id ----

async def test_concurrent_array_requests_merge_into_one_generation_and_split_by_id():
    pool, ups = _make_pool()
    batches = [
        _items("alpha", "beta"),
        _items("gamma", start=5),
        _items("delta", "epsilon", "zeta", start=1),
    ]
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_content(b))) for b in batches)
        )

    for resp, items in zip(responses, batches):
        assert _reply_items(resp) == _expected(items)
    assert _upstream_calls(ups) == 1
    merged = _last_line_items(_all_prompts(ups)[0])
    assert [it["id"] for it in merged] == list(range(6))
    assert [it["input"] for it in merged] == ["alpha", "beta", "gamma", "delta", "epsilon", "zeta"]
    assert all(it["layout_label"] == "text" for it in merged)
    assert ups["main"].calls == 0


async def test_single_request_in_window_passes_through_unchanged():
    pool, ups = _make_pool()
    content = _content(_items("solo one", "solo two"))
    async with _http(pool) as http:
        resp = await http.post(SCOPED_URL, headers=HEADERS, json=_body(content))

    assert _reply_items(resp) == _expected(_items("solo one", "solo two"))
    assert _all_prompts(ups) == [f"[User]\n{content}"]


# ---- 2. Unusable merged reply falls back to one call per request ----

def _bad_reply_for_merged(bad: str):
    def reply(prompt: str) -> str:
        items = _last_line_items(prompt)
        if len(items) <= 2:
            return _echo_reply(prompt)
        if bad == "not_json":
            return "Here is your translation, sorry I lost the format."
        if bad == "missing_id":
            return json.dumps([{"id": it["id"], "output": "x"} for it in items[:-1]])
        if bad == "out_of_range":
            return json.dumps([{"id": it["id"], "output": "x"} for it in items] + [{"id": 99, "output": "x"}])
        if bad == "output_not_string":
            return json.dumps([{"id": it["id"], "output": 7} for it in items])
        if bad == "truncated":
            return json.dumps([{"id": it["id"], "output": "x"} for it in items])[:-5]
        raise AssertionError(bad)

    return reply


@pytest.mark.parametrize("bad", ["not_json", "missing_id", "out_of_range", "output_not_string", "truncated"])
async def test_unusable_merged_reply_falls_back_to_individual_calls(bad: str):
    pool, ups = _make_pool(reply=_bad_reply_for_merged(bad))
    batches = [_items("a1", "a2"), _items("b1"), _items("c1", "c2")]
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_content(b))) for b in batches)
        )

    for resp, items in zip(responses, batches):
        assert _reply_items(resp) == _expected(items)
    prompts = _all_prompts(ups)
    assert len(prompts) == 1 + len(batches)
    # The fallback calls carry each request's own prompt, untouched.
    sent_back = sorted(p for p in prompts if len(_last_line_items(p)) <= 2)
    assert sent_back == sorted(f"[User]\n{_content(b)}" for b in batches)


# ---- 3. One client disconnecting only ends its own request ----

def _bundle(items: list[dict], **kw) -> PromptBundle:
    return PromptBundle(prompt=f"[User]\n{_content(items, **kw)}")


def _tools() -> ToolContext:
    return ToolContext(specs=[], choice=ToolChoice())


async def _never() -> bool:
    return False


def _submit(coalescer: BatchCoalescer, pool: AccountPool, bundle: PromptBundle, disconnect_check=_never):
    return asyncio.create_task(
        coalescer.generate(
            run_generation,
            pool,
            MODEL,
            bundle,
            _tools(),
            reasoning_effort=None,
            diag={},
            req_id="",
            allowed_aliases=SCOPE,
            disconnect_check=disconnect_check,
        )
    )


async def test_disconnect_while_waiting_in_window_drops_only_that_request():
    pool, ups = _make_pool(coalesce_ms=300.0)
    coalescer = BatchCoalescer()
    gone = {"flag": False}

    async def b_gone() -> bool:
        return gone["flag"]

    a, b, c = _items("a1"), _items("b1", "b2"), _items("c1")
    ta = _submit(coalescer, pool, _bundle(a))
    tb = _submit(coalescer, pool, _bundle(b), b_gone)
    tc = _submit(coalescer, pool, _bundle(c))
    await asyncio.sleep(0.05)
    gone["flag"] = True

    with pytest.raises(ClientDisconnectedError):
        await tb
    assert json.loads((await ta).text) == _expected(a)
    assert json.loads((await tc).text) == _expected(c)
    assert _upstream_calls(ups) == 1
    assert [it["input"] for it in _last_line_items(_all_prompts(ups)[0])] == ["a1", "c1"]


async def test_disconnect_during_merged_generation_returns_499_only_for_that_client(monkeypatch):
    pool, ups = _make_pool(coalesce_ms=80.0, work_s=0.6)
    gone: set[str] = set()

    async def fake_is_disconnected(self) -> bool:
        return self.headers.get("x-test-client", "") in gone

    monkeypatch.setattr("starlette.requests.Request.is_disconnected", fake_is_disconnected)
    batches = {"A": _items("a1"), "B": _items("b1"), "C": _items("c1", "c2")}
    async with _http(pool) as http:
        tasks = {
            name: asyncio.create_task(
                http.post(SCOPED_URL, headers={**HEADERS, "x-test-client": name}, json=_body(_content(items)))
            )
            for name, items in batches.items()
        }
        await asyncio.sleep(0.25)  # the window has closed and the merged call is in flight
        assert _upstream_calls(ups) == 1
        gone.add("B")
        t0 = time.monotonic()
        rb = await tasks["B"]
        b_wait = time.monotonic() - t0
        ra, rc = await tasks["A"], await tasks["C"]

    assert rb.status_code == 499
    assert b_wait < 0.5  # B leaves without waiting for the merged reply
    assert _reply_items(ra) == _expected(batches["A"])
    assert _reply_items(rc) == _expected(batches["C"])
    assert _upstream_calls(ups) == 1


# ---- 4. Size limits dispatch early ----

async def test_max_items_dispatches_before_the_window_ends():
    pool, ups = _make_pool(coalesce_ms=3000.0, batch_coalesce_max_items=4)
    batches = [_items("a1", "a2"), _items("b1", "b2")]
    t0 = time.monotonic()
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_content(b))) for b in batches)
        )
    assert time.monotonic() - t0 < 1.5
    for resp, items in zip(responses, batches):
        assert _reply_items(resp) == _expected(items)
    assert _upstream_calls(ups) == 1


async def test_max_chars_dispatches_before_the_window_ends():
    pool, ups = _make_pool(coalesce_ms=1000.0, batch_coalesce_max_chars=900)
    first, second = _items("x" * 300), _items("y" * 300)
    t0 = time.monotonic()
    async with _http(pool) as http:
        t_first = asyncio.create_task(http.post(SCOPED_URL, headers=HEADERS, json=_body(_content(first))))
        await asyncio.sleep(0.05)
        t_second = asyncio.create_task(http.post(SCOPED_URL, headers=HEADERS, json=_body(_content(second))))
        r_first = await t_first
        first_s = time.monotonic() - t0
        r_second = await t_second
    # Merging both would exceed 900 characters: the waiting one leaves at once, the newcomer opens a new window.
    assert first_s < 0.5
    assert _reply_items(r_first) == _expected(first)
    assert _reply_items(r_second) == _expected(second)
    assert sorted(_all_prompts(ups)) == sorted([f"[User]\n{_content(first)}", f"[User]\n{_content(second)}"])


# ---- 5. Prompt prefixes must share at least 80% of their lines ----

async def test_prefixes_differing_in_one_title_line_are_merged_keeping_shared_lines():
    pool, ups = _make_pool()
    a = _content(_items("a1"), title="Section: Introduction")
    b = _content(_items("b1"), title="Section: Results")
    async with _http(pool) as http:
        ra, rb = await asyncio.gather(
            http.post(SCOPED_URL, headers=HEADERS, json=_body(a)),
            http.post(SCOPED_URL, headers=HEADERS, json=_body(b)),
        )
    assert _reply_items(ra) == _expected(_items("a1"))
    assert _reply_items(rb) == _expected(_items("b1"))
    prompts = _all_prompts(ups)
    assert len(prompts) == 1
    assert all(rule in prompts[0] for rule in SHARED_RULES)


async def test_prefixes_sharing_under_80_percent_are_not_merged():
    pool, ups = _make_pool()
    a = _content(_items("a1"), rules=["Translate to French.", "Keep it short."], title="Doc A")
    b = _content(_items("b1"), rules=["Summarize the item.", "Use bullet points."], title="Doc B")
    async with _http(pool) as http:
        ra, rb = await asyncio.gather(
            http.post(SCOPED_URL, headers=HEADERS, json=_body(a)),
            http.post(SCOPED_URL, headers=HEADERS, json=_body(b)),
        )
    assert _reply_items(ra) == _expected(_items("a1"))
    assert _reply_items(rb) == _expected(_items("b1"))
    assert sorted(_all_prompts(ups)) == sorted([f"[User]\n{a}", f"[User]\n{b}"])


# ---- 6. Disabled coalescing and requests that always pass through ----

async def test_window_of_zero_or_less_disables_coalescing():
    pool, ups = _make_pool(coalesce_ms=0.0)
    batches = [_items("a1"), _items("b1")]
    t0 = time.monotonic()
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_content(b))) for b in batches)
        )
    assert time.monotonic() - t0 < 0.5
    for resp, items in zip(responses, batches):
        assert _reply_items(resp) == _expected(items)
    assert sorted(_all_prompts(ups)) == sorted(f"[User]\n{_content(b)}" for b in batches)


_TOOL = {
    "type": "function",
    "function": {"name": "lookup", "description": "Look up a term.", "parameters": {"type": "object", "properties": {}}},
}
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"png-payload"
_IMAGE_PART = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(_PNG).decode("ascii")}}


@pytest.mark.parametrize("variant", ["default_route", "stream", "tools", "image", "not_an_id_array"])
async def test_requests_outside_the_coalescing_boundary_pass_through(variant: str):
    pool, ups = _make_pool(coalesce_ms=300.0, reserved_accounts=())
    url = "/v1/chat/completions" if variant == "default_route" else SCOPED_URL
    bodies = []
    for name in ("a1", "b1"):
        items = _items(name)
        if variant == "not_an_id_array":
            items = [{"key": name, "input": name}]
        body = _body(_content(items), stream=(variant == "stream"))
        if variant == "tools":
            body["tools"] = [_TOOL]
        if variant == "image":
            body["messages"][0]["content"] = [{"type": "text", "text": _content(items)}, _IMAGE_PART]
        bodies.append(body)

    t0 = time.monotonic()
    async with _http(pool) as http:
        responses = await asyncio.gather(*(http.post(url, headers=HEADERS, json=b) for b in bodies))
    elapsed = time.monotonic() - t0

    for resp in responses:
        assert resp.status_code == 200, resp.text
    # Two separate upstream generations, no coalescing window wait.
    assert _upstream_calls(ups) == 2
    assert elapsed < 0.3


# ---- 7. Parsing helpers ----

def test_parse_trailing_array_accepts_only_id_input_object_arrays():
    parsed = parse_trailing_array('Rules\n[{"id": 0, "input": "a", "extra": 1}, {"id": 3, "input": "b"}]\n')
    assert parsed is not None
    assert parsed.prefix == "Rules\n"
    assert parsed.items == [{"id": 0, "input": "a", "extra": 1}, {"id": 3, "input": "b"}]

    for prompt in (
        "no array here",
        "[]",
        'Rules\n[{"id": 0, "input": "a"}] trailing words',
        'Rules\n[{"id": "0", "input": "a"}]',
        'Rules\n[{"id": true, "input": "a"}]',
        'Rules\n[{"id": 0, "input": 5}]',
        'Rules\n[{"id": 0}]',
        'Rules\n[{"id": 0, "input": "a"}, {"id": 0, "input": "b"}]',
        'Rules\n[{"id": 0, "input": "a"}, 3]',
    ):
        assert parse_trailing_array(prompt) is None, prompt


def test_split_coalesced_output_restores_local_ids_and_rejects_bad_replies():
    owners = [(0, 4), (0, 5), (1, 0)]
    reply = '```json\n[{"id": 2, "output": "c"}, {"id": 0, "output": "a", "note": "n"}, {"id": 1, "output": "b"}]\n```'
    parts = split_coalesced_output(reply, owners, 2)
    assert [json.loads(p) for p in parts] == [
        [{"id": 4, "output": "a", "note": "n"}, {"id": 5, "output": "b"}],
        [{"id": 0, "output": "c"}],
    ]
    assert split_coalesced_output('[{"id": 0, "output": "a"}, {"id": 1, "output": "b"}]', owners, 2) is None
    assert split_coalesced_output('[{"id": 0, "output": "a"}, {"id": 1, "output": "b"}, {"id": 3, "output": "d"}]', owners, 2) is None
    assert split_coalesced_output("plain text", owners, 2) is None


# ---- 8. Single-text requests sharing an instruction header ----

PASSAGE_LINE = "Rewrite the following passage:"
HEADER_LINES = [
    "You are a careful assistant that rewrites short passages for a reference manual.",
    "Keep numbers, units, names and code identifiers exactly as written.",
    "Do not add commentary, notes, headings or explanations of any kind.",
    "Preserve the line breaks that appear inside the passage.",
    "Use a neutral, formal register throughout.",
    "Glossary: ",
    "Style notes: none",
    "Audience: engineers",
    PASSAGE_LINE,
]
CANNED_SEEM = "I seem to be encountering an error. Can I try something else for you?"


def _text_content(body: str, *, header: list[str] | None = None) -> str:
    return "\n".join(HEADER_LINES if header is None else header) + "\n" + body


def _merged_items(prompt: str) -> list[dict] | None:
    line = next((ln for ln in prompt.splitlines() if ln.startswith('[{"id"')), None)
    return json.loads(line) if line is not None else None


def _mixed_reply(prompt: str) -> str:
    last = prompt.rsplit("\n", 1)[-1]
    if last.startswith("["):
        return _echo_reply(prompt)
    items = _merged_items(prompt)
    if items is not None:
        return json.dumps([{"id": it["id"], "output": f" R:{it['input']} "} for it in items], ensure_ascii=False)
    return "R:" + prompt.split(PASSAGE_LINE + "\n", 1)[1]


def _text_of(resp: httpx.Response) -> str:
    assert resp.status_code == 200, (resp.status_code, resp.text)
    return resp.json()["choices"][0]["message"]["content"]


def _shape(resp: httpx.Response) -> tuple:
    payload = resp.json()
    choice = payload["choices"][0]
    return (
        sorted(payload),
        sorted(choice),
        sorted(choice["message"]),
        choice["finish_reason"],
        payload["object"],
        sorted(payload["usage"]),
    )


async def test_single_text_requests_sharing_a_header_merge_and_return_plain_text():
    pool, ups = _make_pool(reply=_mixed_reply)
    bodies = ["The pump runs at 1200 rpm.", "Close valve V-2 before service.", "Torque is 35 N·m."]
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_text_content(b))) for b in bodies)
        )
        solo = await http.post(SCOPED_URL, headers=HEADERS, json=_body(_text_content("Only one.")))

    assert [_text_of(r) for r in responses] == [f"R:{b}" for b in bodies]
    assert _text_of(solo) == "R:Only one."
    assert all(_shape(r) == _shape(solo) for r in responses)
    prompts = _all_prompts(ups)
    assert len(prompts) == 2
    merged = _merged_items(prompts[0])
    assert [it["id"] for it in merged] == [0, 1, 2]
    assert [it["input"] for it in merged] == bodies
    assert prompts[0].count(HEADER_LINES[0]) == 1  # the shared header is sent once
    assert prompts[1] == f"[User]\n{_text_content('Only one.')}"  # the lone request went out unchanged


async def test_single_text_lines_outside_the_shared_header_are_kept_per_item():
    pool, ups = _make_pool(reply=_mixed_reply)
    students = [ln if ln != "Audience: engineers" else "Audience: students" for ln in HEADER_LINES]
    requests = [
        (_text_content("Plain body one."), "R:Plain body one."),
        (_text_content("Plain body two.", header=students), "R:Plain body two."),
        (_text_content("Results:\nAll checks passed."), "R:Results:\nAll checks passed."),
    ]
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(c)) for c, _ in requests)
        )

    assert [_text_of(r) for r in responses] == [want for _, want in requests]
    prompts = _all_prompts(ups)
    assert len(prompts) == 1
    merged = _merged_items(prompts[0])
    shared_header = prompts[0].split('[{"id"', 1)[0]
    # The audience line differs between requests: each request keeps its own copy, the shared header has none.
    assert [it.get("context") for it in merged] == ["Audience: engineers", "Audience: students", "Audience: engineers"]
    assert "Audience:" not in shared_header
    assert all(line in shared_header for line in HEADER_LINES if not line.startswith("Audience:"))
    # A passage line ending with ':' stays in the passage.
    assert merged[2]["input"] == "Results:\nAll checks passed."


async def test_single_text_headers_sharing_under_80_percent_are_not_merged():
    pool, ups = _make_pool(reply=_mixed_reply)
    other = [f"Unrelated instruction number {i} for a different task entirely." for i in range(6)] + [PASSAGE_LINE]
    a, b = _text_content("Body A."), _text_content("Body B.", header=other)
    async with _http(pool) as http:
        ra, rb = await asyncio.gather(
            http.post(SCOPED_URL, headers=HEADERS, json=_body(a)),
            http.post(SCOPED_URL, headers=HEADERS, json=_body(b)),
        )
    assert (_text_of(ra), _text_of(rb)) == ("R:Body A.", "R:Body B.")
    assert sorted(_all_prompts(ups)) == sorted([f"[User]\n{a}", f"[User]\n{b}"])


async def test_short_header_or_plain_request_passes_through_without_waiting():
    pool, ups = _make_pool(coalesce_ms=400.0, reply=lambda prompt: "pong")
    short = "Rewrite the following passage:\nTiny body."
    t0 = time.monotonic()
    async with _http(pool) as http:
        responses = await asyncio.gather(
            http.post(SCOPED_URL, headers=HEADERS, json=_body(short)),
            http.post(SCOPED_URL, headers=HEADERS, json=_body(short)),
            http.post(SCOPED_URL, headers=HEADERS, json=_body("Hello")),
        )
    assert time.monotonic() - t0 < 0.3
    assert [_text_of(r) for r in responses] == ["pong"] * 3
    assert sorted(_all_prompts(ups)) == sorted([f"[User]\n{short}", f"[User]\n{short}", "[User]\nHello"])


def _text_bad_reply(bad: str):
    def reply(prompt: str) -> str:
        items = _merged_items(prompt)
        if items is None:
            return _mixed_reply(prompt)
        good = [{"id": it["id"], "output": f"R:{it['input']}"} for it in items]
        if bad == "not_json":
            return "R:" + " / ".join(it["input"] for it in items)
        if bad == "missing_id":
            return json.dumps(good[:-1])
        if bad == "duplicate_id":
            return json.dumps(good[:-1] + [dict(good[0])])
        if bad == "empty_output":
            return json.dumps(good[:-1] + [{"id": good[-1]["id"], "output": "  "}])
        if bad == "error_card":
            return CANNED_SEEM
        if bad == "error_card_output":
            return json.dumps(good[:-1] + [{"id": good[-1]["id"], "output": CANNED_SEEM}])
        raise AssertionError(bad)

    return reply


@pytest.mark.parametrize(
    "bad", ["not_json", "missing_id", "duplicate_id", "empty_output", "error_card", "error_card_output"]
)
async def test_unusable_merged_single_text_reply_falls_back_per_request(bad: str):
    pool, ups = _make_pool(reply=_text_bad_reply(bad))
    bodies = ["First body.", "Second body.", "Third body."]
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_text_content(b))) for b in bodies)
        )

    assert [_text_of(r) for r in responses] == [f"R:{b}" for b in bodies]
    individual = [p for p in _all_prompts(ups) if _merged_items(p) is None]
    assert sorted(individual) == sorted(f"[User]\n{_text_content(b)}" for b in bodies)


async def test_error_card_that_persists_per_request_ends_in_429_not_200():
    pool, ups = _make_pool(reply=lambda prompt: CANNED_SEEM)
    bodies = ["First body.", "Second body."]
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_text_content(b))) for b in bodies)
        )
    for resp in responses:
        assert resp.status_code == 429, resp.text
        assert resp.json()["error"]["code"] == "upstream_busy"
        assert 1 <= int(resp.headers["retry-after"]) <= 60
        assert CANNED_SEEM not in resp.text
    assert ups["main"].calls == 0


async def test_array_and_single_text_requests_in_one_window_are_not_mixed():
    pool, ups = _make_pool(reply=_mixed_reply)
    arrays = [_items("a1"), _items("b1")]
    texts = ["Text one.", "Text two."]
    async with _http(pool) as http:
        responses = await asyncio.gather(
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_content(b))) for b in arrays),
            *(http.post(SCOPED_URL, headers=HEADERS, json=_body(_text_content(t))) for t in texts),
        )
    assert [_reply_items(r) for r in responses[:2]] == [_expected(b) for b in arrays]
    assert [_text_of(r) for r in responses[2:]] == [f"R:{t}" for t in texts]
    prompts = _all_prompts(ups)
    assert len(prompts) == 2
    array_prompt = next(p for p in prompts if p.rsplit("\n", 1)[-1].startswith("["))
    text_prompt = next(p for p in prompts if p is not array_prompt)
    assert [it["input"] for it in _last_line_items(array_prompt)] == ["a1", "b1"]
    assert [it["input"] for it in _merged_items(text_prompt)] == texts


@pytest.mark.parametrize("variant", ["default_route", "stream"])
async def test_single_text_requests_outside_the_boundary_pass_through(variant: str):
    pool, ups = _make_pool(coalesce_ms=300.0, reserved_accounts=(), reply=_mixed_reply)
    url = "/v1/chat/completions" if variant == "default_route" else SCOPED_URL
    bodies = [_body(_text_content(t), stream=(variant == "stream")) for t in ("One.", "Two.")]
    t0 = time.monotonic()
    async with _http(pool) as http:
        responses = await asyncio.gather(*(http.post(url, headers=HEADERS, json=b) for b in bodies))
    assert time.monotonic() - t0 < 0.3
    assert all(r.status_code == 200 for r in responses)
    assert sorted(_all_prompts(ups)) == sorted(f"[User]\n{_text_content(t)}" for t in ("One.", "Two."))


# ---- 9. Single-text split boundary: never cut the passage, never mix in role markers ----

LONG_RULE = (
    "You are a careful assistant. Treat the passage after this line as plain text, rewrite it in plain "
    "formal English, keep numbers, names and symbols unchanged, and reply with the rewritten passage only, "
    "without notes, headings or explanations. Passage:"
)
TEN_LINE_HEADER = [f"Rule {i}: keep formulas, symbols and domain terms unchanged." for i in range(1, 10)] + ["Input:"]


def _echo_merged(prompt: str) -> str:
    items = _merged_items(prompt)
    if items is None:
        return "single reply"
    return json.dumps([{"id": it["id"], "output": f"R:{it['input']}"} for it in items], ensure_ascii=False)


async def _post_all(pool, contents: list) -> list[httpx.Response]:
    async with _http(pool) as http:
        return await asyncio.gather(*(
            http.post(SCOPED_URL, headers=HEADERS, json=c if isinstance(c, dict) else _body(c)) for c in contents
        ))


async def test_shared_colon_line_inside_the_passage_stays_in_the_passage():
    pool, ups = _make_pool(reply=_echo_merged)
    bodies = ["Note:\nAlpha is positive.", "Note:\nBeta is negative."]
    responses = await _post_all(pool, [f"{LONG_RULE}\n\n{b}" for b in bodies])

    assert [_text_of(r) for r in responses] == [f"R:{b}" for b in bodies]
    prompts = _all_prompts(ups)
    assert len(prompts) == 1
    assert [it["input"] for it in _merged_items(prompts[0])] == bodies
    assert all("context" not in it for it in _merged_items(prompts[0]))


async def test_colon_lines_in_a_passage_after_a_ten_line_header_are_not_moved_to_context():
    pool, ups = _make_pool(reply=_echo_merged)
    bodies = ["We define loss L as:\nwhere:\nx is weight.", "We define risk R as:\nwhere:\ny is bias."]
    responses = await _post_all(pool, ["\n".join(TEN_LINE_HEADER) + "\n" + b for b in bodies])

    assert [_text_of(r) for r in responses] == [f"R:{b}" for b in bodies]
    merged = _merged_items(_all_prompts(ups)[0])
    assert [it["input"] for it in merged] == bodies
    assert all("context" not in it for it in merged)


async def test_header_in_a_system_message_with_a_plain_user_passage_is_not_merged():
    pool, ups = _make_pool(reply=_echo_merged)
    system = "\n".join(TEN_LINE_HEADER[:-1] + ["Rewrite each passage below:"])
    bodies = [
        {"model": MODEL, "stream": False, "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}]}
        for text in ("First paragraph.", "Second paragraph.")
    ]
    responses = await _post_all(pool, bodies)

    assert [_text_of(r) for r in responses] == ["single reply", "single reply"]
    prompts = _all_prompts(ups)
    assert len(prompts) == 2
    assert all(_merged_items(p) is None for p in prompts)


def test_parse_single_text_anchors_on_the_first_instruction_line_of_the_last_user_message():
    from app.coalesce import parse_single_text

    parsed = parse_single_text(f"[User]\n{LONG_RULE}\n\nNote:\nAlpha.")
    assert parsed is not None
    assert parsed.lines[parsed.header_end - 1] == LONG_RULE
    # An empty-value line ("Label: ") is not an instruction line.
    head = "\n".join(HEADER_LINES)
    parsed = parse_single_text(f"[User]\n{head}\nBody text.")
    assert parsed.lines[parsed.header_end - 1] == PASSAGE_LINE
    # The instruction line must be inside the last user message.
    assert parse_single_text(f"[Workspace Context]\n{head}\n\n[User]\nBody text.") is None
    assert parse_single_text(f"[User]\n{head}\nBody.\n\n[Assistant]\nDone.\n\n[User]\nAnother body.") is None


# ---- 10. Array prompts: differing lines travel with their own items; empty outputs fall back ----

async def test_array_prompts_differing_in_a_key_instruction_keep_it_per_item():
    pool, ups = _make_pool()
    rules = SHARED_RULES[:8]
    a = _content(_items("a1", "a2"), rules=rules, title="Target language: French")
    b = _content(_items("b1"), rules=rules, title="Target language: German")
    responses = await _post_all(pool, [a, b])

    assert _reply_items(responses[0]) == _expected(_items("a1", "a2"))
    assert _reply_items(responses[1]) == _expected(_items("b1"))
    prompts = _all_prompts(ups)
    assert len(prompts) == 1
    merged = _last_line_items(prompts[0])
    assert [it.get("context") for it in merged] == ["Target language: French"] * 2 + ["Target language: German"]
    assert all(rule in prompts[0] for rule in rules)


async def test_array_empty_output_for_a_non_empty_input_falls_back():
    def reply(prompt: str) -> str:
        items = _last_line_items(prompt)
        if len(items) <= 1:
            return _echo_reply(prompt)
        return json.dumps([{"id": it["id"], "output": "" if it["id"] == 1 else "x"} for it in items])

    pool, ups = _make_pool(reply=reply)
    batches = [_items("a1"), _items("b1")]
    responses = await _post_all(pool, [_content(b) for b in batches])
    for resp, items in zip(responses, batches):
        assert _reply_items(resp) == _expected(items)
    assert len(_all_prompts(ups)) == 3


# ---- 11. Exact anchor line for single-text requests (GPOOL_BATCH_TEXT_ANCHOR) ----

ANCHOR = "Now rewrite the following text:"
OUTER_WRAPPER = [
    "You are a helpful text assistant working inside a document tool.",
    "",
    "Follow the task description below exactly, keep the formatting of the text, and reply with the result "
    "only, without any preface, notes or explanations about what was changed or why it was changed. Input:",
    "",
]


def _nested(body: str, hint: str = "Section hint: methods") -> str:
    inner = [
        "Rule A: keep numbers, units and dates unchanged.",
        "Rule B: keep formulas, symbols and code identifiers unchanged.",
        "Rule C: keep proper names in their original spelling.",
        hint,
        "Reply with the rewritten text only.",
        ANCHOR,
    ]
    return "\n".join(OUTER_WRAPPER + inner) + "\n\n" + body


async def test_anchor_line_splits_nested_prompts_and_sends_inner_rules_once():
    pool, ups = _make_pool(reply=_echo_merged, batch_text_anchor=ANCHOR)
    requests = [("First body text.", "Section hint: methods"), ("Second body text.", "Section hint: results")]
    responses = await _post_all(pool, [_nested(b, h) for b, h in requests])

    assert [_text_of(r) for r in responses] == [f"R:{b}" for b, _ in requests]
    prompts = _all_prompts(ups)
    assert len(prompts) == 1
    assert prompts[0].count("Rule A: keep numbers") == 1
    merged = _merged_items(prompts[0])
    assert [it["input"] for it in merged] == [b for b, _ in requests]
    assert [it.get("context") for it in merged] == [h for _, h in requests]


async def test_anchor_mode_merges_a_long_single_paragraph_body():
    pool, ups = _make_pool(reply=_echo_merged, batch_text_anchor=ANCHOR)
    bodies = ["Alpha " * 250, "Beta " * 250]
    responses = await _post_all(pool, [_nested(b.strip()) for b in bodies])
    assert [_text_of(r) for r in responses] == [f"R:{b.strip()}" for b in bodies]
    assert len(_all_prompts(ups)) == 1


async def test_anchor_mode_keeps_colon_lines_and_repeated_anchor_in_the_passage():
    pool, ups = _make_pool(reply=_echo_merged, batch_text_anchor=ANCHOR)
    bodies = ["Note:\nAlpha is positive.", f"We define loss L as:\nwhere:\n{ANCHOR}\nx is weight."]
    responses = await _post_all(pool, [_nested(b) for b in bodies])
    assert [_text_of(r) for r in responses] == [f"R:{b}" for b in bodies]
    merged = _merged_items(_all_prompts(ups)[0])
    assert [it["input"] for it in merged] == bodies
    assert all(it.get("context") == "Section hint: methods" or "context" not in it for it in merged)
    assert all(ANCHOR not in (it.get("context") or "") for it in merged)


async def test_anchor_mode_passes_through_when_the_anchor_is_missing_or_outside_the_user_message():
    pool, ups = _make_pool(reply=_echo_merged, batch_text_anchor=ANCHOR, coalesce_ms=300.0)
    system = "\n".join(OUTER_WRAPPER + ["Rule A: keep numbers unchanged.", ANCHOR])
    contents = [
        _text_content("Heuristic body one."),  # would merge without an anchor
        _text_content("Heuristic body two."),
        {"model": MODEL, "stream": False, "messages": [
            {"role": "system", "content": system}, {"role": "user", "content": "Plain passage one."}]},
        {"model": MODEL, "stream": False, "messages": [
            {"role": "system", "content": system}, {"role": "user", "content": "Plain passage two."}]},
    ]
    t0 = time.monotonic()
    responses = await _post_all(pool, contents)
    assert time.monotonic() - t0 < 0.3  # not held in a window
    assert [_text_of(r) for r in responses] == ["single reply"] * 4
    prompts = _all_prompts(ups)
    assert len(prompts) == 4
    assert all(_merged_items(p) is None for p in prompts)


def test_parse_single_text_with_anchor_uses_the_first_exact_anchor_line():
    from app.coalesce import parse_single_text

    prompt = "[User]\n" + _nested(f"Body start.\n{ANCHOR}   \nBody end.")
    parsed = parse_single_text(prompt, anchor=ANCHOR + "  ")
    assert parsed is not None
    assert parsed.lines[parsed.header_end - 1] == ANCHOR
    assert "\n".join(parsed.lines[parsed.header_end:]).strip() == f"Body start.\n{ANCHOR}   \nBody end."
    assert parse_single_text("[User]\n" + _text_content("x"), anchor=ANCHOR) is None


@pytest.mark.parametrize(("anchor", "expected"), [("", False), (ANCHOR, True)])
async def test_status_reports_only_whether_an_anchor_is_set(anchor, expected):
    pool, _ = _make_pool(batch_text_anchor=anchor)
    async with _http(pool) as http:
        resp = await http.get("/v1/status", headers=HEADERS)
    assert resp.json()["batch_text_anchor_set"] is expected
    assert ANCHOR not in resp.text


def test_text_anchor_env_is_read_without_trailing_blanks(monkeypatch):
    from gemini_webapi.constants import COOKIE_1PSID, COOKIE_1PSIDTS

    from app.__main__ import _build_pool_from_payload

    monkeypatch.setenv("GPOOL_BATCH_TEXT_ANCHOR", ANCHOR + "  ")
    payload = {"accounts": [{"alias": "main", "cookie": json.dumps({COOKIE_1PSID: "p", COOKIE_1PSIDTS: "t"})}]}
    pool, _ = _build_pool_from_payload(48963, payload)
    assert pool.batch_text_anchor == ANCHOR
    monkeypatch.delenv("GPOOL_BATCH_TEXT_ANCHOR")
    assert _build_pool_from_payload(48963, payload)[0].batch_text_anchor == ""
