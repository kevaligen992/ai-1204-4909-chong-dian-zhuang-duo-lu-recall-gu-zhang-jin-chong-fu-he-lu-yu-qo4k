"""Data contracts for feeder peak-load half-open throttling and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FeederThrottleSchedule:
    """Grid feeder load-shedding rule active on half-open interval [start_ts, end_ts)."""

    schedule_id: str
    feeder_id: str
    start_ts: int
    end_ts: int
    feeder_cap_kw: float
    current_load_kw: float
    max_concurrent_stalls: int
    active_stalls: int
    tariff_band: str = "PEAK_SHEDDING"
    updated_at: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FeederThrottleSchedule:
        start_ts = int(raw["start_ts"])
        end_ts = int(raw["end_ts"])
        if start_ts >= end_ts:
            raise ValueError(
                f"Grid schedule {raw.get('schedule_id')} has invalid half-open window [{start_ts}, {end_ts})"
            )
        cap_kw = float(raw["feeder_cap_kw"])
        load_kw = float(raw["current_load_kw"])
        max_stalls = int(raw["max_concurrent_stalls"])
        active_stalls = int(raw["active_stalls"])
        if cap_kw <= 0.0 or load_kw < 0.0:
            raise ValueError(f"Grid schedule {raw.get('schedule_id')} has invalid power limits")
        if max_stalls < 0 or active_stalls < 0:
            raise ValueError(f"Grid schedule {raw.get('schedule_id')} has negative stall counts")
        return cls(
            schedule_id=str(raw["schedule_id"]),
            feeder_id=str(raw["feeder_id"]),
            start_ts=start_ts,
            end_ts=end_ts,
            feeder_cap_kw=cap_kw,
            current_load_kw=load_kw,
            max_concurrent_stalls=max_stalls,
            active_stalls=active_stalls,
            tariff_band=str(raw.get("tariff_band", "PEAK_SHEDDING")),
            updated_at=int(raw.get("updated_at", start_ts)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "feeder_id": self.feeder_id,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "feeder_cap_kw": self.feeder_cap_kw,
            "current_load_kw": self.current_load_kw,
            "max_concurrent_stalls": self.max_concurrent_stalls,
            "active_stalls": self.active_stalls,
            "tariff_band": self.tariff_band,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class FeederThrottleVerdict:
    """Grid throttling decision for a single station's upstream feeder."""

    station_id: str
    feeder_id: str
    throttled: bool
    available_kw: float
    remaining_stall_quota: int
    matched_schedule_id: str
    tariff_band: str
    cache_fingerprint: str
    served_from_cache: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "feeder_id": self.feeder_id,
            "throttled": self.throttled,
            "available_kw": round(self.available_kw, 3),
            "remaining_stall_quota": self.remaining_stall_quota,
            "matched_schedule_id": self.matched_schedule_id,
            "tariff_band": self.tariff_band,
            "cache_fingerprint": self.cache_fingerprint,
            "served_from_cache": self.served_from_cache,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ThrottleCacheTelemetry:
    """Diagnostic counters proving  epoch-keyed cache invalidation."""

    cache_hits: int
    cache_misses: int
    epoch_invalidations: int
    active_entries: int
    last_seen_epoch: int
    last_seen_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "epoch_invalidations": self.epoch_invalidations,
            "active_entries": self.active_entries,
            "last_seen_epoch": self.last_seen_epoch,
            "last_seen_digest": self.last_seen_digest,
        }


@dataclass(frozen=True)
class GridThrottleSnapshot:
    """Batch grid throttling verdict stamped with SQLite WAL throttle epoch and digest."""

    query_ts: int
    throttle_epoch: int
    throttle_digest: str
    verdicts: dict[str, FeederThrottleVerdict]
    cache_telemetry: ThrottleCacheTelemetry

    def throttled_station_ids(self) -> tuple[str, ...]:
        return tuple(sorted(sid for sid, v in self.verdicts.items() if v.throttled))

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_ts": self.query_ts,
            "throttle_epoch": self.throttle_epoch,
            "throttle_digest": self.throttle_digest,
            "throttled_station_ids": list(self.throttled_station_ids()),
            "cache_telemetry": self.cache_telemetry.to_dict(),
            "verdicts": {sid: v.to_dict() for sid, v in sorted(self.verdicts.items())},
        }


@dataclass(frozen=True)
class ThrottleCasResult:
    """Result of an optimistic-concurrency / stale-plan guarded schedule write."""

    schedule_id: str
    applied: bool
    reason_code: str
    version: int
    throttle_epoch: int
    throttle_digest: str
    current: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "applied": self.applied,
            "reason_code": self.reason_code,
            "version": self.version,
            "throttle_epoch": self.throttle_epoch,
            "throttle_digest": self.throttle_digest,
            "current": self.current,
        }
