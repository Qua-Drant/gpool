"""Environment setting parsers for the account pool: invalid entries are warned about and ignored."""

from __future__ import annotations

from collections.abc import Callable
import logging
import math
import re

# Same logger as pool.py, so configuration warnings keep their logger name.
_logger = logging.getLogger("gpool.pool")
_ACCOUNT_ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$", re.ASCII)
_SAFE_CONFIG_CHAR_RE = re.compile(r"[^A-Za-z0-9_.,=+-]")


def _safe_config_token(raw: str) -> str:
    cleaned = _SAFE_CONFIG_CHAR_RE.sub("?", (raw or "").strip())
    return cleaned if len(cleaned) <= 28 else (cleaned[:26] + "..")


def _emit_config_warning(message: str, warn: Callable[[str], None] | None = None) -> None:
    _logger.warning(message)
    if warn is not None:
        warn(message)


def parse_account_min_intervals(
    raw: str,
    *,
    env_name: str = "GPOOL_ACCOUNT_MIN_INTERVAL_S",
    warn: Callable[[str], None] | None = None,
) -> dict[str, float]:
    """Parse comma-separated `alias=seconds` minimum dispatch interval overrides (case-insensitive)."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    out: dict[str, float] = {}
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        alias_part, sep, val_part = entry.partition("=")
        alias = alias_part.strip()
        val_text = val_part.strip()
        if not sep or not alias or not _ACCOUNT_ALIAS_RE.fullmatch(alias) or not val_text:
            _emit_config_warning(
                f"{env_name}: 忽略非法条目 '{_safe_config_token(entry)}'",
                warn,
            )
            continue
        try:
            val = float(val_text)
        except ValueError:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的间隔值 '{_safe_config_token(val_text)}' 非法，已忽略",
                warn,
            )
            continue
        if not math.isfinite(val) or val < 0.0:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的间隔值 '{_safe_config_token(val_text)}' 必须为非负有限数，已忽略",
                warn,
            )
            continue
        out[alias.lower()] = 0.0 if val == 0.0 else val
    return out


def parse_account_concurrency_overrides(
    raw: str,
    *,
    env_name: str = "GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES",
    warn: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """Parse comma-separated `alias=1..4` per-account concurrency overrides (case-insensitive)."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    out: dict[str, int] = {}
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        alias_part, sep, val_part = entry.partition("=")
        alias = alias_part.strip()
        val_text = val_part.strip()
        if not sep or not alias or not _ACCOUNT_ALIAS_RE.fullmatch(alias) or not val_text:
            _emit_config_warning(
                f"{env_name}: 忽略非法条目 '{_safe_config_token(entry)}'",
                warn,
            )
            continue
        try:
            val = int(val_text)
        except ValueError:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的并发值 '{_safe_config_token(val_text)}' 非法，已忽略",
                warn,
            )
            continue
        if val <= 0:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的并发值 '{_safe_config_token(val_text)}' 必须为正整数，已忽略",
                warn,
            )
            continue
        if val > 4:
            _emit_config_warning(
                f"{env_name}: 账号 '{alias}' 的并发值 {val} 超出上限 4，已封顶为 4",
                warn,
            )
            val = 4
        out[alias.lower()] = val
    return out


def parse_float_setting(
    raw: str,
    *,
    env_name: str,
    default: float,
    allow_negative: bool = False,
    warn: Callable[[str], None] | None = None,
) -> float:
    """Parse one float setting; an invalid, non-finite or (unless allowed) negative value keeps the default."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return default
    try:
        val = float(text)
    except ValueError:
        val = math.nan
    if not math.isfinite(val) or (val < 0.0 and not allow_negative):
        _emit_config_warning(
            f"{env_name}: 值 '{_safe_config_token(text)}' 必须为{'有限数' if allow_negative else '非负有限数'}，已忽略",
            warn,
        )
        return default
    return 0.0 if val == 0.0 else val


def parse_int_setting(
    raw: str,
    *,
    env_name: str,
    default: int,
    warn: Callable[[str], None] | None = None,
) -> int:
    """Parse one positive integer setting; anything else keeps the default."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return default
    try:
        val = int(text)
    except ValueError:
        val = 0
    if val <= 0:
        _emit_config_warning(f"{env_name}: 值 '{_safe_config_token(text)}' 必须为正整数，已忽略", warn)
        return default
    return val


def parse_batch_min_interval(raw: str, *, warn: Callable[[str], None] | None = None) -> float:
    """Parse GPOOL_BATCH_MIN_INTERVAL_S (seconds); invalid, negative or non-finite values mean 0 with a warning."""
    return parse_float_setting(raw, env_name="GPOOL_BATCH_MIN_INTERVAL_S", default=0.0, warn=warn)
