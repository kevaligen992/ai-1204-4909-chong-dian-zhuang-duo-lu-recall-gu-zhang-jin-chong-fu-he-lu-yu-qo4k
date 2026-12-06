"""Public service facade persisting conservation ledgers to SQLite WAL with atomic JSON export."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ev_charger_recall.charger_recall_ledger.conservation_ledger import (
    ConservationLedgerBuilder,
)
from ev_charger_recall.charger_recall_ledger.contracts import (
    LedgerExportReceipt,
    LedgerIdempotencyReceipt,
    RecallLedgerRecord,
)
from ev_charger_recall.charging_eta_scorer.contracts import ChargingEtaBatch
from ev_charger_recall.connector_compat_gate.contracts import ConnectorCompatBatch
from ev_charger_recall.core.grid_state_db import (
    GridStateDatabase,
    atomic_write_json,
    compute_stable_digest,
)
from ev_charger_recall.grid_load_throttler.contracts import GridThrottleSnapshot
from ev_charger_recall.pile_fault_barrier.contracts import FaultBarrierSnapshot
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    RecallChannelBundle,
)


class ChargerRecallLedgerService:
    """Records and exports cross-module EV recall candidate conservation ledgers."""

    def __init__(self, db: GridStateDatabase) -> None:
        self.db = db
        self._builder = ConservationLedgerBuilder()

    def record_pipeline_run(
        self,
        query: DriverRecallQuery,
        recall_bundle: RecallChannelBundle,
        fault_snapshot: FaultBarrierSnapshot,
        throttle_snapshot: GridThrottleSnapshot,
        compat_batch: ConnectorCompatBatch,
        eta_batch: ChargingEtaBatch,
        created_at: int | None = None,
        idempotent: bool = False,
        idempotency_key: str | None = None,
    ) -> RecallLedgerRecord:
        """Build, verify conservation, and persist a recall ledger record in SQLite WAL.

        When ``idempotent=True`` the write is keyed by the recall order id
        (``query.query_id``): a retry of the same 寻桩单 returns the original
        ledger record and never inserts a duplicate ledger row.
        """
        if idempotent:
            receipt = self.record_recall_order(
                query=query,
                recall_bundle=recall_bundle,
                fault_snapshot=fault_snapshot,
                throttle_snapshot=throttle_snapshot,
                compat_batch=compat_batch,
                eta_batch=eta_batch,
                created_at=created_at,
                idempotency_key=idempotency_key or "",
            )
            return receipt.record

        record = self._builder.build_record(
            query=query,
            recall_bundle=recall_bundle,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            compat_batch=compat_batch,
            eta_batch=eta_batch,
            created_at=created_at,
        )
        if not record.conservation.conserved:
            raise ValueError(
                f"Candidate conservation violated for {query.query_id}: {record.conservation.to_dict()}"
            )
        self.db.insert_ledger_record(record.to_dict())
        return record

    def record_pipeline_run_once(self, *args: Any, **kwargs: Any) -> RecallLedgerRecord:
        """Idempotent alias of :meth:`record_pipeline_run` for retry-safe recall entries."""
        kwargs["idempotent"] = True
        return self.record_pipeline_run(*args, **kwargs)

    def record_recall_order(
        self,
        query: DriverRecallQuery,
        recall_bundle: RecallChannelBundle,
        fault_snapshot: FaultBarrierSnapshot,
        throttle_snapshot: GridThrottleSnapshot,
        compat_batch: ConnectorCompatBatch,
        eta_batch: ChargingEtaBatch,
        created_at: int | None = None,
        idempotency_key: str = "",
    ) -> LedgerIdempotencyReceipt:
        """Record a recall order exactly once per ``query_id`` (retry-safe ledger)."""
        record = self._builder.build_record(
            query=query,
            recall_bundle=recall_bundle,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            compat_batch=compat_batch,
            eta_batch=eta_batch,
            created_at=created_at,
        )
        if not record.conservation.conserved:
            raise ValueError(
                f"Candidate conservation violated for {query.query_id}: {record.conservation.to_dict()}"
            )
        stored_payload, created, retry_count = self.db.persist_ledger_record_once(
            record.to_dict(),
            idempotency_key=idempotency_key,
        )
        original = RecallLedgerRecord.from_dict(stored_payload)
        return LedgerIdempotencyReceipt(
            query_id=query.query_id,
            ledger_id=original.ledger_id,
            created=created,
            duplicate=not created,
            retry_count=retry_count,
            idempotency_key=idempotency_key,
            record=original,
        )

    def get_recall_order(self, query_id: str) -> dict[str, Any] | None:
        """Return the idempotency registry row for a recall order, if recorded."""
        return self.db.get_recall_order_registry(str(query_id))

    def count_order_ledger_rows(self, query_id: str) -> int:
        """Count physical ledger rows for a recall order (must stay 1 under retries)."""
        return self.db.count_ledger_records_for_query(str(query_id))

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """Fetch recent recall ledger entries from SQLite WAL."""
        return self.db.list_ledger_records(limit=limit)

    def get_record(self, ledger_id: str) -> dict[str, Any] | None:
        """Fetch a single ledger entry by ID."""
        return self.db.get_ledger_record(ledger_id)

    def export_atomic_json(self, export_path: str | Path, limit: int = 50) -> LedgerExportReceipt:
        """Atomically export persisted recall ledgers to JSON with integrity checksum."""
        records = self.list_recent(limit=limit)
        all_conserved = all(bool(r.get("conserved")) for r in records)
        payload = {
            "schema": "ev_charger_recall.conservation_ledger.v1",
            "record_count": len(records),
            "all_conserved": all_conserved,
            "records": records,
        }
        checksum = compute_stable_digest(payload)[:24]
        payload["export_checksum"] = checksum
        written_path = atomic_write_json(export_path, payload)
        return LedgerExportReceipt(
            export_path=str(written_path),
            record_count=len(records),
            all_conserved=all_conserved,
            export_checksum=checksum,
        )
