"""Public service facade for SQLite WAL grid load throttling and cache invalidation."""

from __future__ import annotations

from typing import Any

from ev_charger_recall.core.grid_state_db import GridStateDatabase
from ev_charger_recall.grid_load_throttler.contracts import (
    FeederThrottleSchedule,
    GridThrottleSnapshot,
    ThrottleCacheTelemetry,
)
from ev_charger_recall.grid_load_throttler.feeder_quota_engine import FeederQuotaEngine


class GridLoadThrottlerService:
    """Persists grid feeder schedules in SQLite WAL and enforces peak-load quotas."""

    def __init__(
        self,
        db: GridStateDatabase,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        cfg = (policy or {}).get("grid_throttler", {})
        self._engine = FeederQuotaEngine(
            default_min_charge_kw=float(cfg.get("default_min_charge_kw", 30.0)),
            cache_bucket_seconds=int(cfg.get("cache_bucket_seconds", 60)),
            reserve_margin_kw=float(cfg.get("reserve_margin_kw", 15.0)),
        )

    def register_schedules(self, raw_schedules: list[dict[str, Any]]) -> tuple[int, str]:
        """Validate half-open throttle schedules, persist into SQLite WAL, and bump epoch."""
        validated = [FeederThrottleSchedule.from_dict(item) for item in raw_schedules]
        epoch, digest = self.db.upsert_grid_throttles([s.to_dict() for s in validated])
        self._engine.sync_epoch(epoch, digest)
        return epoch, digest

    def list_schedules(self, feeder_id: str | None = None) -> list[FeederThrottleSchedule]:
        """Load persisted feeder throttling schedules from SQLite WAL."""
        rows = self.db.list_grid_throttles(feeder_id=feeder_id)
        return [FeederThrottleSchedule.from_dict(r) for r in rows]

    def current_epoch(self) -> tuple[int, str]:
        """Return current (throttle_epoch, throttle_digest) from SQLite WAL."""
        return self.db.get_epoch("grid_throttler")

    def evaluate_stations(
        self,
        station_feeder_map: dict[str, str],
        query_ts: int,
        required_charge_kw: float,
    ) -> GridThrottleSnapshot:
        """Evaluate feeder peak-load quotas for candidate stations with epoch-keyed caching."""
        epoch, digest = self.current_epoch()
        schedules = self.list_schedules()
        verdicts = {}
        for sid, fid in sorted(station_feeder_map.items()):
            verdicts[sid] = self._engine.evaluate_feeder(
                station_id=sid,
                feeder_id=fid,
                query_ts=int(query_ts),
                required_charge_kw=float(required_charge_kw),
                schedules=schedules,
                throttle_epoch=epoch,
                throttle_digest=digest,
            )
        return GridThrottleSnapshot(
            query_ts=int(query_ts),
            throttle_epoch=epoch,
            throttle_digest=digest,
            verdicts=verdicts,
            cache_telemetry=self._engine.telemetry(),
        )

    def cache_telemetry(self) -> ThrottleCacheTelemetry:
        """Expose current cache hit/miss and epoch invalidation counts."""
        return self._engine.telemetry()
