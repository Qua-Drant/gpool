"""Offline tests for the queue / first-token / output latency breakdown in pool telemetry and the TUI."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from app import generation, openai_api, pool as pool_mod
from app.gemini_service import SessionState
from app.generation import ToolContext, stream_generation
from app.openai_api import chat_frames
from app.pool import AccountPool
from app.tools import ToolChoice
from app.translation import PromptBundle
from app.tui import MIN_COLS, Palette, UIState, _ANSI_RE, fit_ansi, render_frame, vis_width
from app.tui.views import _format_log_entry, _render_logs_box

MODEL = "gemini-4-hydrogen"


def _strip(text: str) -> str:
    return _ANSI_RE.sub("", text)


class _Clock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clk = _Clock(1000.0)
    monkeypatch.setattr(pool_mod.time, "monotonic", clk)
    return clk


def _live(pool: AccountPool) -> dict:
    items = pool.snapshot()["in_flight"]
    assert len(items) == 1
    return items[0]


def test_in_flight_phases_advance_queue_then_ttft_then_output(clock):
    pool = AccountPool()
    pool.begin_request("r1", MODEL, "main")

    clock.now = 1001.5
    live = _live(pool)
    assert live["phase"] == "queue"
    assert live["queue_s"] == pytest.approx(1.5)
    assert live["ttft_s"] is None and live["output_s"] is None
    assert live["elapsed_s"] == pytest.approx(1.5)

    pool.mark_slot_acquired("r1", "alt1")
    clock.now = 1004.0
    live = _live(pool)
    assert live["phase"] == "ttft"
    assert live["account"] == "alt1"
    assert live["queue_s"] == pytest.approx(1.5)
    assert live["ttft_s"] == pytest.approx(2.5)
    assert live["output_s"] is None

    pool.mark_first_token("r1")
    clock.now = 1007.0
    live = _live(pool)
    assert live["phase"] == "output"
    assert (live["queue_s"], live["ttft_s"], live["output_s"]) == pytest.approx((1.5, 2.5, 3.0))
    assert live["elapsed_s"] == pytest.approx(7.0)


def test_failover_reacquire_keeps_first_slot_and_first_token_time(clock):
    pool = AccountPool()
    pool.begin_request("r1", MODEL, "main")
    clock.now = 1000.4
    pool.mark_slot_acquired("r1", "main")
    clock.now = 1003.0
    pool.mark_slot_acquired("r1", "alt1")  # failover before first token: queue time stays the first wait
    clock.now = 1004.0
    pool.mark_first_token("r1")
    clock.now = 1005.0
    pool.mark_first_token("r1")
    clock.now = 1006.0
    live = _live(pool)
    assert live["account"] == "alt1"
    assert (live["queue_s"], live["ttft_s"], live["output_s"]) == pytest.approx((0.4, 3.6, 2.0))


def test_marks_ignore_unknown_or_finished_requests(clock):
    pool = AccountPool()
    pool.mark_slot_acquired("ghost", "main")
    pool.mark_first_token("ghost")
    assert pool.in_flight == {}


def test_finish_request_logs_phase_split_and_wire_chars(clock):
    pool = AccountPool()
    pool.begin_request("r1", MODEL, "main")
    clock.now = 1000.2
    pool.mark_slot_acquired("r1", "main")
    clock.now = 1003.2
    pool.mark_first_token("r1")
    clock.now = 1008.2
    pool.finish_request(
        "r1",
        account="main",
        model=MODEL,
        status_code=200,
        status_text="ok",
        ttft_s=3.2,
        total_s=8.2,
        tokens_est=500,
        wire_chars=12345,
        note="拒答重试",
    )
    entry = pool.event_log[-1]
    assert (entry["queue_s"], entry["wait_s"], entry["output_s"]) == pytest.approx((0.2, 3.0, 5.0))
    assert entry["wire_chars"] == 12345
    assert entry["total_s"] == 8.2
    assert pool.in_flight == {}


def test_finish_request_without_first_token_leaves_output_unknown(clock):
    pool = AccountPool()
    pool.begin_request("r1", MODEL, "main")
    clock.now = 1000.5
    pool.mark_slot_acquired("r1", "main")
    clock.now = 1004.5
    pool.finish_request("r1", account="main", model=MODEL, status_code=200, status_text="ok", ttft_s=4.5, total_s=4.5)
    entry = pool.event_log[-1]
    assert entry["queue_s"] == pytest.approx(0.5)
    assert entry["wait_s"] == pytest.approx(4.0)
    assert entry["output_s"] is None


# ---- TUI rendering ----

def _live_rows(width: int, inf: dict) -> list[str]:
    snap = {"in_flight": [inf], "recent_logs": [], "port": 48963}
    lines = _render_logs_box(Palette(truecolor=False), snap, UIState(active_tab=3), width, 4, scrollable=True)
    return [_strip(ln) for ln in lines]


@pytest.mark.parametrize("width", [148, 84])
def test_live_row_shows_current_phase_and_three_segments(width: int):
    inf = {
        "time": "20:00:01",
        "account": "main",
        "model": MODEL,
        "elapsed_s": 8.3,
        "phase": "output",
        "queue_s": 0.2,
        "ttft_s": 3.1,
        "output_s": 5.0,
    }
    row = _live_rows(width, inf)[1]
    assert vis_width(row) == width
    assert "输出中" in row
    assert "流式生成中" not in row
    for part in ("排0.2", "首3.1", "出5.0", "共8.3s"):
        assert part in row

    waiting = dict(inf, phase="ttft", output_s=None, elapsed_s=3.3)
    row = _live_rows(width, waiting)[1]
    assert "等首字" in row and "出-" in row


def test_live_row_without_phase_fields_falls_back_to_queue_elapsed():
    row = _live_rows(84, {"time": "20:00:01", "account": "main", "model": MODEL, "elapsed_s": 12.4})[1]
    assert "排队中" in row and "12.4s" in row


def _entry(**kw) -> dict:
    base = {
        "time": "20:00:09",
        "method": "POST",
        "path": "/v1/chat/completions",
        "account": "main",
        "model": MODEL,
        "status_code": 200,
        "status": "ok",
        "ttft_s": 3.2,
        "total_s": 8.2,
        "queue_s": 0.2,
        "wait_s": 3.0,
        "output_s": 5.0,
        "wire_chars": 12345,
        "tokens_est": 4321,
        "note": "切号成功<-alt1 拒答重试 工具额度重试",
    }
    base.update(kw)
    return base


def test_history_row_wide_shows_segments_wire_chars_and_flags():
    pal = Palette(truecolor=False)
    row = _strip(_format_log_entry(pal, _entry(), 144))
    for part in ("8.2s", "排0.2s", "首3.0s", "出5.0s", "12,345字", "~4,321 tkn", "切号成功<-alt1", "拒答重试", "工具额度重试"):
        assert part in row, part


def test_history_row_narrow_degrades_but_keeps_segments_and_flags():
    pal = Palette(truecolor=False)
    inner = MIN_COLS - 4
    plain = _strip(_format_log_entry(pal, _entry(note=""), inner))
    assert vis_width(plain) <= inner
    for part in ("8.2s", "排0.2", "首3.0", "出5.0", "12.3k字"):
        assert part in plain, part
    assert "tkn" not in plain

    # With flags, the box cut drops the prompt size first and keeps the flags.
    flagged = _strip(fit_ansi(_format_log_entry(pal, _entry(note="拒答重试"), inner), inner))
    for part in ("8.2s", "排0.2", "首3.0", "出5.0", "拒答重试"):
        assert part in flagged, part


def test_history_row_without_breakdown_keeps_old_latency_layout():
    pal = Palette(truecolor=False)
    old = {"time": "20:00:09", "method": "POST", "account": "main", "model": MODEL, "status_code": 200, "status": "ok", "total_s": 1.4, "tokens_est": 420}
    row = _strip(_format_log_entry(pal, old, 144))
    assert "1.4s" in row and "~420 tkn" in row and "排" not in row


@pytest.mark.parametrize(("cols", "rows"), [(84, 24), (148, 40)])
def test_full_frame_with_live_and_history_rows_stays_in_bounds(clock, cols: int, rows: int):
    pool = AccountPool(port=48963)
    pool.add_slot("main", "p1", "t1", {})
    pool.begin_request("done", MODEL, "main")
    clock.now = 1000.3
    pool.mark_slot_acquired("done", "main")
    clock.now = 1002.0
    pool.mark_first_token("done")
    clock.now = 1004.0
    pool.finish_request("done", account="main", model=MODEL, status_code=200, status_text="ok", ttft_s=2.0, total_s=4.0, wire_chars=2048, tokens_est=900)
    pool.begin_request("live", MODEL, "main")
    clock.now = 1004.5
    pool.mark_slot_acquired("live", "main")
    clock.now = 1006.0
    frame = _strip(render_frame(pool.snapshot(), cols, rows, ui=UIState(active_tab=3), pal=Palette(truecolor=False)))
    for line in frame.split("\r\n"):
        assert vis_width(line) <= cols
    assert "等首字" in frame
    assert "排0.3" in frame


# ---- Wiring: generation marks the slot, chat_frames marks the first token ----

class _StreamClient:
    def __init__(self) -> None:
        self.access_token = "tok-main"
        self.client = None
        self.cookies = None
        self._models = [SimpleNamespace(model_name=MODEL, is_available=True, locked=False, capacity=2)]

    def list_models(self):
        return list(self._models)

    def resolve_model(self, name: str):
        return self._models[0]

    async def generate_content_stream(self, prompt, *, model, temporary, extended_thinking):
        for text in ("hel", "hello"):
            yield SimpleNamespace(text=text, thoughts="", images=[], videos=[], media=[])

    async def close(self) -> None:
        return None


async def test_streaming_request_records_slot_then_first_token_in_order(monkeypatch):
    import httpx

    generation._CHAT_CACHE.clear()
    pool = AccountPool(fixture_port=None, port=48963)
    slot = pool.add_slot("main", "psid-main", "ts-main", {})
    client = _StreamClient()
    client.cookies = httpx.Cookies()
    slot.service.client = client
    slot.service.state = SessionState.ACTIVE
    slot.service.rotate_at = time.monotonic() + 3600.0

    calls: list[str] = []
    orig_slot, orig_first = pool.mark_slot_acquired, pool.mark_first_token
    monkeypatch.setattr(pool, "mark_slot_acquired", lambda rid, alias: (calls.append("slot"), orig_slot(rid, alias))[1])
    monkeypatch.setattr(pool, "mark_first_token", lambda rid: (calls.append("first"), orig_first(rid))[1])

    req_id = "req-stream"
    pool.begin_request(req_id, MODEL, "main")
    diag = {"ttft_s": None, "wire_chars": 11, "queue_wait_ms": 0.0, "paced_ms": 0.0}
    published = [False]
    tools = ToolContext(specs=[], choice=ToolChoice(), read_target=None)
    upstream = stream_generation(pool, MODEL, PromptBundle(prompt="FULL PROMPT"), tools, published, diag=diag, req_id=req_id)
    async for _ in chat_frames(upstream, MODEL, published, tools, diag, service=pool, req_id=req_id):
        pass
    generation._CHAT_CACHE.clear()

    assert calls[:2] == ["slot", "first"]
    assert calls.count("first") == 1
    entry = pool.event_log[-1]
    assert entry["status_code"] == 200
    assert entry["queue_s"] is not None and entry["wait_s"] is not None and entry["output_s"] is not None
    assert entry["wire_chars"] == diag["wire_chars"]


class _RecordingService:
    active_alias = "main"

    def __init__(self) -> None:
        self.firsts: list[str] = []
        self.finished: dict = {}

    def mark_first_token(self, req_id: str) -> None:
        self.firsts.append(req_id)

    def finish_request(self, req_id: str, **kw) -> None:
        self.finished = kw


async def test_chat_frames_reports_retry_flags_and_wire_chars_to_history():
    resolved = SimpleNamespace(served_name=MODEL)

    async def _upstream():
        yield (generation.GenerationResult("ok", resolved), True)

    svc = _RecordingService()
    diag = {"ttft_s": None, "wire_chars": 777, "refusal_retried": True, "tool_quota_retried": True, "failover_from": "alt1"}
    tools = ToolContext(specs=[], choice=ToolChoice("none"), read_target=None)
    async for _ in openai_api.chat_frames(_upstream(), MODEL, [False], tools, diag, service=svc, req_id="r9"):
        pass
    assert svc.firsts == ["r9"]
    assert svc.finished["wire_chars"] == 777
    note = svc.finished["note"]
    for flag in ("切号成功<-alt1", "拒答重试", "工具额度重试"):
        assert flag in note
