"""Single-process loopback server with multi-account pool and TrueColor ANSI dashboard."""

from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import time

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

from .main import create_app
from .pool import (
    BATCH_COALESCE_DEFAULT_MAX_CHARS,
    BATCH_COALESCE_DEFAULT_MAX_ITEMS,
    BATCH_COALESCE_DEFAULT_MS,
    AccountPool,
    parse_account_concurrency_overrides,
    parse_account_min_intervals,
    parse_batch_min_interval,
    parse_float_setting,
    parse_int_setting,
)
from .tui import DashboardTUI

HOST = "127.0.0.1"
EXIT_USAGE = 2
INTERACTIVE_ENTRY_HINT = (
    "[gpool] This entry point only accepts a session payload piped in by the launcher.\n"
    "        Run .\\gpool.cmd (or .\\Start-GeminiPool.ps1) from the repository root instead.\n"
    "[gpool] 该入口仅供启动器通过管道注入会话使用，直接运行会一直等待输入。\n"
    "        请在仓库根目录运行 .\\gpool.cmd（或 .\\Start-GeminiPool.ps1）启动。\n"
)
EXIT_AUTH_REQUIRED = 10
EXIT_STARTUP_TRANSIENT = 11
EXIT_ADD_REFRESH = 20
EXIT_REMOVE_ACCOUNT = 21
_AUTH_FAILURE_STATUSES = frozenset({
    "session_expired",
    "missing_psid",
    "auth_error",
    "session_missing",
    "server_verification_required",
})
BEARER_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_CURL_COOKIE_RE = re.compile(r"(?:^|\s)(?:-b|--cookie)\s+(['\"])(.*?)\1", re.S)
_HDR_COOKIE_RE = re.compile(r"(?:^|[\r\n])\s*(?:(?:-H|--header)\s+['\"]?)?cookie\s*:\s*([^\r\n'\"]+)", re.I)
_PS_COOKIE_RE = re.compile(r'System\.Net\.Cookie\(\s*"([^"]+)"\s*,\s*"([^"]*)"')
_RENEW_ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]{1,20}$", re.ASCII)
_WIN_RESERVED_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def _is_valid_renew_alias(alias: str) -> bool:
    if not isinstance(alias, str):
        return False
    if not _RENEW_ALIAS_RE.fullmatch(alias):
        return False
    return alias.upper() not in _WIN_RESERVED_DEVICE_NAMES


def _is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _write_target_file(name: str, alias: str, *, sessions_dir: Path | None = None) -> bool:
    """Atomically persist a validated alias to .sessions/<name> (temp file + os.replace) without following symlinks."""
    if not _is_valid_renew_alias(alias):
        return False
    base = Path(".sessions") if sessions_dir is None else Path(sessions_dir)
    if _is_reparse_or_symlink(base) or not base.is_dir():
        return False
    target = base / name
    if _is_reparse_or_symlink(target) or (target.exists() and target.is_dir()):
        return False
    tmp_path = base / f"{name}.{os.getpid()}.tmp"
    if _is_reparse_or_symlink(tmp_path):
        return False
    try:
        tmp_path.write_bytes((alias + "\n").encode("ascii"))
        if _is_reparse_or_symlink(target):
            tmp_path.unlink(missing_ok=True)
            return False
        os.replace(tmp_path, target)
        return True
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _write_renew_target(alias: str, *, sessions_dir: Path | None = None) -> bool:
    """Persist validated renew target alias to .sessions/.renew_target without following symlinks."""
    return _write_target_file(".renew_target", alias, sessions_dir=sessions_dir)


def _write_remove_target(alias: str, *, sessions_dir: Path | None = None) -> bool:
    """Persist the dashboard-selected slot to .sessions/.remove_target; the launcher confirms and deletes, never Python."""
    return _write_target_file(".remove_target", alias, sessions_dir=sessions_dir)


