"""Data contracts for recall candidate conservation ledgers and atomic export receipts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RejectedStationTicket:
    """Audit ticket documenting why a recalled charging station was removed before delivery."""

    station_id: str
    rejection_stage: str
    reason_code: str
    detail: str
    epoch_ref: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "rejection_stage": self.rejection_stage,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "epoch_ref": self.epoch_ref,
        }


@dataclass(frozen=True)
class ConservationCheckResult:
    """Exact set-partition verification proving recalled == playable + rejected."""

    recalled_count: int
    playable_count: int
    rejected_count: int
    missing_ids: tuple[str, ...]
    duplicate_or_overlap_ids: tuple[str, ...]
    extra_ids: tuple[str, ...]
    conserved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "recalled_count": self.recalled_count,
            "playable_count": self.playable_count,
            "rejected_count": self.rejected_count,
            "missing_ids": list(self.missing_ids),
            "duplicate_or_overlap_ids": list(self.duplicate_or_overlap_ids),
            "extra_ids": list(self.extra_ids),
            "conserved": self.conserved,
        }


@dataclass(frozen=True)
class RecallLedgerRecord:
    """Immutable cross-module audit record persisted in SQLite WAL and exportable as JSON."""

    ledger_id: str
    query_id: str
    driver_id: str
    query_ts: int
    created_at: int
    fault_epoch: int
    throttle_epoch: int
    fault_digest: str
    throttle_digest: str
    recalled_station_ids: tuple[str, ...]
    playable_station_ids: tuple[str, ...]
    rejected_tickets: tuple[RejectedStationTicket, ...]
    rejection_breakdown: dict[str, int]
    conservation: ConservationCheckResult
    record_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ledger_id": self.ledger_id,
            "query_id": self.query_id,
            "driver_id": self.driver_id,
            "query_ts": self.query_ts,
            "created_at": self.created_at,
            "fault_epoch": self.fault_epoch,
            "throttle_epoch": self.throttle_epoch,
            "fault_digest": self.fault_digest,
            "throttle_digest": self.throttle_digest,
            "recalled_count": self.conservation.recalled_count,
            "playable_count": self.conservation.playable_count,
            "rejected_count": self.conservation.rejected_count,
            "conserved": self.conservation.conserved,
            "recalled_station_ids": list(self.recalled_station_ids),
            "playable_station_ids": list(self.playable_station_ids),
            "rejected_tickets": [t.to_dict() for t in self.rejected_tickets],
            "rejection_breakdown": dict(self.rejection_breakdown),
            "conservation": self.conservation.to_dict(),
            "record_checksum": self.record_checksum,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RecallLedgerRecord":
        """Reconstruct a persisted ledger record (used by idempotent retry replay)."""
        cons_raw = raw.get("conservation") if isinstance(raw.get("conservation"), dict) else {}
        tickets = tuple(
            RejectedStationTicket(
                station_id=str(t["station_id"]),
                rejection_stage=str(t["rejection_stage"]),
                reason_code=str(t.get("reason_code", "")),
                detail=str(t.get("detail", "")),
                epoch_ref=int(t.get("epoch_ref", 0)),
            )
            for t in raw.get("rejected_tickets", [])
        )
        conservation = ConservationCheckResult(
            recalled_count=int(raw.get("recalled_count", cons_raw.get("recalled_count", 0))),
            playable_count=int(raw.get("playable_count", cons_raw.get("playable_count", 0))),
            rejected_count=int(raw.get("rejected_count", cons_raw.get("rejected_count", 0))),
            missing_ids=tuple(cons_raw.get("missing_ids", [])),
            duplicate_or_overlap_ids=tuple(cons_raw.get("duplicate_or_overlap_ids", [])),
            extra_ids=tuple(cons_raw.get("extra_ids", [])),
            conserved=bool(raw.get("conserved", cons_raw.get("conserved", True))),
        )
        return cls(
            ledger_id=str(raw["ledger_id"]),
            query_id=str(raw["query_id"]),
            driver_id=str(raw.get("driver_id", "")),
            query_ts=int(raw["query_ts"]),
            created_at=int(raw.get("created_at", 0)),
            fault_epoch=int(raw.get("fault_epoch", 0)),
            throttle_epoch=int(raw.get("throttle_epoch", 0)),
            fault_digest=str(raw.get("fault_digest", "")),
            throttle_digest=str(raw.get("throttle_digest", "")),
            recalled_station_ids=tuple(raw.get("recalled_station_ids", [])),
            playable_station_ids=tuple(raw.get("playable_station_ids", [])),
            rejected_tickets=tickets,
            rejection_breakdown={k: int(v) for k, v in dict(raw.get("rejection_breakdown", {})).items()},
            conservation=conservation,
            record_checksum=str(raw.get("record_checksum", "")),
        )


@dataclass(frozen=True)
class LedgerIdempotencyReceipt:
    """Result of a retry-safe recall order ledger write keyed by query_id."""

    query_id: str
    ledger_id: str
    created: bool
    duplicate: bool
    retry_count: int
    idempotency_key: str
    record: RecallLedgerRecord

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "ledger_id": self.ledger_id,
            "created": self.created,
            "duplicate": self.duplicate,
            "retry_count": self.retry_count,
            "idempotency_key": self.idempotency_key,
            "ledger": self.record.to_dict(),
        }


@dataclass(frozen=True)
class LedgerExportReceipt:
    """Confirmation of an atomic JSON export on disk."""

    export_path: str
    record_count: int
    all_conserved: bool
    export_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "record_count": self.record_count,
            "all_conserved": self.all_conserved,
            "export_checksum": self.export_checksum,
        }
