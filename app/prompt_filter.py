"""Optional local prompt filter plugin.

Disabled by default. Set ``GPOOL_PROMPT_FILTER`` to the path of a local ``.py`` file to enable it.
The plugin module may define any of these optional hooks:

* ``mask_text(text: str) -> str`` runs wherever the gateway masks local system paths,
  before the built-in masking.
* ``filter_section(section: str) -> str | None`` receives each system instruction section.
  Return replacement text to use as-is, or ``None`` to keep the built-in cleaning.
* ``filter_message(text: str, *, role: str, view: str) -> str`` receives each conversation
  message text before the built-in cleaning. ``view`` is ``"full"``, ``"latest"`` (the newest
  user turn of the full prompt), ``"compact"`` (the reminder-free fallback prompt) or
  ``"title"`` (the local conversation-title shortcut).

If the plugin cannot be loaded, raises, or returns the wrong type, one warning is logged (and
queued for the dashboard notice line) and the text passes through unchanged, so a broken plugin
never interrupts a request.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import stat
from typing import Any, Callable

ENV_VAR = "GPOOL_PROMPT_FILTER"
HOOK_NAMES = ("mask_text", "filter_section", "filter_message")

_logger = logging.getLogger("gpool.prompt_filter")
_loaded: tuple[str | tuple[str, int, int], dict[str, Callable[..., Any]]] | None = None
_resolved_cache: tuple[str, int, int, str] | None = None
_warned: set[str] = set()
_pending: list[str] = []


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        _pending.append(message)
        _logger.warning(message)


def drain_warnings() -> list[str]:
    """Return and clear warnings not yet shown to the operator."""
    drained = list(_pending)
    _pending.clear()
    return drained


def _load(path: str) -> dict[str, Callable[..., Any]]:
    if not path.lower().endswith(".py") or not os.path.isfile(path):
        raise FileNotFoundError("plugin path is not an existing .py file")
    spec = importlib.util.spec_from_file_location("gpool_local_prompt_filter", path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot create module spec")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return {name: fn for name in HOOK_NAMES if callable(fn := getattr(module, name, None))}


def _stat_key(path: str) -> tuple[str, int, int] | None:
    global _resolved_cache
    if not path.lower().endswith(".py"):
        return None
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        cached = _resolved_cache
        if cached is not None and st.st_ino and cached[0] == path and cached[1] == st.st_dev and cached[2] == st.st_ino:
            resolved = cached[3]
        else:
            resolved = os.path.normcase(os.path.realpath(path))
            if st.st_ino:
                _resolved_cache = (path, st.st_dev, st.st_ino, resolved)
    except (OSError, ValueError):
        return None
    return (resolved, st.st_mtime_ns, st.st_size)


def is_enabled() -> bool:
    """True when an external local prompt filter plugin path is configured."""
    return bool(os.environ.get(ENV_VAR, "").strip())


def cache_key() -> tuple[str, int, int] | None:
    """Return ``(resolved_path, mtime_ns, size)`` for the active plugin, or ``None`` if disabled or unavailable."""
    path = os.environ.get(ENV_VAR, "").strip()
    if not path:
        return None
    return _stat_key(path)


def _hooks() -> dict[str, Callable[..., Any]]:
    global _loaded
    path = os.environ.get(ENV_VAR, "").strip()
    if not path:
        return {}
    sig: str | tuple[str, int, int] = _stat_key(path) or path
    if _loaded is not None and _loaded[0] == sig:
        return _loaded[1]
    try:
        hooks = _load(path)
    except Exception as exc:
        hooks = {}
        _warn_once(
            f"load:{path}",
            f"Prompt filter plugin failed to load ({type(exc).__name__}: {exc}); prompts pass through unchanged.",
        )
    _loaded = (sig, hooks)
    return hooks


def _run(name: str, *args: Any, **kwargs: Any) -> tuple[bool, Any]:
    fn = _hooks().get(name)
    if fn is None:
        return False, None
    try:
        return True, fn(*args, **kwargs)
    except Exception as exc:
        _warn_once(
            f"run:{name}:{type(exc).__name__}",
            f"Prompt filter hook '{name}' raised {type(exc).__name__}; text passed through unchanged.",
        )
        return False, None


def _bad_type(name: str, result: Any) -> None:
    _warn_once(
        f"type:{name}:{type(result).__name__}",
        f"Prompt filter hook '{name}' returned {type(result).__name__}; text passed through unchanged.",
    )


def mask_text(text: str) -> str:
    ok, result = _run("mask_text", text)
    if not ok:
        return text
    if not isinstance(result, str):
        _bad_type("mask_text", result)
        return text
    return result


def filter_section(section: str) -> str | None:
    ok, result = _run("filter_section", section)
    if not ok or result is None:
        return None
    if not isinstance(result, str):
        _bad_type("filter_section", result)
        return None
    return result


def filter_message(text: str, *, role: str, view: str) -> str:
    ok, result = _run("filter_message", text, role=role, view=view)
    if not ok:
        return text
    if not isinstance(result, str):
        _bad_type("filter_message", result)
        return text
    return result