def _parse_cookie_input(raw: str) -> tuple[str, str, dict[str, str]]:
    text = (raw or "").strip()
    if not text:
        return "", "", {}

    jar: dict[str, str] = {}

    if text[0] in ("[", "{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get("name") and item.get("value"):
                        jar[str(item["name"]).strip()] = str(item["value"]).strip()
            elif isinstance(parsed, dict):
                for k, v in parsed.items():
                    if k and v:
                        jar[str(k).strip()] = str(v).strip()
            if jar:
                return jar.get("__Secure-1PSID", ""), jar.get("__Secure-1PSIDTS", ""), jar
        except ValueError:
            pass

    ps_matches = _PS_COOKIE_RE.findall(text)
    if ps_matches:
        for k, v in ps_matches:
            if k and v:
                jar[k.strip()] = v.strip()
        return jar.get("__Secure-1PSID", ""), jar.get("__Secure-1PSIDTS", ""), jar

    curl_m = _CURL_COOKIE_RE.search(text)
    if curl_m:
        text = curl_m.group(2).strip()
    else:
        hdr_m = _HDR_COOKIE_RE.search(text)
        if hdr_m:
            text = hdr_m.group(1).strip()

    if text.lower().startswith("cookie:"):
        text = text[7:].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()

    if "\t" in text and "__Secure-1PSID" in text and ";" not in text:
        for line in text.splitlines():
            cols = line.split("\t")
            if len(cols) >= 2 and cols[0].strip() and cols[1].strip():
                jar[cols[0].strip()] = cols[1].strip()
        if jar:
            return jar.get("__Secure-1PSID", ""), jar.get("__Secure-1PSIDTS", ""), jar

    if ";" in text or "=" in text:
        for part in re.split(r"[;\r\n]+", text):
            item = part.strip()
            if "=" in item:
                k, v = item.split("=", 1)
                k, v = k.strip(), v.strip().strip('"')
                if k and v:
                    jar[k] = v
        if jar:
            return jar.get("__Secure-1PSID", ""), jar.get("__Secure-1PSIDTS", ""), jar
    return text, "", {}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def _wait_refused(port: int) -> int:
    for _ in range(4):
        try:
            with socket.create_connection((HOST, port), timeout=3.0):
                pass
        except ConnectionRefusedError as exc:
            return getattr(exc, "winerror", None) or 10061
        except TimeoutError:
            continue
        time.sleep(0.05)
    return 0


async def _run_offline_probe() -> int:
    probe_token = secrets.token_hex(32)
    port = _free_port()
    app = create_app(token=probe_token)
    config = uvicorn.Config(
        app, host=HOST, port=port, http=H11Protocol, ws="none", lifespan="off",
        proxy_headers=False, access_log=False, log_config=None, log_level="critical",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)

    try:
        def _check():
            conn = http.client.HTTPConnection(HOST, port, timeout=5)
            try:
                conn.request("GET", "/v1/models", headers={"Host": f"{HOST}:{port}", "Authorization": f"Bearer {probe_token}"})
                r1 = conn.getresponse()
                b1 = json.loads(r1.read().decode("utf-8"))
                s1 = r1.status
            finally:
                conn.close()
            conn2 = http.client.HTTPConnection(HOST, port, timeout=5)
            try:
                conn2.request("GET", "/v1/diag", headers={"Host": f"{HOST}:{port}"})
                s2 = conn2.getresponse().status
            finally:
                conn2.close()
            conn3 = http.client.HTTPConnection(HOST, port, timeout=5)
            try:
                conn3.request("GET", "/v1/status", headers={"Host": f"{HOST}:{port}"})
                s3 = conn3.getresponse().status
            finally:
                conn3.close()
            return s1 == 403 and b1.get("error", {}).get("code") == "session_missing" and s2 == 401 and s3 == 401

        good = await asyncio.to_thread(_check)
    finally:
        server.should_exit = True
        await task
        await app.state.gemini.close()

    refused = _wait_refused(port)
    print(json.dumps({
        "production_mode_with_missing_cookies": good,
        "process_exit": 0,
        "winsock_refused": refused,
        "deny_sink_hits": 0,
    }))
    return 0 if (good and refused == 10061) else 1


def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(low, min(high, val))


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if val != val:  # NaN guard
        return default
    return max(low, min(high, val))


def _env_reserved_accounts() -> tuple[str, ...]:
    raw = os.environ.get("GPOOL_RESERVED_ACCOUNTS", "").strip()
    if not raw:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw.split(","):
        alias = item.strip()
        if alias and re.fullmatch(r"[A-Za-z0-9_-]{1,24}", alias) and alias not in seen:
            seen.add(alias)
            out.append(alias)
    return tuple(out)


def _build_pool_from_payload(port: int, payload: dict) -> tuple[AccountPool, str]:
    auto_failover = bool(payload.get("auto_failover", True))
    backoff_base = _env_float("GPOOL_503_BACKOFF_BASE_S", 8.0, low=1.0, high=120.0)
    backoff_max = _env_float("GPOOL_503_BACKOFF_MAX_S", 60.0, low=backoff_base, high=300.0)
    min_interval = _env_float("GPOOL_MIN_INTERVAL_S", 2.0, low=0.0, high=30.0)
    config_warnings: list[str] = []
    account_min_intervals = parse_account_min_intervals(
        os.environ.get("GPOOL_ACCOUNT_MIN_INTERVAL_S", ""),
        warn=config_warnings.append,
    )
    account_concurrency = parse_account_concurrency_overrides(
        os.environ.get("GPOOL_ACCOUNT_CONCURRENCY_OVERRIDES", ""),
        warn=config_warnings.append,
    )
    batch_min_interval = parse_batch_min_interval(
        os.environ.get("GPOOL_BATCH_MIN_INTERVAL_S", ""),
        warn=config_warnings.append,
    )
    coalesce_ms = parse_float_setting(
        os.environ.get("GPOOL_BATCH_COALESCE_MS", ""),
        env_name="GPOOL_BATCH_COALESCE_MS",
        default=BATCH_COALESCE_DEFAULT_MS,
        allow_negative=True,
        warn=config_warnings.append,
    )
    coalesce_max_chars = parse_int_setting(
        os.environ.get("GPOOL_BATCH_COALESCE_MAX_CHARS", ""),
        env_name="GPOOL_BATCH_COALESCE_MAX_CHARS",
        default=BATCH_COALESCE_DEFAULT_MAX_CHARS,
        warn=config_warnings.append,
    )
    coalesce_max_items = parse_int_setting(
        os.environ.get("GPOOL_BATCH_COALESCE_MAX_ITEMS", ""),
        env_name="GPOOL_BATCH_COALESCE_MAX_ITEMS",
        default=BATCH_COALESCE_DEFAULT_MAX_ITEMS,
        warn=config_warnings.append,
    )
    has_pacing = min_interval > 0.0 or any(v > 0.0 for v in account_min_intervals.values())
    pool = AccountPool(
        fixture_port=None,
        auto_failover=auto_failover,
        port=port,
        per_account_concurrency=_env_int("GPOOL_ACCOUNT_CONCURRENCY", 1, low=1, high=4),
        min_interval_s=min_interval,
        pacing_jitter_s=_env_float("GPOOL_PACING_JITTER_S", 0.25, low=0.0, high=5.0),
        post_finish_gap_s=_env_float("GPOOL_POST_FINISH_GAP_S", 0.5 if has_pacing else 0.0, low=0.0, high=10.0),
        max_queue_depth=_env_int("GPOOL_MAX_QUEUE_DEPTH", 24, low=0, high=256),
        queue_timeout_s=_env_float("GPOOL_QUEUE_TIMEOUT_S", 90.0, low=0.0, high=600.0),
        backoff_503_base_s=backoff_base,
        backoff_503_max_s=backoff_max,
        reserved_accounts=_env_reserved_accounts(),
        account_min_interval_s=account_min_intervals,
        account_concurrency_overrides=account_concurrency,
        batch_min_interval_s=batch_min_interval,
        batch_coalesce_ms=coalesce_ms,
        batch_coalesce_max_chars=coalesce_max_chars,
        batch_coalesce_max_items=coalesce_max_items,
        batch_text_anchor=os.environ.get("GPOOL_BATCH_TEXT_ANCHOR", "").rstrip(),
    )
    accounts = payload.get("accounts")
    preferred = str(payload.get("active") or "").strip()

    if isinstance(accounts, list) and accounts:
        for idx, item in enumerate(accounts):
            if not isinstance(item, dict):
                continue
            alias = str(item.get("alias") or f"acc{idx + 1}").strip()
            raw = str(item.get("cookie") or "").strip()
            psid, psidts, jar = _parse_cookie_input(raw)
            if psid:
                pool.add_slot(alias, psid, psidts, jar)
    else:
        cookie_raw = str(payload.get("cookie") or "").strip()
        psid_extra = str(payload.get("psidts") or "").strip()
        psid, psidts, jar = _parse_cookie_input(cookie_raw)
        if not psidts and psid_extra:
            psidts = psid_extra
        if psid:
            alias = preferred or "main"
            pool.add_slot(alias, psid, psidts, jar)
            preferred = alias
    for warn_msg in config_warnings:
        pool.record_config_warning(warn_msg)
    pool.validate_reserved_accounts()
    return pool, preferred


def _startup_failure_exit_code(status: str) -> int:
    """Return 10 only for confirmed auth/session failures; use 11 for transient/network/upstream errors."""
    return EXIT_AUTH_REQUIRED if status in _AUTH_FAILURE_STATUSES else EXIT_STARTUP_TRANSIENT


def _silence_runtime_loggers() -> None:
    """Disable stdlib logging sinks so background prewarm/failover never corrupts the TUI."""
    logging.disable(logging.CRITICAL)


async def _serve(port: int, payload: dict, *, no_tui: bool = False) -> int:
    token = str(payload.get("token") or "").strip()
    if not BEARER_RE.fullmatch(token):
        print("Invalid 64-hex bearer token.", file=sys.stderr, flush=True)
        return 2

    pool, preferred = _build_pool_from_payload(port, payload)
    if not pool.slots:
        print("SESSION_STATUS=missing_psid", flush=True)
        return EXIT_AUTH_REQUIRED

    status = await pool.activate_initial(preferred)
    if status != "active":
        print(f"SESSION_STATUS={status}", flush=True)
        await pool.close()
        return _startup_failure_exit_code(status)

    app = create_app(token=token, service=pool)
    limit_concurrency = _env_int("GPOOL_LIMIT_CONCURRENCY", 64, low=16, high=512)
    config = uvicorn.Config(
        app,
        host=HOST,
        port=port,
        http=H11Protocol,
        ws="none",
        lifespan="off",
        proxy_headers=False,
        access_log=False,
        log_config=None,
        timeout_graceful_shutdown=3,
        limit_concurrency=limit_concurrency,
    )
    server = uvicorn.Server(config)

    use_tui = (not no_tui) and bool(payload.get("tui", True)) and sys.stdout.isatty()
    tui = DashboardTUI(pool, server, token=token) if use_tui else None
    if not use_tui:
        models = [m.model_name for m in (pool.client.list_models() or []) if m.is_available]
        print(
            f"Listening on {HOST}:{port}. Active: {pool.active_alias} ({len(pool.slots)} slots). "
            f"Session status is active. Models: {', '.join(models)}",
            flush=True,
        )

    async def _prewarm_after_listen() -> None:
        try:
            while not server.started and not server.should_exit:
                await asyncio.sleep(0.05)
            if not server.should_exit:
                pool.start_background_prewarm(stagger_s=1.5)
        except asyncio.CancelledError:
            pass

    tui_task = asyncio.create_task(tui.run()) if tui is not None else None
    prewarm_starter = asyncio.create_task(_prewarm_after_listen())
    try:
        await server.serve()
        if tui is not None and tui.exit_action == "add_refresh":
            if tui.exit_target_alias:
                _write_renew_target(tui.exit_target_alias)
            return EXIT_ADD_REFRESH
        if tui is not None and tui.exit_action == "remove":
            # Pure in-memory contract: only hand the alias back to the launcher, which confirms and deletes on disk.
            if tui.exit_target_alias:
                _write_remove_target(tui.exit_target_alias)
            return EXIT_REMOVE_ACCOUNT
        return 0
    finally:
        if not prewarm_starter.done():
            prewarm_starter.cancel()
            try:
                await prewarm_starter
            except BaseException:
                pass
        if tui is not None:
            tui.stop()
        if tui_task is not None:
            try:
                await tui_task
            except BaseException:
                pass
        await pool.close()


def main() -> int:
    _silence_runtime_loggers()
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=48963)
    parser.add_argument("--offline-probe", action="store_true")
    parser.add_argument("--no-tui", action="store_true")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        return 2

    if args.offline_probe:
        return asyncio.run(_run_offline_probe())

    stdin = sys.stdin
    if stdin is not None and stdin.isatty():
        # Launched by hand (e.g. .venv\Scripts\gpool.exe): never block on readline() in front of a blank screen.
        try:
            print(INTERACTIVE_ENTRY_HINT, end="", file=sys.stderr, flush=True)
        except UnicodeError:
            ascii_hint = "".join(ln for ln in INTERACTIVE_ENTRY_HINT.splitlines(keepends=True) if ln.isascii())
            try:
                print(ascii_hint, end="", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        except (OSError, ValueError):
            pass
        return EXIT_USAGE

    raw_line = sys.stdin.readline()
    if not raw_line:
        return 2
    try:
        payload = json.loads(raw_line)
    except ValueError:
        return 2
    finally:
        raw_line = ""

    try:
        return asyncio.run(_serve(args.port, payload, no_tui=args.no_tui))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
