"""Gemini Web -> OpenAI-compatible local loopback gateway."""

from __future__ import annotations

import os
from pathlib import Path
import sys

__version__ = "2.0.0"


def _prefer_local_vendor() -> None:
    """Keep this checkout's vendored gemini_webapi ahead of any stale site-packages copy."""
    vendor_dir = Path(__file__).resolve().parent.parent / "vendor"
    if not (vendor_dir / "gemini_webapi" / "__init__.py").is_file():
        return
    vendor_str = str(vendor_dir)
    vendor_norm = os.path.normcase(os.path.abspath(vendor_str))
    sys.path[:] = [
        entry for entry in sys.path if not entry or os.path.normcase(os.path.abspath(entry)) != vendor_norm
    ]
    sys.path.insert(0, vendor_str)


_prefer_local_vendor()
