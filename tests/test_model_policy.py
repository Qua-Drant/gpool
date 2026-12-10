"""Model availability from the account's model policy, not from replies.

The user status RPC lists model rows (`part_body[15]`) and a model policy (`part_body[24]`). The web app's chat
model picker is built from the policy's chat entries. A listed row whose mode has no chat entry, or only entries
carrying an upgrade entry (HEADER[14]), is not offered to the account, so it must not be selectable or routed to.
"""

from __future__ import annotations

import json

from gemini_webapi.constants import GRPC
from gemini_webapi.types import AvailableModel

CHAT, TASK = 1, 2
MODES = {"Auto": 6, "4 Hydrogen": 1, "Neon": 3, "Carbon": 8}


def _row(model_id: str, short: str, mode: int) -> list:
    hashes = ["fakehash0000000a", "fakehash0000000b"]
    title = f"{short} model title used in the menu"
    return [model_id, short, "Subtitle text", [1, 2, 3], 2, None, hashes, False, f"{short[:4]}4p0",
            4, short, title, "Subtitle text", None, None, False, "", mode, ["icon-ref", True], title]


def _policy_entry(mode: int, short: str, *, upgrade: bool = False, surface: int = CHAT, variant: str = "") -> list:
    header = ["", mode, False, variant or None, short, "Subtitle", None, False, None, None, False, None, short,
              [1, 2], [1, f"gemini-{short.lower()}"] if upgrade else None, 2]
    return [header, [[1, "Low"], [4, "High"]], None, [surface]]


def _frames(rows: list, policy_entries: list | None) -> list:
    body: list = [None] * 25
    body[15] = rows
    body[16] = []
    body[17] = [115]
    if policy_entries is not None:
        body[24] = ["test_policy", policy_entries]
    return [["wrb.fr", GRPC.GET_USER_STATUS, json.dumps(body)]]


ROWS = [
    _row("fakeid0000000006", "Auto", 6),
    _row("fakeid0000000001", "4 Hydrogen", 1),
    _row("fakeid0000000003", "Neon", 3),
]


def _models(policy_entries: list | None) -> dict[str, AvailableModel]:
    return {m.display_name: m for m in AvailableModel.parse_models_from_rpc(_frames(ROWS, policy_entries))}


def test_a_listed_model_the_policy_offers_only_as_an_upgrade_is_locked():
    models = _models([
        _policy_entry(6, "Auto"),
        _policy_entry(1, "Hydrogen"),
        _policy_entry(3, "Neon", upgrade=True),
        _policy_entry(3, "Neon", upgrade=True, surface=TASK),
    ])

    neon = models["Neon model title used in the menu"]
    assert neon.locked is True
    assert neon.is_available is False
    assert neon.policy_flags == {"chat_entries": 1, "upgrade_entries": 1, "levels": [1, 4], "locked": True}
    hydrogen = models["4 Hydrogen model title used in the menu"]
    assert (hydrogen.locked, hydrogen.is_available) == (False, True)


def test_a_listed_model_missing_from_the_chat_policy_is_locked():
    # A plan whose chat picker offers Auto and Hydrogen only, while its model rows also list Neon.
    models = _models([_policy_entry(6, "Auto"), _policy_entry(1, "Hydrogen"), _policy_entry(3, "Neon", surface=TASK)])

    neon = models["Neon model title used in the menu"]
    assert (neon.locked, neon.is_available) == (True, False)
    assert neon.policy_flags == {"chat_entries": 0, "upgrade_entries": 0, "levels": [], "locked": True}
    assert models["Auto model title used in the menu"].is_available is True
    assert models["4 Hydrogen model title used in the menu"].is_available is True


def test_a_mode_with_any_normal_chat_entry_stays_available():
    models = _models([_policy_entry(3, "Neon", upgrade=True), _policy_entry(3, "Neon")])

    neon = models["Neon model title used in the menu"]
    assert (neon.locked, neon.is_available) == (False, True)
    assert neon.policy_flags["upgrade_entries"] == 1


def test_a_policy_without_plain_chat_entries_locks_nothing():
    # Only task-surface and variant entries: the policy says nothing about the chat picker, so keep the list.
    models = _models([
        _policy_entry(3, "Neon", upgrade=True, surface=TASK),
        _policy_entry(3, "Neon", upgrade=True, variant="variantkey"),
    ])

    assert all(m.is_available and not m.locked for m in models.values())
    assert models["Neon model title used in the menu"].policy_flags["chat_entries"] == 0


def test_without_a_policy_every_listed_model_stays_available():
    models = _models(None)

    assert all(m.is_available and not m.locked for m in models.values())
    assert all(m.policy_flags == {} for m in models.values())


def test_row_flags_keep_only_numbers_booleans_and_short_codes():
    flags = AvailableModel.row_flags_of(ROWS[2])

    for text_slot in ("0", "1", "2", "10", "11", "12", "19"):
        assert text_slot not in flags
    assert flags["3"] == [1, 2, 3]
    assert flags["4"] == 2
    assert flags["6"] == {"len": 2, "scalars": []}  # hash strings dropped
    assert flags["7"] is False
    assert flags["8"] == "Neon4p0"
    assert flags["17"] == 3
    assert flags["18"] == {"len": 2, "scalars": [True]}
    assert "5" not in flags  # nulls dropped
    assert all(not (isinstance(v, str) and len(v) > 24) for v in flags.values())
    assert AvailableModel.row_flags_of(["id", "n", "d", "x" * 40])["3"] == "str[40]"
