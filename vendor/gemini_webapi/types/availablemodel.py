# Modified 2026-12-10 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Added part_body[24] chat model policy parsing (parse_policy, policy_flags_for,
# row_flags_of) and locked / row_flags / policy_flags fields so upgrade-only or unoffered models are marked unavailable.
# Modified 2026-12-20: a localized (non-ASCII) model label is translated through LOCALIZED_MODEL_LABELS, else the
# model is named gemini-mode<N>, so model names stay ASCII; ASCII labels keep their names and aliases.
import contextlib
import re
from typing import Any

import orjson as json
from pydantic import BaseModel

from gemini_webapi.constants import GRPC, LOCALIZED_MODEL_LABELS, MODEL_HEADER_KEY, build_model_header
from gemini_webapi.utils.parsing import extract_json_from_response, get_nested_value

_VERSION_RE = re.compile(r"(\d+)(?:\.\d+)?")
_SHORT_ENUM_RE = re.compile(r"[A-Za-z0-9_.-]{1,24}")
# Model row slots that hold the id, names or descriptions; every other slot is a flag kept for diagnostics.
_ROW_TEXT_SLOTS = frozenset({0, 1, 2, 10, 11, 12, 19})
# Model policy (user status `part_body[24]`): `[name, [entry, ...]]`, each entry `[HEADER, LEVELS, TASK, [SURFACE]]`.
# HEADER[1] is the model mode (a model row's slot 17), HEADER[3] a variant key and HEADER[14] an upgrade entry
# `[1, "<model id>"]`: the web app shows that model with an upgrade prompt because the account's plan lacks it.
# The web app's chat model picker is built from the chat entries, so a listed row whose mode has no chat entry
# (or only upgrade entries) is not offered to the account, and requests for it fail upstream.
POLICY_SURFACE_CHAT = 1


