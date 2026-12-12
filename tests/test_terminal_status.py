"""Display-only pool status and request history regressions."""

from types import SimpleNamespace

from app.pool import AccountPool
from app.tui import DashboardTUI, Palette, UIState, _ANSI_RE, render_frame


def frame(tab=3, width=84, height=24, state=None, **snap):
    ui = state or UIState(active_tab=tab)
    return _ANSI_RE.sub("", render_frame(snap, width, height, ui=ui, pal=Palette(truecolor=False)))


def dashboard():
    return DashboardTUI(AccountPool(port=48963), SimpleNamespace(should_exit=False))


def test_history_scope():
    rows = [dict(method=m, status_code=c) for m, c in [("POST", 200), ("SYS", 200), ("FAIL", 503)]]
    text = frame(status="DEGRADED", recent_logs=rows)
    assert "DEGRADED" in text and "缓存POST成功 1/1" in text
    assert "缓存POST暂无" in frame()


def test_metrics_once():
    text = frame(1, 148, 40, recent_logs=[dict(time="10:22:33")] * 30)
    for label in ("RUNNING", "RPM", "P95"):
        assert text.count(label) == 1
    assert text.count("10:22:33") > 10 and "退出" in text


def test_log_capacity():
    text = frame(3, 148, 40, recent_logs=[dict(time="10:00:00")] * 40)
    assert text.count("10:00:00") >= 30 and "[3]" in text
    assert "Gemini Web Pool" in frame(1, 148, 40)


def test_phases():
    live = [dict(time="11:23:45", phase=p, account="A") for p in ("queue", "ttft", "ttft", "output")]
    text = frame(in_flight=live)
    assert "排队1 等首字2 输出1" in text and "待分配" in text
    assert "排队0" not in frame()


def test_scope():
    a = dict(alias="A", reserved=True)
    assert "保留A" in frame(2, accounts=[a, dict(alias="B")])
    text = frame(2, accounts=[a])
    assert "回退A" in text and "回退默认池" in text


def test_model_cooldown():
    a = dict(alias="B", status="ACTIVE", model_cooldowns={"private": 8})
    text = frame(2, accounts=[a])
    assert "模型冷却×1" in text and "private" not in text
    assert "需续期" in frame(2, accounts=[dict(a, needs_renew=True)])


def test_unknown_quota():
    a = dict(alias="A", quota=dict(fallback=[dict(total=0, remaining=0)]))
    assert "额度未知" in frame(1, accounts=[a])
    assert "未同步" in frame(2, accounts=[a])
    a["quota"]["updated_at"] = "09:00:00"
    assert "缓存时间 09:00:00" in frame(2, accounts=[a])


def test_anchor():
    rows = [dict(time="11:10:00") for _ in range(40)]
    ui = UIState(active_tab=3, log_scroll=3)
    frame(state=ui, recent_logs=rows)
    rows.extend(dict(time="11:10:00") for _ in range(10))
    frame(state=ui, recent_logs=rows[-40:])
    assert ui.log_scroll == 13 and ui.anchor is rows[36]
    assert "超出缓存" in frame(state=ui, recent_logs=[dict(time="11:10:00") for _ in range(40)])
    ui.log_scroll = 0
    assert "超出缓存" not in frame(state=ui, recent_logs=rows[-40:])


def test_503():
    for code, label in [("gateway_queue_full", "本机队满"), ("gateway_queue_timeout", "排队超时"),
                        ("upstream_overloaded", "上游过载"), ("other", "other")]:
        text = frame(recent_logs=[dict(status_code=503, status=code)])
        assert "503 ERR" in text and label in text and "需续期" not in text


def test_disconnect():
    row = dict(status_code=499, status="client_disconnected", image="SECRET", filename="SECRET", url="SECRET")
    text = frame(recent_logs=[row])
    assert "客户端断开" in text and "SECRET" not in text
    assert "客户端断开" not in frame(recent_logs=[dict(row, status="other")])


def test_all_failures_and_empty_cache():
    text = frame(1, recent_logs=[dict(method="POST", status_code=503)] * 4,
                 total_requests=4, error_rate=100, success_rate=0)
    assert "缓存POST成功 0/4" in text and "成功 100" not in text
    assert "缓存POST暂无" in frame(1, total_requests=40)


