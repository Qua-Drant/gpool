"""Localized model names from the user status RPC still yield ASCII model ids that clients can list and call.

Google localizes some model row labels to the account's page language: a zh-CN account lists mode 1 as `氦`
(Helium) and mode 6 as `自动` (Auto), while mode 3 (`Neon`) and mode 8 (`Carbon`) stay ASCII. The gateway's
ASCII model-name boundary used to hide those localized models from `/v1/models` and reject them on
`/v1/chat/completions`. Model discovery now asks for English labels (`hl=en`) and, should Google still answer
in another language, maps known localized labels to their English names or falls back to `gemini-mode<N>`.

The retired name `gemini-4-hydrogen` (and its `-deep` variant) keeps working as an alias for the model now
serving the same mode (1), so older client configs and the image default keep resolving.

Non-target paths are pinned against the pre-change baseline: ASCII rows keep their exact names and aliases,
temporary chats keep `hdr[7]=0` / `inner[68]=1` for every mode except the field 49=40 models, and the page
language still drives the conversation (`hl` and `inner[1]` of StreamGenerate).
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import threading
from urllib.parse import parse_qs, urlsplit

from gemini_webapi.constants import GRPC, MODEL_HEADER_KEY
from gemini_webapi.types import AvailableModel
import httpx
import pytest

from app import generation
from app.gemini_service import GeminiService
from app.image_generation import default_image_model
from app.local_boundary import NAME
from app.main import create_app
from app.model_selection import resolve

HOST = "127.0.0.1:48963"
PAGE_LANGUAGE = "zh-CN"


def _row(model_id: str, label: str, display: str, mode: int) -> list:
    row = [None] * 18
    row[0] = model_id
    row[1] = label
    row[2] = ""
    row[9] = mode
    row[10] = label
    row[11] = display
    row[12] = f"{display} fixture"
    row[17] = mode
    return row


def _policy_row(model_id: str, short: str, mode: int) -> list:
    hashes = ["fakehash0000000a", "fakehash0000000b"]
    title = f"{short} model title used in the menu"
    return [model_id, short, "Subtitle text", [1, 2, 3], 2, None, hashes, False, f"{short[:4]}4p0",
            4, short, title, "Subtitle text", None, None, False, "", mode, ["icon-ref", True], title]


# Live zh-CN account shape: two localized rows, two ASCII rows (labels only; ids and hashes are synthetic).
ZH_ROWS = [
    _row("fixtureauto00006", "自动", "自动", 6),
    _row("fixturehelium001", "氦", "氦", 1),
    _row("fixtureneon00003", "Neon", "Neon", 3),
    _row("fixturecarbon008", "Carbon", "Carbon", 8),
]
ZH_IDS = ["gemini-auto", "gemini-helium", "gemini-neon", "gemini-carbon"]


def _status_body(rows: list) -> str:
    part_body = [None] * 18
    part_body[14] = 1000  # AccountStatus.AVAILABLE
    part_body[15] = rows
    part_body[16] = [8]  # PRO tier (capacity=2)
    part_body[17] = []
    return ")]}'\n\n" + json.dumps([["wrb.fr", GRPC.GET_USER_STATUS, json.dumps(part_body)]])


def _answer(reply_text: str) -> str:
    candidate = ["rc_fixture", [reply_text], None, None, None, None, None, None, [2]]
    inner = [None, ["c_fixture", "r_fixture"], None, None, [candidate]]
    payload = json.dumps([["wrb.fr", None, json.dumps(inner)]])
    return ")]}'\n\n" + f"{len(payload) + 1}\n{payload}\n"


class _Upstream:
    def __init__(self, rows: list, page_language: str | None) -> None:
        self.rows = rows
        self.page_language = page_language
        self.lock = threading.Lock()
        self.batch: list[dict] = []
        self.generate: list[dict] = []


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # pragma: no cover - quiet test logs
        return

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        up: _Upstream = self.server.upstream
        if self.path == "/app":
            lang = f',"TuX5cc":"{up.page_language}"' if up.page_language else ""
            page = (
                '<html><script>window.WIZ_global_data={"SNlM0e":"fixture_token",'
                f'"cfb2h":"fixture_bl","FdrFJe":"fixture_sid"{lang}}};</script></html>'
            )
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send(404, b"")

    def do_POST(self):
        up: _Upstream = self.server.upstream
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/_/BardChatUi/data/batchexecute":
            with up.lock:
                up.batch.append({"rpcids": query.get("rpcids", ""), "hl": query.get("hl")})
            if query.get("rpcids") == GRPC.GET_USER_STATUS:
                self._send(200, _status_body(up.rows).encode("utf-8"))
            else:
                self._send(200, b")]}'\n\n[]")
            return
        if url.path == "/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate":
            inner = json.loads(json.loads(parse_qs(raw)["f.req"][0])[1])
            header = self.headers.get(MODEL_HEADER_KEY)
            with up.lock:
                up.generate.append({"hl": query.get("hl"), "inner": inner, "hdr": json.loads(header) if header else None})
            self._send(200, _answer("Fixture answer.").encode("utf-8"))
            return
        self._send(404, b"")


def _serve(rows: list, page_language: str | None = PAGE_LANGUAGE):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.upstream = _Upstream(rows, page_language)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture()
def zh_upstream():
    server, thread = _serve(ZH_ROWS)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.fixture(autouse=True)
def _clean_generation_caches():
    generation._TOOL_CATALOG_CACHE.clear()
    yield
    generation._TOOL_CATALOG_CACHE.clear()


@pytest.fixture()
async def zh_service(zh_upstream):
    svc = GeminiService(fixture_port=zh_upstream.server_address[1], alias="fixture")
    assert await svc.authorize("fixture_psid", "fixture_ts_initial") == "active"
    try:
        yield svc
    finally:
        await svc.close()


async def _gateway(svc, port: int):
    token = secrets.token_hex(32)
    app = create_app(token=token, fixture_port=port, service=svc)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    headers = {"Host": HOST, "Authorization": f"Bearer {token}"}
    return httpx.AsyncClient(transport=transport, base_url=f"http://{HOST}"), headers


async def _chat(client, headers, model: str, *, stream: bool = False):
    return await client.post(
        "/v1/chat/completions",
        headers={**headers, "Content-Type": "application/json"},
        json={"model": model, "stream": stream, "messages": [{"role": "user", "content": "Say hello"}]},
    )


# ---------------- vendor: canonical ASCII names ----------------


def _parse(rows: list) -> list[AvailableModel]:
    body = [None] * 14 + [1000, rows, [8], []]
    return AvailableModel.parse_models_from_rpc([["wrb.fr", GRPC.GET_USER_STATUS, json.dumps(body)]])


def test_zh_cn_rows_get_ascii_canonical_names_and_keep_localized_labels():
    models = _parse(ZH_ROWS)

    assert [m.model_name for m in models] == ZH_IDS
    assert all(NAME.fullmatch(m.model_name) for m in models)
    by_name = {m.model_name: m for m in models}
    assert by_name["gemini-helium"].display_name == "氦"
    assert by_name["gemini-auto"].display_name == "自动"
    assert {"gemini-氦", "氦", "helium"} <= set(by_name["gemini-helium"].aliases)
    assert {"gemini-自动", "自动", "auto"} <= set(by_name["gemini-auto"].aliases)
    assert [m.model_number for m in models] == [6, 1, 3, 8]


@pytest.mark.parametrize(
    "label,mode,expected",
    [
        ("自動", 6, "gemini-auto"),  # zh-TW
        ("ヘリウム", 1, "gemini-helium"),  # ja
        ("헬륨", 1, "gemini-helium"),  # ko
        ("氢", 1, "gemini-hydrogen"),
        ("氖", 3, "gemini-neon"),
        ("碳", 8, "gemini-carbon"),
        ("4 氦", 1, "gemini-4-helium"),
        ("  氦  ", 1, "gemini-helium"),
    ],
)
def test_known_localized_labels_map_to_english_names(label: str, mode: int, expected: str):
    (model,) = _parse([_row("fixturemodel0001", label, label, mode)])
    assert model.model_name == expected
    assert NAME.fullmatch(model.model_name)


def test_unknown_localized_label_falls_back_to_the_mode_number():
    (model,) = _parse([_row("fixturemodel0009", "未知模型", "未知模型", 9)])
    assert model.model_name == "gemini-mode9"
    assert model.display_name == "未知模型"
    assert NAME.fullmatch(model.model_name)


def test_localized_category_with_ascii_display_prefers_the_translated_category():
    (model,) = _parse([_row("fixturemodel0001", "氦", "Gemini 4 Helium", 1)])
    assert model.model_name == "gemini-helium"


# Pre-change output of AvailableModel.from_rpc for ASCII rows (captured on the base commit before this change).
ASCII_BASELINE = {
    "policy_auto": (
        _policy_row("fakeid0000000006", "Auto", 6),
        "gemini-auto",
        ["auto", "auto model title used in the menu", "auto-model-title-used-in-the-menu", "fakeid0000000006",
         "gemini-auto", "gemini-auto-model-title-used-in-the-menu"],
    ),
    "policy_hydrogen": (
        _policy_row("fakeid0000000001", "4 Hydrogen", 1),
        "gemini-4-hydrogen",
        ["4 hydrogen", "4 hydrogen model title used in the menu", "4-hydrogen",
         "4-hydrogen-model-title-used-in-the-menu", "fakeid0000000001", "gemini-4-4-hydrogen", "gemini-4-hydrogen",
         "gemini-4-hydrogen-model-title-used-in-the-menu"],
    ),
    "policy_neon": (
        _policy_row("fakeid0000000003", "Neon", 3),
        "gemini-neon",
        ["fakeid0000000003", "gemini-neon", "gemini-neon-model-title-used-in-the-menu", "neon",
         "neon model title used in the menu", "neon-model-title-used-in-the-menu"],
    ),
    "policy_carbon": (
        _policy_row("fakeid0000000008", "Carbon", 8),
        "gemini-carbon",
        ["carbon", "carbon model title used in the menu", "carbon-model-title-used-in-the-menu", "fakeid0000000008",
         "gemini-carbon", "gemini-carbon-model-title-used-in-the-menu"],
    ),
    "row_hydrogen": (
        _row("m_hydrogen", "hydrogen", "Gemini 4 Hydrogen", 1),
        "gemini-hydrogen",
        ["gemini 4 hydrogen", "gemini-4-hydrogen", "gemini-gemini-4-hydrogen", "gemini-hydrogen", "hydrogen",
         "m_hydrogen"],
    ),
    "row_neon": (
        _row("m_neon", "neon", "Gemini 4 Neon", 3),
        "gemini-neon",
        ["gemini 4 neon", "gemini-4-neon", "gemini-gemini-4-neon", "gemini-neon", "m_neon", "neon"],
    ),
    "row_auto": (
        _row("m_auto", "auto", "Gemini Auto", 6),
        "gemini-auto",
        ["auto", "gemini auto", "gemini-auto", "gemini-gemini-auto", "m_auto"],
    ),
    "row_carbon": (
        _row("m_carbon", "carbon", "Gemini 4 Carbon", 8),
        "gemini-carbon",
        ["carbon", "gemini 4 carbon", "gemini-4-carbon", "gemini-carbon", "gemini-gemini-4-carbon", "m_carbon"],
    ),
    "display_only": (
        ["m_disp", "", "", None, None, None, None, None, None, 1, "", "Gemini Flash", "x"],
        "gemini-gemini-flash",
        ["gemini flash", "gemini-flash", "gemini-gemini-flash", "m_disp"],
    ),
    "id_only": (["m_idonly"], "gemini-m_idonly", ["gemini-m_idonly", "m_idonly"]),
}


@pytest.mark.parametrize("case", sorted(ASCII_BASELINE))
def test_ascii_rows_keep_their_pre_change_names_aliases_and_headers(case: str):
    row, name, aliases = ASCII_BASELINE[case]
    model = AvailableModel.from_rpc(row, capacity=2)
    assert model.model_name == name
    assert model.aliases == aliases
    mode = row[17] if len(row) > 17 and isinstance(row[17], int) else (row[9] if len(row) > 9 and isinstance(row[9], int) else 1)
    assert model.model_number == mode


# ---------------- vendor: discovery language ----------------


async def test_model_discovery_asks_for_english_labels_but_chat_keeps_the_page_language(zh_upstream, zh_service):
    up = zh_upstream.upstream
    status_calls = [b for b in up.batch if b["rpcids"] == GRPC.GET_USER_STATUS]
    assert status_calls and all(b["hl"] == "en" for b in status_calls)
    assert zh_service.client.language == PAGE_LANGUAGE

    async for _ in zh_service.client.generate_content_stream("hi", model="gemini-helium", temporary=True):
        pass
    sent = up.generate[-1]
    assert sent["hl"] == PAGE_LANGUAGE
    assert sent["inner"][1] == [PAGE_LANGUAGE]


async def test_status_refresh_also_asks_for_english_labels(zh_upstream, zh_service):
    up = zh_upstream.upstream
    before = len(up.batch)
    await zh_service.client._fetch_user_status()
    refresh = up.batch[before:]
    assert [b["rpcids"] for b in refresh] == [GRPC.GET_USER_STATUS]
    assert refresh[0]["hl"] == "en"


async def test_other_batch_rpcs_keep_the_page_language(zh_upstream, zh_service):
    up = zh_upstream.upstream
    before = len(up.batch)
    await zh_service.client._batch_execute([])
    assert up.batch[before]["hl"] == PAGE_LANGUAGE


async def test_page_without_language_still_defaults_to_english_everywhere():
    server, thread = _serve(ZH_ROWS, page_language=None)
    svc = GeminiService(fixture_port=server.server_address[1], alias="fixture")
    try:
        assert await svc.authorize("fixture_psid", "fixture_ts_initial") == "active"
        assert svc.client.language == "en"
        async for _ in svc.client.generate_content_stream("hi", model="gemini-neon", temporary=True):
            pass
        assert server.upstream.generate[-1]["hl"] == "en"
        assert server.upstream.generate[-1]["inner"][1] == ["en"]
    finally:
        await svc.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


# ---------------- gateway: /v1/models and /v1/chat/completions ----------------


async def test_models_endpoint_lists_every_localized_model_under_its_english_id(zh_upstream, zh_service):
    client, headers = await _gateway(zh_service, zh_upstream.server_address[1])
    async with client:
        resp = await client.get("/v1/models", headers=headers)
    assert resp.status_code == 200
    assert [item["id"] for item in resp.json()["data"]] == ZH_IDS


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "model,mode",
    [("gemini-helium", 1), ("gemini-auto", 6), ("gemini-4-helium", 1), ("auto", 6)],
)
async def test_chat_reaches_localized_models_with_unchanged_temporary_flags(zh_upstream, zh_service, model, mode, stream):
    up = zh_upstream.upstream
    client, headers = await _gateway(zh_service, zh_upstream.server_address[1])
    async with client:
        resp = await _chat(client, headers, model, stream=stream)
        body = resp.text
    assert resp.status_code == 200, body
    assert "Fixture answer." in body
    sent = up.generate[-1]
    inner, hdr = sent["inner"], sent["hdr"]
    assert inner[79] == mode
    assert inner[45] == 1  # temporary chat
    assert inner[49] is None  # no field 49=40 for modes 1 and 6
    assert inner[68] == 1  # temporary memory flag stays default
    assert hdr[7] == 0  # model header temporary flag stays default
    assert hdr[14] == mode
    if not stream:
        served = {"gemini-helium": "gemini-helium", "gemini-4-helium": "gemini-helium", "gemini-auto": "gemini-auto",
                  "auto": "gemini-auto"}[model]
        assert resp.json()["model"] == served


@pytest.mark.parametrize("model,mode", [("gemini-neon", 3), ("gemini-carbon", 8)])
async def test_field_49_models_keep_their_isolated_temporary_flags(zh_upstream, zh_service, model, mode):
    up = zh_upstream.upstream
    client, headers = await _gateway(zh_service, zh_upstream.server_address[1])
    async with client:
        resp = await _chat(client, headers, model)
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"] == model
    inner, hdr = up.generate[-1]["inner"], up.generate[-1]["hdr"]
    assert inner[79] == mode
    assert inner[45] == 1
    assert inner[49] == 40
    assert inner[68] == 2
    assert hdr[7] == 1


@pytest.mark.parametrize("model", ["gemini-氦", "gemini-自动"])
async def test_the_ascii_model_boundary_still_rejects_raw_localized_names(zh_upstream, zh_service, model):
    client, headers = await _gateway(zh_service, zh_upstream.server_address[1])
    async with client:
        resp = await _chat(client, headers, model)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "unknown_model"
    assert zh_upstream.upstream.generate == []


async def test_unknown_ascii_model_is_still_unavailable(zh_upstream, zh_service):
    client, headers = await _gateway(zh_service, zh_upstream.server_address[1])
    async with client:
        resp = await _chat(client, headers, "gemini-lithium")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "model_unavailable"
    assert zh_upstream.upstream.generate == []


# ---------------- retired hydrogen names ----------------


@pytest.mark.parametrize(
    "model,deep",
    [("gemini-4-hydrogen", False), ("gemini-hydrogen", False), ("gemini-4-hydrogen-deep", True)],
)
async def test_retired_hydrogen_names_alias_the_mode_1_model(zh_upstream, zh_service, model, deep):
    up = zh_upstream.upstream
    client, headers = await _gateway(zh_service, zh_upstream.server_address[1])
    async with client:
        resp = await _chat(client, headers, model)
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"] == "gemini-helium"
    inner, hdr = up.generate[-1]["inner"], up.generate[-1]["hdr"]
    assert inner[79] == 1
    assert inner[80] == (2 if deep else 1)
    assert inner[68] == 1
    assert hdr[7] == 0


async def test_retired_alias_is_not_listed_and_never_shadows_a_live_hydrogen_row():
    rows = [_row("fixturehydro0001", "hydrogen", "Gemini 4 Hydrogen", 1), _row("fixtureother0007", "Other", "Other", 7)]
    server, thread = _serve(rows, page_language="en")
    svc = GeminiService(fixture_port=server.server_address[1], alias="fixture")
    try:
        assert await svc.authorize("fixture_psid", "fixture_ts_initial") == "active"
        resolved = resolve(svc.client, "gemini-4-hydrogen")
        assert resolved.served_name == "gemini-hydrogen"
        assert resolved.model.model_id == "fixturehydro0001"
    finally:
        await svc.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


async def test_retired_alias_without_a_mode_1_model_is_unavailable():
    rows = [_row("fixtureneon00003", "Neon", "Neon", 3)]
    server, thread = _serve(rows)
    svc = GeminiService(fixture_port=server.server_address[1], alias="fixture")
    try:
        assert await svc.authorize("fixture_psid", "fixture_ts_initial") == "active"
        assert svc.supports_model("gemini-4-hydrogen") is False
        assert svc.supports_model("gemini-neon") is True
    finally:
        await svc.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


async def test_retired_alias_routes_account_support_and_image_default(zh_service, monkeypatch):
    assert zh_service.supports_model("gemini-4-hydrogen") is True
    assert zh_service.supports_model("gemini-4-hydrogen-deep") is True
    monkeypatch.delenv("GPOOL_IMAGE_DEFAULT_MODEL", raising=False)
    default = default_image_model()
    assert default == "gemini-mode1"
    assert zh_service.client.resolve_model(default).model_name == "gemini-helium"
    assert zh_service.client.resolve_model("gemini-4-hydrogen").model_name == "gemini-helium"


# ---------------- gemini-mode<N> selector ----------------


@pytest.mark.parametrize(
    "rows,expected",
    [
        (ZH_ROWS, {"gemini-mode1": "gemini-helium", "gemini-mode6": "gemini-auto", "mode3": "gemini-neon",
                   "gemini-mode8": "gemini-carbon"}),
        ([_row("fixturehydro0001", "hydrogen", "Gemini 4 Hydrogen", 1)], {"gemini-mode1": "gemini-hydrogen"}),
    ],
)
def test_mode_selector_resolves_the_model_serving_that_mode(rows, expected):
    from gemini_webapi import GeminiClient

    client = GeminiClient.__new__(GeminiClient)
    client._model_registry = {m.model_id: m for m in _parse(rows)}
    for requested, served in expected.items():
        assert client.resolve_model(requested).model_name == served
    with pytest.raises(ValueError):
        client.resolve_model("gemini-mode7")


async def test_mode_selector_reaches_chat_and_reports_the_served_name(zh_upstream, zh_service):
    up = zh_upstream.upstream
    client, headers = await _gateway(zh_service, zh_upstream.server_address[1])
    async with client:
        resp = await _chat(client, headers, "gemini-mode6")
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"] == "gemini-auto"
    assert up.generate[-1]["inner"][79] == 6
    assert up.generate[-1]["hdr"][7] == 0
    assert up.generate[-1]["inner"][68] == 1


def test_unknown_localized_model_is_reachable_under_its_fallback_name():
    from gemini_webapi import GeminiClient

    client = GeminiClient.__new__(GeminiClient)
    client._model_registry = {m.model_id: m for m in _parse([*ZH_ROWS, _row("fixturemodel0009", "未知模型", "未知模型", 9)])}
    assert client.resolve_model("gemini-mode9").display_name == "未知模型"
