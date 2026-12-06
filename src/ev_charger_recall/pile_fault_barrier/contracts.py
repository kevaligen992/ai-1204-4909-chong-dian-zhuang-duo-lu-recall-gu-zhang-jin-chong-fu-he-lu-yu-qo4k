"""Data contracts for pile fault priority arbitration and merged outage windows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FaultRuleRecord:
    """Single station/pile fault, maintenance, or derate rule with half-open active window."""

    rule_id: str
    station_id: str
    action: str
    severity: int
    start_ts: int
    end_ts: int
    updated_at: int
    reason: str
    derate_ratio: float = 1.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> FaultRuleRecord:
        start_ts = int(raw["start_ts"])
        end_ts = int(raw["end_ts"])
        if start_ts >= end_ts:
            raise ValueError(
                f"Fault rule {raw.get('rule_id')} has invalid half-open window [{start_ts}, {end_ts})"
            )
        ratio = float(raw.get("derate_ratio", 1.0))
        if not (0.0 < ratio <= 1.0):
            raise ValueError(f"Fault rule {raw.get('rule_id')} derate_ratio must be in (0, 1], got {ratio}")
        return cls(
            rule_id=str(raw["rule_id"]),
            station_id=str(raw["station_id"]),
            action=str(raw["action"]),
            severity=int(raw.get("severity", 50)),
            start_ts=start_ts,
            end_ts=end_ts,
            updated_at=int(raw.get("updated_at", start_ts)),
            reason=str(raw.get("reason", "")),
            derate_ratio=ratio,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "station_id": self.station_id,
            "action": self.action,
            "severity": self.severity,
            "derate_ratio": self.derate_ratio,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "updated_at": self.updated_at,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class MergedOutageWindow:
    """Contiguous half-open outage interval formed by merging overlapping or adjacent rules."""

    start_ts: int
    end_ts: int
    source_rule_ids: tuple[str, ...]

    @property
    def duration_seconds(self) -> int:
        return self.end_ts - self.start_ts

    def contains(self, query_ts: int) -> bool:
        return self.start_ts <= query_ts < self.end_ts

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "duration_seconds": self.duration_seconds,
            "source_rule_ids": list(self.source_rule_ids),
        }


@dataclass(frozen=True)
class StationFaultVerdict:
    """Arbitrated fault decision for one charging station at query_ts."""

    station_id: str
    blocked: bool
    winning_action: str
    winning_rule_id: str
    winning_priority: int
    effective_derate_ratio: float
    active_rule_ids: tuple[str, ...]
    merged_outage_windows: tuple[MergedOutageWindow, ...]
    merged_outage_seconds: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "blocked": self.blocked,
            "winning_action": self.winning_action,
            "winning_rule_id": self.winning_rule_id,
            "winning_priority": self.winning_priority,
            "effective_derate_ratio": round(self.effective_derate_ratio, 4),
            "active_rule_ids": list(self.active_rule_ids),
            "merged_outage_windows": [w.to_dict() for w in self.merged_outage_windows],
            "merged_outage_seconds": self.merged_outage_seconds,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FaultBarrierSnapshot:
    """Batch fault evaluation result stamped with SQLite WAL fault epoch and digest."""

    query_ts: int
    fault_epoch: int
    fault_digest: str
    verdicts: dict[str, StationFaultVerdict]

    def blocked_station_ids(self) -> tuple[str, ...]:
        return tuple(sorted(sid for sid, v in self.verdicts.items() if v.blocked))

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_ts": self.query_ts,
            "fault_epoch": self.fault_epoch,
            "fault_digest": self.fault_digest,
            "blocked_station_ids": list(self.blocked_station_ids()),
            "verdicts": {sid: v.to_dict() for sid, v in sorted(self.verdicts.items())},
        }


@dataclass(frozen=True)
class TelemetryIngestReceipt:
    """Audit receipt for a weak-network supplementary telemetry record intake."""

    event_id: str
    station_id: str
    observed_at: int
    received_at: int
    accepted: bool
    disposition: str
    reason_code: str
    reason: str
    watermark_ts: int
    current_winning_action: str
    current_blocked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "station_id": self.station_id,
            "observed_at": self.observed_at,
            "received_at": self.received_at,
            "accepted": self.accepted,
            "disposition": self.disposition,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "watermark_ts": self.watermark_ts,
            "current_winning_action": self.current_winning_action,
            "current_blocked": self.current_blocked,
        }
