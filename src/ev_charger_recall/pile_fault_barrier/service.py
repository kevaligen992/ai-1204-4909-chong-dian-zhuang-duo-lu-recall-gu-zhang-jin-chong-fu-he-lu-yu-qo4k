"""Public service facade for pile fault rules backed by SQLite WAL epoch tracking."""

from __future__ import annotations

import uuid
from typing import Any

from ev_charger_recall.core.grid_state_db import GridStateDatabase
from ev_charger_recall.pile_fault_barrier.contracts import (
    FaultBarrierSnapshot,
    FaultRuleRecord,
    TelemetryIngestReceipt,
)
from ev_charger_recall.pile_fault_barrier.outage_arbitrator import (
    OutageArbitrator,
    merge_outage_intervals,
)
from ev_charger_recall.pile_fault_barrier.telemetry_guard import evaluate_telemetry_ordering


class PileFaultBarrierService:
    """Manages SQLite WAL fault rules and produces epoch-stamped fault barrier verdicts."""

    def __init__(
        self,
        db: GridStateDatabase,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        cfg = (policy or {}).get("fault_barrier", {})
        self._arbitrator = OutageArbitrator(
            priority_order=cfg.get("priority_order"),
            hard_block_actions=set(cfg["hard_block_actions"]) if "hard_block_actions" in cfg else None,
        )

    def register_rules(self, raw_rules: list[dict[str, Any]]) -> tuple[int, str]:
        """Validate half-open fault rules, persist into SQLite WAL, and advance fault epoch."""
        validated = [FaultRuleRecord.from_dict(item) for item in raw_rules]
        return self.db.upsert_fault_rules([r.to_dict() for r in validated])

    def remove_rule(self, rule_id: str) -> tuple[bool, int, str]:
        """Delete a fault rule and advance fault epoch if present."""
        return self.db.delete_fault_rule(rule_id)

    def list_rules(self, station_id: str | None = None) -> list[FaultRuleRecord]:
        """Load persisted fault rules from SQLite WAL."""
        rows = self.db.list_fault_rules(station_id=station_id)
        return [FaultRuleRecord.from_dict(r) for r in rows]

    def current_epoch(self) -> tuple[int, str]:
        """Return current (fault_epoch, fault_digest) from SQLite WAL."""
        return self.db.get_epoch("fault_barrier")

    def evaluate_stations(
        self,
        station_ids: list[str] | tuple[str, ...],
        query_ts: int,
    ) -> FaultBarrierSnapshot:
        """Evaluate active fault barriers for all requested stations at query_ts."""
        epoch, digest = self.current_epoch()
        all_rules = self.list_rules()
        verdicts = {}
        for sid in sorted(set(station_ids)):
            verdicts[sid] = self._arbitrator.evaluate_station(
                station_id=sid,
                rules=all_rules,
                query_ts=int(query_ts),
            )
        return FaultBarrierSnapshot(
            query_ts=int(query_ts),
            fault_epoch=epoch,
            fault_digest=digest,
            verdicts=verdicts,
        )

    def inspect_merged_outage(self, station_id: str) -> dict[str, Any]:
        """Return merged non-overlapping hard outage windows for a station."""
        rules = [
            r for r in self.list_rules(station_id=station_id)
            if r.action in self._arbitrator.hard_block_actions
        ]
        merged = merge_outage_intervals(rules)
        return {
            "station_id": station_id,
            "merged_window_count": len(merged),
            "total_outage_seconds": sum(w.duration_seconds for w in merged),
            "windows": [w.to_dict() for w in merged],
        }

    def ingest_telemetry_record(self, raw: dict[str, Any]) -> TelemetryIngestReceipt:
        """Ingest a (possibly weak-network-delayed) telemetry record with ordering guard.

        A late old telemetry record whose observation time predates a newer active
        emergency thermal cutoff is quarantined and never mutates the fault state;
        the newer emergency shutdown remains the governing verdict.
        """
        station_id = str(raw["station_id"])
        observed_at = int(raw["observed_at"])
        received_at = int(raw.get("received_at", observed_at))
        as_of_ts = int(raw.get("as_of_ts", received_at))
        event_id = str(raw.get("event_id") or f"TEL-{station_id}-{observed_at}-{uuid.uuid4().hex[:8].upper()}")

        rules = self.list_rules(station_id=station_id)
        verdict = self._arbitrator.evaluate_station(
            station_id=station_id,
            rules=rules,
            query_ts=as_of_ts,
        )
        last_applied = self.db.latest_telemetry_observed_at(station_id)
        decision = evaluate_telemetry_ordering(
            station_id=station_id,
            observed_at=observed_at,
            as_of_ts=as_of_ts,
            rules=rules,
            verdict=verdict,
            last_applied_observed_at=last_applied,
        )

        event_record = {
            "event_id": event_id,
            "station_id": station_id,
            "observed_at": observed_at,
            "received_at": received_at,
            "state": str(raw.get("state", "")),
            "disposition": decision.disposition,
            "reason_code": decision.reason_code,
            "reason": decision.reason,
            "raw": raw,
        }
        # Persist the audit row; the database serializes the full record as JSON.
        self.db.insert_telemetry_event(event_record)

        return TelemetryIngestReceipt(
            event_id=event_id,
            station_id=station_id,
            observed_at=observed_at,
            received_at=received_at,
            accepted=decision.accepted,
            disposition=decision.disposition,
            reason_code=decision.reason_code,
            reason=decision.reason,
            watermark_ts=decision.watermark_ts,
            current_winning_action=verdict.winning_action,
            current_blocked=verdict.blocked,
        )
