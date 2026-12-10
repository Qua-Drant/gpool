# Modified 2026-12-09 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Disabled automatic browser cookie store extraction so credentials are only
# supplied explicitly in memory by the local operator.
"""Browser data is outside the local proxy's authorization boundary."""

HAS_BC3 = False


def load_browser_cookies(*args, **kwargs):
    raise PermissionError("Browser cookies cannot be read by this build.")
