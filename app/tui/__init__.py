"""Modular zero-dependency 24-bit TrueColor / 256-color TUI package for GPool."""

from .app import DashboardTUI
from .theme import (
    MAX_COLS,
    MAX_ROWS,
    MIN_COLS,
    MIN_ROWS,
    THEME_DARK,
    THEME_LIGHT,
    Palette,
    _ANSI_RE,
    detect_env_theme,
    fit_ansi,
    probe_terminal_theme,
    vis_width,
)
from .views import UIState, render_frame

__all__ = [
    "DashboardTUI",
    "UIState",
    "Palette",
    "THEME_DARK",
    "THEME_LIGHT",
    "detect_env_theme",
    "probe_terminal_theme",
    "MIN_COLS",
    "MIN_ROWS",
    "MAX_COLS",
    "MAX_ROWS",
    "_ANSI_RE",
    "fit_ansi",
    "vis_width",
    "render_frame",
]
