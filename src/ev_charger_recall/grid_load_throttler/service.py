"""Public service facade for SQLite WAL grid load throttling and cache invalidation."""

from __future__ import annotations

from typing import Any

from ev_charger_recall.core.grid_state_db import GridStateDatabase
from ev_charger_recall.grid_load_throttler.concurrency import (
    StaleThrottlePlanError,
    evaluate_plan_write,
    newest_concurrent_plan,
)
from ev_charger_recall.grid_load_throttler.contracts import (
    FeederThrottleSchedule,
    GridThrottleSnapshot,
    ThrottleCacheTelemetry,
    ThrottleCasResult,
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

    def submit_schedule_update(
        self,
        raw_schedule: dict[str, Any],
        expected_version: int | None = None,
        expected_updated_at: int | None = None,
        raise_on_conflict: bool = False,
    ) -> ThrottleCasResult:
        """Concurrency-safe plan write with optimistic version CAS and stale-plan guard.

        A plan issued earlier (older ``updated_at``) that arrives after a newer
        limit result is rejected and the stored newer result is preserved.
        When ``raise_on_conflict`` is true, a rejected write raises
        :class:`StaleThrottlePlanError`; otherwise a ``ThrottleCasResult`` with
        ``applied=False`` is returned.
        """
        validated = FeederThrottleSchedule.from_dict(raw_schedule)
        item = validated.to_dict()
        # The SQLite CAS transaction re-evaluates the ordering rule under the
        # process write lock; the pure helper in concurrency.py mirrors it.
        outcome = self.db.cas_upsert_grid_throttle(
            item=item,
            expected_version=expected_version,
            expected_updated_at=expected_updated_at,
        )
        result = ThrottleCasResult(
            schedule_id=outcome["schedule_id"],
            applied=bool(outcome["applied"]),
            reason_code=str(outcome["reason_code"]),
            version=int(outcome["version"]),
            throttle_epoch=int(outcome["epoch"]),
            throttle_digest=str(outcome["digest"]),
            current=outcome.get("current"),
        )
        if result.applied:
            self._engine.sync_epoch(result.throttle_epoch, result.throttle_digest)
        elif raise_on_conflict:
            decision = evaluate_plan_write(
                result.schedule_id,
                current_exists=result.current is not None,
                current_version=result.version,
                current_updated_at=int((result.current or {}).get("updated_at", 0)),
                incoming_updated_at=int(item["updated_at"]),
                expected_version=expected_version,
                expected_updated_at=expected_updated_at,
            )
            raise StaleThrottlePlanError(decision)
        return result

    def submit_schedule_updates(
        self,
        raw_schedules: list[dict[str, Any]],
        expected_versions: dict[str, int] | None = None,
    ) -> list[ThrottleCasResult]:
        """Apply a batch of concurrent plan updates through the CAS guard."""
        expected_versions = expected_versions or {}
        results: list[ThrottleCasResult] = []
        for raw in raw_schedules:
            sid = str(raw.get("schedule_id", ""))
            results.append(
                self.submit_schedule_update(
                    raw,
                    expected_version=expected_versions.get(sid),
                )
            )
        return results

    @staticmethod
    def resolve_concurrent_plans(plans: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Return the newest plan among a concurrent batch (newer issuance wins)."""
        return newest_concurrent_plan(plans)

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
