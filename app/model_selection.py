"""Model-name resolution: default to fast native thinking; enable Deep Think only on -deep suffix."""

from __future__ import annotations

from dataclasses import dataclass

from gemini_webapi import GeminiClient
from gemini_webapi.types import AvailableModel

_REASONING_SUFFIXES = {
    "-deep": True,
    "-high": False,
    "-medium": False,
    "-low": False,
    "-minimal": False,
    "-none": False,
}
_AUTO_ALIASES = frozenset({"auto", "default"})


class ModelNotAvailable(ValueError):
    def __init__(self, requested: str, available: list[str]):
        self.requested = requested
        self.available = available
        joined = ", ".join(available) if available else "(none discovered yet)"
        super().__init__(f"Unknown model '{requested}'. Models available to this account: {joined}.")


@dataclass(frozen=True)
class ResolvedModel:
    requested: str
    base_name: str
    served_name: str
    extended_thinking: bool
    model: AvailableModel


def split_reasoning_suffix(name: str) -> tuple[str, bool]:
    lowered = name.strip()
    for suffix, thinking in _REASONING_SUFFIXES.items():
        if lowered.lower().endswith(suffix) and len(lowered) > len(suffix):
            return lowered[: -len(suffix)], thinking
    return lowered, False


def _pick_default_model(client: GeminiClient) -> AvailableModel | None:
    try:
        auto = client.resolve_model("gemini-auto")
        if auto.is_available:
            return auto
    except ValueError:
        pass
    models = client.list_models() or []
    return next((m for m in models if m.is_available), models[0] if models else None)


def supports_model(client: GeminiClient, requested: str) -> bool:
    """True when this account's discovered models resolve the requested name to a selectable model."""
    try:
        resolved = resolve(client, requested)
    except ModelNotAvailable:
        return False
    return bool(resolved.model.is_available)


def served_name(client: GeminiClient, requested: str) -> str | None:
    """The discovered model the request resolves to on this account, or None when it resolves to none."""
    try:
        return resolve(client, requested).served_name
    except ModelNotAvailable:
        return None


def resolve(
    client: GeminiClient,
    requested: str,
    *,
    reasoning_effort: str | None = None,
    fallback_to_default: bool = False,
) -> ResolvedModel:
    # Keep extended_thinking=False unless explicitly suffixed with -deep, avoiding 3-min Deep Think queue
    base_name, extended_thinking = split_reasoning_suffix(requested)
    try:
        model = client.resolve_model(base_name)
    except ValueError as exc:
        if fallback_to_default or base_name.lower() in _AUTO_ALIASES:
            fallback = _pick_default_model(client)
            if fallback is not None:
                model = fallback
            else:
                names = [m.model_name for m in (client.list_models() or [])]
                raise ModelNotAvailable(requested, names) from exc
        else:
            names = [m.model_name for m in (client.list_models() or [])]
            raise ModelNotAvailable(requested, names) from exc
    return ResolvedModel(
        requested=requested,
        base_name=base_name,
        served_name=model.model_name,
        extended_thinking=extended_thinking,
        model=model,
    )
