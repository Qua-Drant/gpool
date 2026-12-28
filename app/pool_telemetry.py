"""Request telemetry of the account pool: in-flight phases, request log, traffic buckets, and the status snapshot."""

from __future__ import annotations

import time
from typing import Any

from .gemini_service import SessionState


class PoolTelemetry:
    """Telemetry half of AccountPool, which creates every attribute used here in its ``__init__``."""

    def begin_request(self, req_id: str, model: str, account: str | None = None) -> str:
        acc = account or self.active_alias or "main"
        now = time.monotonic()
        self.traffic_timestamps.append(now)
        self.in_flight[req_id] = {
            "time": time.strftime("%H:%M:%S"),
            "account": acc,
            "model": model,
            "started_at": now,
            "slot_at": None,
            "first_token_at": None,
        }
        return acc

    def mark_slot_acquired(self, req_id: str, alias: str) -> None:
        """Record the account serving a request; the first slot grant ends its queue phase."""
        item = self.in_flight.get(req_id)
        if item is None:
            return
        item["account"] = alias
        if item.get("slot_at") is None:
            item["slot_at"] = time.monotonic()

    def mark_first_token(self, req_id: str) -> None:
        """Record when upstream first returned content; ends the waiting-for-first-token phase."""
        item = self.in_flight.get(req_id)
        if item is None or item.get("first_token_at") is not None:
            return
        now = time.monotonic()
        if item.get("slot_at") is None:
            item["slot_at"] = now
        item["first_token_at"] = now

    @staticmethod
    def _phase_split(item: dict[str, Any], now: float) -> tuple[str, float, float | None, float | None]:
        """Split a request's elapsed time into (phase, queue_s, ttft_s, output_s) up to ``now``."""
        start = item["started_at"]
        slot_at = item.get("slot_at")
        first_at = item.get("first_token_at")
        if slot_at is None:
            return "queue", now - start, None, None
        if first_at is None:
            return "ttft", slot_at - start, now - slot_at, None
        return "output", slot_at - start, first_at - slot_at, now - first_at

    def finish_request(
        self,
        req_id: str,
        *,
        method: str = "POST",
        path: str = "/v1/chat/completions",
        account: str,
        model: str,
        status_code: int,
        status_text: str,
        ttft_s: float | None,
        total_s: float | None,
        note: str = "",
        is_local_title: bool = False,
        tokens_est: int = 0,
        expected_error_epoch: int | None = None,
        wire_chars: int = 0,
    ) -> None:
        item = self.in_flight.pop(req_id, None)
        queue_s = wait_s = output_s = None
        if item is not None and item.get("slot_at") is not None:
            _, queue_s, wait_s, output_s = self._phase_split(item, time.monotonic())
        is_client_cancel = status_code == 499
        self.total_requests += 1
        ok = 200 <= status_code < 400
        if not ok and not is_client_cancel:
            self.failed_requests += 1
        if is_local_title:
            self.local_title_count += 1
        elif not is_client_cancel:
            if total_s is not None and total_s >= 0:
                self.global_latencies.append(total_s)
            if tokens_est > 0:
                self.token_events.append((time.monotonic(), tokens_est))
            if model and model != "-":
                m_low = model.lower()
                if "hydrogen" in m_low:
                    m_bucket = "Hydrogen"
                elif "neon" in m_low:
                    m_bucket = "Neon"
                elif "carbon" in m_low:
                    m_bucket = "Carbon"
                else:
                    m_bucket = model.split("-")[-1].capitalize()
                self.model_counts[m_bucket] = self.model_counts.get(m_bucket, 0) + 1
        slot = self.get_slot(account)
        if slot is not None and not is_local_title and not is_client_cancel:
            slot.service.record_outcome(total_s, ok)
            if ok:
                self.record_upstream_success(
                    account,
                    expected_error_epoch=expected_error_epoch,
                    model=model if model and model != "-" else "",
                )
                if self.fixture_port is None and slot.service.state is SessionState.ACTIVE:
                    slot.service.schedule_idle_quota_refresh(delay_s=5.0)
        self.append_log(
            method=method,
            path=path,
            account=account,
            model=model,
            status_code=status_code,
            status_text=status_text,
            ttft_s=ttft_s,
            latency_s=total_s,
            note=note,
            tokens_est=tokens_est,
            queue_s=queue_s,
            wait_s=wait_s,
            output_s=output_s,
            wire_chars=wire_chars,
        )

    def _in_flight_view(self, item: dict[str, Any], now: float) -> dict[str, Any]:
        phase, queue_s, ttft_s, output_s = self._phase_split(item, now)
        return {
            "time": item["time"],
            "account": item["account"],
            "model": item["model"],
            "elapsed_s": round(now - item["started_at"], 1),
            "phase": phase,
            "queue_s": round(queue_s, 1),
            "ttft_s": None if ttft_s is None else round(ttft_s, 1),
            "output_s": None if output_s is None else round(output_s, 1),
        }

    def append_log(
        self,
        *,
        method: str,
        path: str,
        account: str,
        model: str,
        status_code: int,
        status_text: str,
        latency_s: float | None = None,
        ttft_s: float | None = None,
        note: str = "",
        tokens_est: int = 0,
        queue_s: float | None = None,
        wait_s: float | None = None,
        output_s: float | None = None,
        wire_chars: int = 0,
    ) -> None:
        self.event_log.append({
            "time": time.strftime("%H:%M:%S"),
            "method": method,
            "path": path,
            "account": account,
            "model": model,
            "status_code": status_code,
            "status": status_text,
            "ttft_s": ttft_s,
            "total_s": latency_s,
            "note": note,
            "tokens_est": tokens_est,
            "queue_s": queue_s,
            "wait_s": wait_s,
            "output_s": output_s,
            "wire_chars": wire_chars,
        })

    def clear_logs(self) -> None:
        self.event_log.clear()
        self.last_notice = "已清空界面请求日志"

    def sparkline_buckets(self, buckets: int = 20, window_s: float = 60.0) -> list[int]:
        now = time.monotonic()
        cutoff = now - window_s
        step = window_s / buckets
        counts = [0] * buckets
        for ts in self.traffic_timestamps:
            if ts >= cutoff:
                idx = min(buckets - 1, max(0, int((ts - cutoff) / step)))
                counts[idx] += 1
        return counts

    def _p95_latency(self) -> float | None:
        if not self.global_latencies:
            return None
        ordered = sorted(self.global_latencies)
        idx = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
        return round(ordered[idx], 2)

    def snapshot(self, *, include_model_fields: bool = True) -> dict[str, Any]:
        now = time.monotonic()
        uptime_s = max(0, int(now - self.started_at))
        cutoff = now - 60.0
        global_rpm = sum(1 for ts in self.traffic_timestamps if ts >= cutoff)
        recent_tokens = sum(tkn for ts, tkn in self.token_events if ts >= cutoff)
        tokens_per_sec = round(recent_tokens / 60.0, 1) if recent_tokens > 0 else 0.0

        active_svc = self.active_service
        slot_badges = [s.status_badge() for s in self.slots]
        active_count = sum(1 for b in slot_badges if b == "ACTIVE")
        cooling_count = sum(1 for b in slot_badges if b == "COOL")
        expired_count = sum(1 for b in slot_badges if b == "EXPIRED")
        idle_count = sum(1 for b in slot_badges if b == "IDLE")
        auth_count = sum(1 for b in slot_badges if b == "AUTH")
        closed_count = sum(1 for b in slot_badges if b == "CLOSED")
        healthy_count = active_count + idle_count
        pool_health_pct = round((healthy_count / len(self.slots)) * 100.0, 1) if self.slots else 0.0

        all_lat = list(self.global_latencies) or [lat for s in self.slots for lat in s.service.latencies]
        avg_lat = round(sum(all_lat) / len(all_lat), 2) if all_lat else None
        p95_lat = self._p95_latency()
        err_rate = round((self.failed_requests / self.total_requests) * 100.0, 2) if self.total_requests > 0 else 0.0
        succ_rate = round(100.0 - err_rate, 2) if self.total_requests > 0 else 100.0

        total_slot_reqs = sum(s.service.total_requests for s in self.slots)
        active_healthy_n = max(1, active_count)

        accounts_out = []
        renew_aliases: list[str] = []
        for idx, (slot, badge) in enumerate(zip(self.slots, slot_badges), 1):
            svc = slot.service
            needs_renew, renew_reason = slot.effective_renew_state(badge)
            if needs_renew:
                renew_aliases.append(slot.alias)
            if total_slot_reqs > 0:
                share_pct = int(round((svc.total_requests / total_slot_reqs) * 100))
            elif badge == "ACTIVE":
                share_pct = int(round(100 / active_healthy_n)) if self.load_balance else (100 if slot.alias == self.active_alias else 0)
            else:
                share_pct = 0
            accounts_out.append({
                "index": idx,
                "alias": slot.alias,
                "is_active": slot.alias == self.active_alias,
                "status": badge,
                "tier": svc.tier_label or "",
                "tier_source": svc.tier_source,
                "tier_id": svc.tier_id,
                "tier_capacity": svc.tier_capacity,
                "models": svc.model_names(),
                "models_locked": svc.locked_model_names(),
                "model_fields": svc.model_fields() if include_model_fields else {},
                "quota": svc.quota_summary(),
                "rpm": svc.rpm(),
                "avg_latency_s": svc.avg_latency_s(),
                "success_rate": svc.success_rate(),
                "total_requests": svc.total_requests,
                "route_share_pct": share_pct,
                "active_generations": svc.active_generations,
                "max_concurrency": svc.max_concurrency,
                "min_interval_s": self.effective_min_interval_s(slot.alias),
                "cooldown_s": svc.cooldown_remaining_s(),
                "cooldown_reason": svc.cooldown_reason,
                "model_cooldowns": slot.active_model_cooldowns(now=now),
                "last_error": slot.last_error,
                "consecutive_upstream_errors": slot.consecutive_upstream_errors,
                "consecutive_503": slot.consecutive_503,
                "last_error_code": slot.last_error_code,
                "needs_renew": needs_renew,
                "renew_reason": renew_reason,
                "reserved": slot.alias in self.reserved_aliases,
            })

        total_model_hits = sum(self.model_counts.values())
        model_dist = (
            [
                {"name": name, "pct": int(round((cnt / total_model_hits) * 100))}
                for name, cnt in sorted(self.model_counts.items(), key=lambda kv: -kv[1])[:4]
            ]
            if total_model_hits > 0
            else []
        )

        keepalive_in_s = (
            max(0, int(active_svc.next_keepalive_at - now))
            if (active_svc and active_svc.next_keepalive_at > 0)
            else None
        )
        return {
            "status": "RUNNING" if (active_svc and active_svc.state is SessionState.ACTIVE) else "DEGRADED",
            "host": "127.0.0.1",
            "port": self.port,
            "uptime_s": uptime_s,
            "proxy": active_svc.local_proxy_label() if active_svc else "直连",
            "active_alias": self.active_alias,
            "active_accounts": active_count,
            "cooling_accounts": cooling_count,
            "expired_accounts": expired_count,
            "idle_accounts": idle_count,
            "authenticating_accounts": auth_count,
            "closed_accounts": closed_count,
            "total_accounts": len(self.slots),
            "renew_accounts": renew_aliases,
            "renew_needed_count": len(renew_aliases),
            "pool_health_pct": pool_health_pct,
            "auto_failover": self.auto_failover,
            "load_balance": self.load_balance,
            "failover_count": self.failover_count,
            "rpm": global_rpm,
            "tokens_per_sec": tokens_per_sec,
            "avg_latency_s": avg_lat,
            "p95_latency_s": p95_lat,
            "total_requests": self.total_requests,
            "failed_requests": self.failed_requests,
            "queued_requests": self._queued_total,
            "batch_min_interval_s": self.batch_min_interval_s,
            "batch_text_anchor_set": bool(self.batch_text_anchor),
            "reserved_accounts": sorted(self.reserved_aliases),
            "error_rate": err_rate,
            "success_rate": succ_rate,
            "local_title_count": self.local_title_count,
            "keepalive_in_s": keepalive_in_s,
            "active_quota": active_svc.quota_summary() if active_svc else {},
            "accounts": accounts_out,
            "model_distribution": model_dist,
            "sparkline_60s": self.sparkline_buckets(20, 60.0),
            "braille_60s": self.sparkline_buckets(60, 60.0),
            "in_flight": [self._in_flight_view(item, now) for item in self.in_flight.values()],
            "recent_logs": list(self.event_log)[-40:],
            "notice": self.last_notice,
        }
