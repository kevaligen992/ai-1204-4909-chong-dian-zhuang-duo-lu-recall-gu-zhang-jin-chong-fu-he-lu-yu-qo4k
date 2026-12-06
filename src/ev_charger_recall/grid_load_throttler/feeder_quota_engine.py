"""Half-open feeder quota enforcement and epoch-fingerprinted cache invalidation."""

from __future__ import annotations

import hashlib
import json

from ev_charger_recall.grid_load_throttler.contracts import (
    FeederThrottleSchedule,
    FeederThrottleVerdict,
    ThrottleCacheTelemetry,
)


def is_in_half_open_window(query_ts: int, start_ts: int, end_ts: int) -> bool:
    """Evaluate strict half-open membership start_ts <= query_ts < end_ts."""
    return start_ts <= query_ts < end_ts


def build_throttle_fingerprint(
    feeder_id: str,
    query_ts: int,
    bucket_seconds: int,
    required_charge_kw: float,
    throttle_epoch: int,
    throttle_digest: str,
    reserve_margin_kw: float,
    active_schedule_ids: tuple[str, ...] = (),
) -> str:
    """Compute a deterministic cache key sensitive to policy epoch, active windows, and feeder load."""
    bucket = query_ts // max(1, int(bucket_seconds))
    material = {
        "feeder_id": feeder_id,
        "ts_bucket": bucket,
        "active_schedule_ids": list(active_schedule_ids),
        "required_kw": round(float(required_charge_kw), 2),
        "throttle_epoch": int(throttle_epoch),
        "throttle_digest": str(throttle_digest),
        "reserve_margin_kw": round(float(reserve_margin_kw), 2),
    }
    raw = json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


class FeederQuotaEngine:
    """Evaluates half-open feeder kW & stall quotas with automatic epoch-based cache purging."""

    def __init__(
        self,
        default_min_charge_kw: float = 30.0,
        cache_bucket_seconds: int = 60,
        reserve_margin_kw: float = 15.0,
    ) -> None:
        self.default_min_charge_kw = float(default_min_charge_kw)
        self.cache_bucket_seconds = max(1, int(cache_bucket_seconds))
        self.reserve_margin_kw = max(0.0, float(reserve_margin_kw))
        self._cache: dict[str, tuple[bool, float, int, str, str, str]] = {}
        self._last_epoch: int = -1
        self._last_digest: str = ""
        self._hits: int = 0
        self._misses: int = 0
        self._invalidations: int = 0

    def sync_epoch(self, throttle_epoch: int, throttle_digest: str) -> bool:
        """Purge cached feeder verdicts whenever the SQLite WAL throttle epoch/digest changes."""
        if self._last_epoch != -1 and (
            throttle_epoch != self._last_epoch or throttle_digest != self._last_digest
        ):
            self._cache.clear()
            self._invalidations += 1
            self._last_epoch = throttle_epoch
            self._last_digest = throttle_digest
            return True
        self._last_epoch = throttle_epoch
        self._last_digest = throttle_digest
        return False

    def evaluate_feeder(
        self,
        station_id: str,
        feeder_id: str,
        query_ts: int,
        required_charge_kw: float,
        schedules: list[FeederThrottleSchedule],
        throttle_epoch: int,
        throttle_digest: str,
    ) -> FeederThrottleVerdict:
        """Check whether a feeder can admit a charging session at query_ts."""
        self.sync_epoch(throttle_epoch, throttle_digest)
        effective_req_kw = max(self.default_min_charge_kw, float(required_charge_kw))
        active_windows = [
            sch for sch in schedules
            if sch.feeder_id == feeder_id and is_in_half_open_window(query_ts, sch.start_ts, sch.end_ts)
        ]
        active_ids = tuple(sorted(sch.schedule_id for sch in active_windows))
        fp = build_throttle_fingerprint(
            feeder_id=feeder_id,
            query_ts=query_ts,
            bucket_seconds=self.cache_bucket_seconds,
            required_charge_kw=effective_req_kw,
            throttle_epoch=throttle_epoch,
            throttle_digest=throttle_digest,
            reserve_margin_kw=self.reserve_margin_kw,
            active_schedule_ids=active_ids,
        )

        cached = self._cache.get(fp)
        if cached is not None:
            self._hits += 1
            throttled, avail_kw, rem_stalls, sched_id, band, reason = cached
            return FeederThrottleVerdict(
                station_id=station_id,
                feeder_id=feeder_id,
                throttled=throttled,
                available_kw=avail_kw,
                remaining_stall_quota=rem_stalls,
                matched_schedule_id=sched_id,
                tariff_band=band,
                cache_fingerprint=fp,
                served_from_cache=True,
                reason=reason,
            )

        self._misses += 1
        if not active_windows:
            result = (False, 9999.0, 999, "", "OFF_PEAK_OPEN", "no_active_feeder_throttle")
        else:
            # Select the strictest overlapping feeder quota (minimum available headroom)
            evaluated = []
            for sch in active_windows:
                avail_kw = max(0.0, sch.feeder_cap_kw - sch.current_load_kw - self.reserve_margin_kw)
                rem_stalls = max(0, sch.max_concurrent_stalls - sch.active_stalls)
                kw_blocked = avail_kw < effective_req_kw
                stall_blocked = rem_stalls <= 0
                is_blocked = kw_blocked or stall_blocked
                if kw_blocked and stall_blocked:
                    reason = "feeder_kw_and_stall_quota_exhausted"
                elif kw_blocked:
                    reason = "feeder_kw_headroom_below_required"
                elif stall_blocked:
                    reason = "feeder_concurrent_stall_quota_full"
                else:
                    reason = "feeder_within_quota"
                evaluated.append((is_blocked, avail_kw, rem_stalls, sch.schedule_id, sch.tariff_band, reason))
            evaluated.sort(key=lambda item: (not item[0], item[1], item[2], item[3]))
            result = evaluated[0]

        self._cache[fp] = result
        throttled, avail_kw, rem_stalls, sched_id, band, reason = result
        return FeederThrottleVerdict(
            station_id=station_id,
            feeder_id=feeder_id,
            throttled=throttled,
            available_kw=avail_kw,
            remaining_stall_quota=rem_stalls,
            matched_schedule_id=sched_id,
            tariff_band=band,
            cache_fingerprint=fp,
            served_from_cache=False,
            reason=reason,
        )

    def telemetry(self) -> ThrottleCacheTelemetry:
        return ThrottleCacheTelemetry(
            cache_hits=self._hits,
            cache_misses=self._misses,
            epoch_invalidations=self._invalidations,
            active_entries=len(self._cache),
            last_seen_epoch=self._last_epoch,
            last_seen_digest=self._last_digest,
        )
