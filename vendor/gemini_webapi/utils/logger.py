# Modified 2026-12-11 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Replaced third-party loguru dependency with a zero-dependency stdlib
# logging wrapper defaulting to NullHandler (propagate=False) so background logs never pollute TUI stderr.
import logging
import sys

_LEVEL_MAP: dict[str, int] = {
    "TRACE": logging.DEBUG,
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "SUCCESS": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


class _VendorLogger:
    """Thin stdlib logging adapter for gemini_webapi (silent by default via NullHandler)."""

    def __init__(self, name: str = "gemini_webapi") -> None:
        self._logger = logging.getLogger(name)
        self._logger.propagate = False
        if not self._logger.handlers:
            self._logger.addHandler(logging.NullHandler())

    def debug(self, msg: object, *args, **kwargs) -> None:
        self._logger.debug(msg, *args, **kwargs)

    def info(self, msg: object, *args, **kwargs) -> None:
        self._logger.info(msg, *args, **kwargs)

    def success(self, msg: object, *args, **kwargs) -> None:
        self._logger.info(msg, *args, **kwargs)

    def warning(self, msg: object, *args, **kwargs) -> None:
        self._logger.warning(msg, *args, **kwargs)

    def error(self, msg: object, *args, **kwargs) -> None:
        self._logger.error(msg, *args, **kwargs)

    def critical(self, msg: object, *args, **kwargs) -> None:
        self._logger.critical(msg, *args, **kwargs)


logger = _VendorLogger("gemini_webapi")
_stderr_handler: logging.Handler | None = None


def set_log_level(level: str | int) -> None:
    """Enable stderr logging for gemini_webapi at the requested level."""
    global _stderr_handler

    resolved = _LEVEL_MAP.get(level.upper(), logging.INFO) if isinstance(level, str) else int(level)
    underlying = logger._logger
    underlying.setLevel(resolved)
    if _stderr_handler is None:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s | %(name)s | %(message)s"))
        underlying.addHandler(handler)
        _stderr_handler = handler
    _stderr_handler.setLevel(resolved)