class AvailableModel(BaseModel):
    """Available model resolved dynamically from the Gemini RPC API.

    Combines model identity, display info, and request header building
    into a single class. Headers are constructed at runtime from
    `model_id` and internal capacity attributes so the library stays
    up-to-date with new models without code changes.

    Parameters
    ----------
    model_id: `str`
        Hex identifier of the model.
    model_name: `str`
        User-friendly name of the model.
    display_name: `str`
        Localised display name shown in the Gemini web UI.
    description: `str`
        Brief description of the model's capabilities.
    capacity: `int`
        Internal tier/capacity value.
    capacity_field: `int`
        Internal proto field number.
    model_number: `int`
        Internal model number mirrored into generation request payloads.
    is_available: `bool`, optional
        Whether this session may select the model. False for all but the default model of a guest
        session, and for a model the account's chat model policy does not offer. Defaults to `True`.
    locked: `bool`, optional
        True when the account has a chat model policy and it offers this model's mode only as an
        upgrade or not at all.
    row_flags: `dict[str, Any]`, optional
        Short non-text slots of the raw model row, by slot index, for diagnostics.
    policy_flags: `dict[str, Any]`, optional
        What the chat model policy says about this model's mode, for diagnostics.
    aliases: `list[str]`, optional
        Alternative names and identifiers matching this model.

    """

    model_id: str
    model_name: str
    display_name: str
    description: str
    capacity: int
    capacity_field: int = 12
    model_number: int = 1
    is_available: bool = True
    aliases: list[str] = []
    locked: bool = False
    row_flags: dict[str, Any] = {}
    policy_flags: dict[str, Any] = {}

    def __str__(self) -> str:
        return self.model_name or self.display_name

    def __repr__(self) -> str:
        return (
            f"AvailableModel(model_id={self.model_id!r}, "
            f"model_name={self.model_name!r}, description={self.description!r})"
        )

    @property
    def model_header(self) -> dict[str, str]:
        """Dynamically build the request header for this model.

        Returns
        -------
        `dict[str, str]`
            A dictionary containing the required headers for model selection.

        """
        tail = f"null,{self.capacity}" if self.capacity_field == 13 else str(self.capacity)

        return build_model_header(self.model_id, tail, self.model_number)

    @property
    def advanced_only(self) -> bool:
        """Check if the model is restricted to Gemini Advanced/Plus tiers."""
        return self.capacity != 1 or self.capacity_field != 12

    @staticmethod
    def compute_capacity(tier_flags: list, capability_flags: list) -> tuple[int, int]:
        """Derive (capacity, capacity_field) from account flags.

        Parameters
        ----------
        tier_flags : `list`
            Account tier flags from `part_body[16]`.
        capability_flags : `list`
            Account capabilities from `part_body[17]`.

        Returns
        -------
        `tuple[int, int]`
            A tuple of (capacity, capacity_field) for header construction.

        """
        # Highest priority: override capacity_field = 13
        if 21 in tier_flags:
            return 1, 13  # Not yet observed
        if 22 in tier_flags:
            return 2, 13  # Not yet observed

        # Priority order: capacity_field = 12
        if 115 in capability_flags:
            return 4, 12  # Plus accounts
        if 16 in tier_flags or 106 in capability_flags:
            return 3, 12  # Pro accounts (uncommon)
        return (
            (2, 12) if 8 in tier_flags or 19 in capability_flags else (1, 12)
        )  # Pro accounts else Free accounts

    @staticmethod
    def _english_label(label: str) -> str:
        """An ASCII label as is; a localized one with each known word replaced by its English name."""
        if label.isascii():
            return label
        return " ".join(LOCALIZED_MODEL_LABELS.get(word, word) for word in label.split())

    @staticmethod
    def _add_label_aliases(aliases_set: set[str], label: str, major_ver: str | None) -> str:
        """Add the lookup aliases of a category label and return its slug."""
        slug = label.lower().replace(" ", "-")
        aliases_set.add(label.lower())
        aliases_set.add(slug)
        aliases_set.add(f"gemini-{slug}")
        if major_ver:
            aliases_set.add(f"gemini-{major_ver}-{slug}")
        return slug

    @classmethod
    def _derive_name_and_aliases(
        cls,
        model_id: str,
        category_name: str,
        display_name: str,
        model_number: int = 1,
    ) -> tuple[str, list[str]]:
        """Derive canonical `model_name` and lookup `aliases` dynamically and generically
        without hardcoded model or category names.

        The name comes from the category label, else the display label, else the model id. A localized
        label is first translated through `LOCALIZED_MODEL_LABELS`; when neither label yields ASCII the
        model is named `gemini-mode<model_number>`. Localized labels stay lookup aliases.
        """
        aliases_set: set[str] = set()

        if model_id:
            aliases_set.add(model_id.lower())

        cat_clean = category_name.strip()
        disp_clean = display_name.strip()

        match = _VERSION_RE.search(disp_clean)
        major_ver = match.group(1) if match else None
        cat_slug = cls._add_label_aliases(aliases_set, cat_clean, major_ver) if cat_clean else ""

        disp_slug = ""
        if disp_clean:
            disp_slug = disp_clean.lower().replace(" ", "-")
            aliases_set.add(disp_clean.lower())
            aliases_set.add(disp_slug)
            aliases_set.add(f"gemini-{disp_slug}")

        if cat_clean.isascii() and disp_clean.isascii():
            if cat_clean:
                primary_name = f"gemini-{cat_slug}"
            elif disp_clean:
                primary_name = f"gemini-{disp_slug}"
            else:
                primary_name = f"gemini-{model_id}"
        else:
            primary_name = f"gemini-mode{model_number}"
            for label in (cat_clean, disp_clean):
                english = cls._english_label(label)
                if english and english.isascii():
                    primary_name = f"gemini-{cls._add_label_aliases(aliases_set, english, major_ver)}"
                    break

        aliases_set.add(primary_name)
        return primary_name, sorted(aliases_set)

    @staticmethod
    def parse_policy(part_body: Any) -> list[dict[str, Any]]:
        """Read the model policy entries from a user status body (`part_body[24]`)."""
        entries: list[dict[str, Any]] = []
        raw_entries = get_nested_value(part_body, [24, 1], [])
        if not isinstance(raw_entries, list):
            return entries
        for raw in raw_entries:
            header = get_nested_value(raw, [0])
            mode = get_nested_value(header, [1])
            if not isinstance(header, list) or not isinstance(mode, int) or isinstance(mode, bool):
                continue
            surface = get_nested_value(raw, [3, 0])
            levels = get_nested_value(raw, [1], [])
            entries.append(
                {
                    "mode": mode,
                    "variant": get_nested_value(header, [3]) or "",
                    "surface": surface if isinstance(surface, int) else None,
                    "upgrade": isinstance(get_nested_value(header, [14]), list),
                    "levels": [
                        lv[0] for lv in (levels if isinstance(levels, list) else [])
                        if isinstance(lv, list) and lv and isinstance(lv[0], int)
                    ],
                }
            )
        return entries

    @staticmethod
    def policy_flags_for(policy: list[dict[str, Any]], mode: int) -> dict[str, Any]:
        """Summarise the chat policy entries for a model mode.

        `locked` when the account has chat policy entries at all but none of them offers this mode except as
        an upgrade. Without any chat entry (no policy, or a guest policy without surfaces) nothing is locked.
        """
        chat_all = [e for e in policy if e["surface"] == POLICY_SURFACE_CHAT and not e["variant"]]
        chat = [e for e in chat_all if e["mode"] == mode]
        offered = any(not e["upgrade"] for e in chat)
        return {
            "chat_entries": len(chat),
            "upgrade_entries": sum(1 for e in chat if e["upgrade"]),
            "levels": sorted({lv for e in chat for lv in e["levels"]}),
            "locked": bool(chat_all) and not offered,
        }

    @staticmethod
    def row_flags_of(model_data: list) -> dict[str, Any]:
        """Non-text slots of a model row, reduced to numbers, booleans and short codes."""
        flags: dict[str, Any] = {}
        for idx, value in enumerate(model_data):
            if idx in _ROW_TEXT_SLOTS or value is None:
                continue
            if isinstance(value, (bool, int, float)):
                flags[str(idx)] = value
            elif isinstance(value, str):
                if value == "" or _SHORT_ENUM_RE.fullmatch(value):
                    flags[str(idx)] = value
                else:
                    flags[str(idx)] = f"str[{len(value)}]"
            elif isinstance(value, list):
                scalars = [v for v in value if isinstance(v, (bool, int, float))]
                if len(scalars) == len(value) and len(value) <= 12:
                    flags[str(idx)] = value
                else:
                    flags[str(idx)] = {"len": len(value), "scalars": scalars[:12]}
            else:
                flags[str(idx)] = type(value).__name__
        return flags

    @classmethod
    def from_rpc(
        cls,
        model_data: list,
        capacity: int = 1,
        capacity_field: int = 12,
        unavailable: bool = False,
        policy: list[dict[str, Any]] | None = None,
    ) -> "AvailableModel | None":
        """Dynamically construct an :class:`AvailableModel` instance from a single model list item in RPC part_body[15].

        Pass `unavailable` for a model this session may not select - every model but the first
        for a guest. Pass the account's `policy` (see :meth:`parse_policy`) so a model the policy
        only offers as an upgrade is marked `locked` and not available.
        """
        if not isinstance(model_data, list) or not model_data:
            return None

        model_id = get_nested_value(model_data, [0], "")
        if not model_id or not isinstance(model_id, str):
            return None

        category_name = str(
            get_nested_value(model_data, [1], "") or get_nested_value(model_data, [10], "")
        )
        display_name = str(
            get_nested_value(model_data, [11], "")
            or get_nested_value(model_data, [19], "")
            or get_nested_value(model_data, [1], "")
        )
        description = str(
            get_nested_value(model_data, [12], "") or get_nested_value(model_data, [2], "")
        )

        raw_number = get_nested_value(model_data, [17])
        if isinstance(raw_number, int):
            model_number = raw_number
        else:
            raw_secondary = get_nested_value(model_data, [9])
            model_number = raw_secondary if isinstance(raw_secondary, int) else 1

        # A guest may only use the default model; an account may use every model it is shown unless
        # its model policy only offers that model as an upgrade.
        policy_flags = cls.policy_flags_for(policy, model_number) if policy else {}
        locked = bool(policy_flags.get("locked"))
        is_available = not unavailable and not locked

        model_name, aliases = cls._derive_name_and_aliases(
            model_id=model_id,
            category_name=category_name,
            display_name=display_name,
            model_number=model_number,
        )

        return cls(
            model_id=model_id,
            model_name=model_name,
            display_name=display_name or category_name or model_id,
            description=description,
            capacity=capacity,
            capacity_field=capacity_field,
            model_number=model_number,
            is_available=is_available,
            aliases=aliases,
            locked=locked,
            row_flags=cls.row_flags_of(model_data),
            policy_flags=policy_flags,
        )

    @classmethod
    def from_dict(cls, model_dict: dict) -> "AvailableModel":
        """Construct an :class:`AvailableModel` from a custom dictionary."""
        if "model_name" not in model_dict or "model_header" not in model_dict:
            raise ValueError(
                "When passing a custom model as a dictionary, 'model_name' and 'model_header' keys must be provided."
            )

        model_header = model_dict["model_header"]
        if not isinstance(model_header, dict):
            raise ValueError(
                "When passing a custom model as a dictionary, 'model_header' must be a dictionary containing valid header strings."
            )

        model_name = str(model_dict["model_name"])
        header_val = model_header.get(MODEL_HEADER_KEY, "")
        model_id = ""
        model_number = 1
        if header_val:
            with contextlib.suppress(Exception):
                parsed = json.loads(header_val)
                model_id = get_nested_value(parsed, [4], "")
                if parsed and isinstance(parsed[-1], int):
                    model_number = parsed[-1]
        return cls(
            model_id=model_id or "custom",
            model_name=model_name,
            display_name=str(model_dict.get("display_name", model_name)),
            description=str(model_dict.get("description", "Custom model")),
            capacity=int(model_dict.get("capacity", 1)),
            capacity_field=int(model_dict.get("capacity_field", 12)),
            model_number=model_number,
            is_available=True,
            aliases=[model_name.lower()],
        )

    @classmethod
    def parse_models_from_rpc(
        cls,
        payload_data: Any,
        target_id: str = GRPC.GET_USER_STATUS,
        unauthenticated: bool = False,
    ) -> list["AvailableModel"]:
        """Parse all available models from an RPC response (raw string or nested JSON structure)."""
        if isinstance(payload_data, str):
            frames = extract_json_from_response(payload_data)
        elif isinstance(payload_data, list):
            frames = payload_data
        else:
            return []

        models: list[AvailableModel] = []
        for part in frames:
            part_body = None
            if isinstance(part, list) and len(part) >= 3:
                rpc_id = get_nested_value(part, [1])
                if target_id and rpc_id and rpc_id != target_id:
                    continue

                body_str = get_nested_value(part, [2])
                if isinstance(body_str, str):
                    try:
                        part_body = json.loads(body_str)
                    except Exception:
                        part_body = None
                elif isinstance(body_str, list):
                    part_body = body_str

            if part_body is None and isinstance(part, list):
                part_body = part

            if isinstance(part_body, list):
                models_list = get_nested_value(part_body, [15])
                if isinstance(models_list, list):
                    tier_flags = get_nested_value(part_body, [16], [])
                    tier_flags = tier_flags if isinstance(tier_flags, list) else []
                    capability_flags = get_nested_value(part_body, [17], [])
                    capability_flags = (
                        capability_flags if isinstance(capability_flags, list) else []
                    )
                    capacity, capacity_field = cls.compute_capacity(tier_flags, capability_flags)
                    policy = cls.parse_policy(part_body)

                    for m_data in models_list:
                        if m_instance := cls.from_rpc(
                            model_data=m_data,
                            capacity=capacity,
                            capacity_field=capacity_field,
                            # Guest sessions may only use the default model, listed first
                            unavailable=unauthenticated and bool(models),
                            policy=policy,
                        ):
                            models.append(m_instance)
                    if models:
                        break
        return models
