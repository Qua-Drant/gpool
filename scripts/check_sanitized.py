"""Deterministic zero-leak sanitization gate for git-tracked repository files."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_DIR_SEGMENTS = frozenset({
    "chrome-profile",
    "profiles",
    ".sessions",
    "backups",
    ".venv",
    "__pycache__",
    ".pytest_cache",
})
FORBIDDEN_SUFFIXES = (".sec", ".bak")

# 64-char hex bearer token literal (excludes trivial repeated/sequential placeholders)
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])")
# Cookie value assignment literals (e.g. __Secure-1PSID / 1PSIDTS followed immediately by '=')
_COOKIE_ASSIGN_RE = re.compile(r"(?<![A-Za-z0-9_])(?:__Secure-)?1PSID(?:TS)?" + r"=", re.I)
# Windows personal absolute paths (drive letter + Users / Software / 01_Research)
_WIN_PERSONAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]{1,2}(?:Users|Software|01_Research)(?:[\\/]|$)",
    re.I,
)
# Private identifiers and local proxy ports are listed only in an untracked local file
# (git-ignored) so the public source never reveals or hints at what is being hidden.
BLOCKLIST_FILENAME = ".sanitize-blocklist"
BLOCKLIST_PATH = REPO_ROOT / BLOCKLIST_FILENAME
_DIGEST_ENTRY_RE = re.compile(r"[0-9a-f]{16}")
_PORT_ENTRY_RE = re.compile(r"\d{1,5}")


class Blocklist(NamedTuple):
    token_digests: frozenset[str] = frozenset()
    ports: frozenset[str] = frozenset()


def load_blocklist(path: Path = BLOCKLIST_PATH) -> Blocklist | None:
    """Parse the local blocklist; return None when the file does not exist.

    Format (one entry per line, '#' starts a comment):
      sha256:<first 16 hex chars of SHA-256 of the lowercase token>
      port:<decimal port number>
    """
    if not path.is_file():
        return None
    digests: set[str] = set()
    ports: set[str] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        entry = raw.split("#", 1)[0].strip()
        if not entry:
            continue
        kind, sep, value = entry.partition(":")
        kind, value = kind.strip().lower(), value.strip().lower()
        if sep and kind == "sha256" and _DIGEST_ENTRY_RE.fullmatch(value):
            digests.add(value)
        elif sep and kind == "port" and _PORT_ENTRY_RE.fullmatch(value):
            ports.add(value)
        else:
            raise ValueError(f"{path.name}:{lineno}: invalid blocklist entry")
    return Blocklist(frozenset(digests), frozenset(ports))


_DOTTED_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)+")
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_CAMEL_TOKEN_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|$)")
_ALPHA_TOKEN_RE = re.compile(r"[A-Za-z]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _is_placeholder_hex64(value: str) -> bool:
    low = value.lower()
    if len(set(low)) <= 2:
        return True
    if low == "0123456789abcdef" * 4 or low == "fedcba9876543210" * 4:
        return True
    return False


def _iter_line_tokens(line: str):
    seen: set[str] = set()
    for regex in (_DOTTED_TOKEN_RE, _WORD_TOKEN_RE, _CAMEL_TOKEN_RE, _ALPHA_TOKEN_RE):
        for match in regex.finditer(line):
            tok = match.group(0).lower()
            if tok not in seen:
                seen.add(tok)
                yield tok
    for match in _CJK_RUN_RE.finditer(line):
        run = match.group(0)
        n = len(run)
        for win in (2, 3, 4, 5, 6):
            if n < win:
                continue
            for i in range(n - win + 1):
                sub = run[i : i + win]
                if sub not in seen:
                    seen.add(sub)
                    yield sub


def check_path(rel_path: str) -> list[str]:
    issues: list[str] = []
    norm = rel_path.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    for seg in parts[:-1]:
        low = seg.lower()
        if low in FORBIDDEN_DIR_SEGMENTS or low.startswith(".operator-"):
            issues.append(f"{norm}: forbidden runtime directory segment '{seg}'")
    filename = parts[-1].lower() if parts else ""
    if filename == BLOCKLIST_FILENAME:
        issues.append(f"{norm}: local sanitize blocklist must never be tracked")
    if filename == ".env" or (filename.startswith(".env.") and filename != ".env.example"):
        issues.append(f"{norm}: forbidden dotenv file")
    for suffix in FORBIDDEN_SUFFIXES:
        if filename.endswith(suffix):
            issues.append(f"{norm}: forbidden sensitive file suffix '{suffix}'")
    return issues


def scan_text(
    rel_path: str,
    content: str,
    *,
    blocked_digests: frozenset[str] = frozenset(),
    forbidden_ports: frozenset[str] = frozenset(),
) -> list[str]:
    issues: list[str] = []
    norm = rel_path.replace("\\", "/")
    port_re = (
        re.compile(r"(?<!\d)(?:" + "|".join(sorted(forbidden_ports)) + r")(?!\d)")
        if forbidden_ports
        else None
    )
    for lineno, line in enumerate(content.splitlines(), start=1):
        for m in _HEX64_RE.finditer(line):
            if not _is_placeholder_hex64(m.group(0)):
                issues.append(f"{norm}:{lineno}: hardcoded 64-hex token literal detected")
                break
        if _COOKIE_ASSIGN_RE.search(line):
            issues.append(f"{norm}:{lineno}: Google session cookie assignment literal detected")
        if _WIN_PERSONAL_PATH_RE.search(line):
            issues.append(f"{norm}:{lineno}: Windows personal absolute path detected")
        if port_re is not None and port_re.search(line):
            issues.append(f"{norm}:{lineno}: hardcoded local proxy port detected")
        if blocked_digests:
            for tok in _iter_line_tokens(line):
                if _token_digest(tok) in blocked_digests:
                    issues.append(f"{norm}:{lineno}: forbidden private identifier detected")
                    break
    return issues


def list_tracked_files(repo_root: Path = REPO_ROOT) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "-z"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files failed: {err or proc.returncode}")
    raw = proc.stdout.decode("utf-8", errors="replace")
    return [entry for entry in raw.split("\0") if entry]


def scan_repository(repo_root: Path = REPO_ROOT, blocklist: Blocklist | None = None) -> list[str]:
    tracked = list_tracked_files(repo_root)
    if not tracked:
        return ["repository has zero tracked files in git index (stage or commit files first)"]

    issues: list[str] = []
    for rel_path in tracked:
        issues.extend(check_path(rel_path))
        full = repo_root / rel_path
        if not full.is_file():
            continue
        data = full.read_bytes()
        if b"\x00" in data[:8192]:
            continue
        text = data.decode("utf-8", errors="replace")
        if blocklist is None:
            issues.extend(scan_text(rel_path, text))
        else:
            issues.extend(
                scan_text(
                    rel_path,
                    text,
                    blocked_digests=blocklist.token_digests,
                    forbidden_ports=blocklist.ports,
                )
            )
    return issues


def main() -> int:
    try:
        blocklist = load_blocklist(BLOCKLIST_PATH)
        if blocklist is None:
            print(
                f"[SKIP] {BLOCKLIST_FILENAME} not found: private identifier and local port checks skipped."
            )
        issues = scan_repository(REPO_ROOT, blocklist)
    except Exception as exc:
        print(f"[FAIL] Sanitization gate error: {exc}", file=sys.stderr)
        return 2

    if issues:
        print(f"[FAIL] Sanitization gate found {len(issues)} violation(s):", file=sys.stderr)
        for item in issues:
            print(f"  - {item}", file=sys.stderr)
        return 1

    tracked_count = len(list_tracked_files(REPO_ROOT))
    print(f"[OK] Sanitization gate passed ({tracked_count} tracked files clean, 0 violations).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