def test_missing_percentile_and_zero_token_rate():
    text = frame(1, rpm=48, total_accounts=4, tokens_per_sec=0, avg_latency_s=7)
    assert "P95:-" in text and "RPM:48" in text
    assert "吞吐:" not in text and "~0 tkn/s" in text


def test_reserved_pointer_and_renew_priority():
    rows = [dict(alias="A", status="ACTIVE", needs_renew=True, model_cooldowns={"private": 10}),
            dict(alias="B", status="COOL", cooldown_s=12, is_active=True, reserved=True,
                 model_cooldowns={"private": 5})]
    text = frame(2, accounts=rows)
    assert "> A" in text and "* 保留B" in text
    assert "需续期" in text and "COOL 12s" in text and "模型冷却" not in text


def test_crowded_queue_counts_all_requests():
    text = frame(in_flight=[dict(time="09:41:02", account="B", phase="queue")] * 23)
    assert "排队23" in text and text.count("待分配") == 17


def test_history_capacity_with_live_rows():
    live = [dict(time="10:03:00", phase=p) for p in ("queue", "ttft", "output")]
    for width, height, count in [(84, 24, 14), (104, 28, 18), (120, 35, 25), (148, 40, 30)]:
        ui = UIState(active_tab=3)
        text = frame(3, width, height, ui, in_flight=live, recent_logs=[dict(time="10:00:00")] * 40)
        assert text.count("10:00:00") == ui.last_log_page_size == count


def test_anchor_reset_on_home_clear_and_tab_change():
    app = dashboard()
    app.handle_key("3")
    for action in ("home", "tab", "clear"):
        rows = [dict(time="11:10:00") for _ in range(40)]
        app.pool.event_log.clear()
        app.pool.event_log.extend(rows)
        app.handle_key("j")
        frame(state=app.ui, recent_logs=rows)
        assert app.ui.anchor is rows[-2]
        if action == "home":
            app.handle_vk(0x24)
        elif action == "tab":
            app.handle_key("2")
            app.handle_key("3")
        else:
            app.handle_key("C")
            assert not app.pool.event_log
        assert app.ui.anchor is None and app.ui.log_scroll == 0
        assert not app.ui.anchor_lost and app.ui.anchor_offset == 0


def test_exact_error_mapping_and_no_snapshot_mutation():
    for code, status, expected in [
        (499, "client_disconnected", "客户端断开"),
        (499, "gateway_queue_full", "gateway_queue_full"),
        (503, "client_disconnected", "client_disconnected"),
        (503, "gateway_queue_timeout_extra", "gateway_queue_timeout_extra"),
        (503, "gateway_queue_full_extra", "gateway_queue_full_extra"),
        (503, "upstream_overloaded", "上游过载"),
    ]:
        row = dict(method="POST", status_code=code, status=status)
        for tab in (1, 3):
            text = frame(tab, recent_logs=[row])
            assert f"{code} ERR" in text and expected in text
            assert row["status"] == status


def test_urls_never_render_as_model_identifiers():
    url = "https://DEMO.invalid"
    row = dict(time="11:11:11", model=url)
    snap = dict(in_flight=[row], recent_logs=[row], model_distribution=[dict(name=url, pct=100)])
    for tab in (1, 3):
        for w, h in ((84, 24), (148, 40)):
            text = frame(tab, w, h, **snap)
            assert "https://" not in text and "DEMO" not in text
    assert row["model"] == url


def test_anchor_with_pool_snapshot_and_record_eviction():
    app = dashboard()
    app.handle_key("3")

    def append(count):
        for _ in range(count):
            app.pool.append_log(method="POST", account="A", path="/test", model="demo",
                                status_code=200, status_text="ok")

    def read():
        return frame(state=app.ui, **app.pool.snapshot(include_model_fields=False))

    append(40)
    for _ in range(3):
        app.handle_key("j")
    read()
    original = app.ui.anchor
    append(10)
    read()
    assert app.ui.log_scroll == 13 and app.ui.anchor is original
    append(30)
    assert "超出缓存" in read() and app.ui.log_scroll == 39
    app.handle_vk(0x24)
    assert "超出缓存" not in read() and app.ui.anchor is None
