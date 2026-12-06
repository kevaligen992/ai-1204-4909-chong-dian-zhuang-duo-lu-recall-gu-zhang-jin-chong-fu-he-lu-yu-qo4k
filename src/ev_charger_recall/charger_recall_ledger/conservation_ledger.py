"""Candidate set conservation verification and cross-module rejection ledger builder."""

from __future__ import annotations

import time
import uuid

from ev_charger_recall.charger_recall_ledger.contracts import (
    ConservationCheckResult,
    RecallLedgerRecord,
    RejectedStationTicket,
)
from ev_charger_recall.charging_eta_scorer.contracts import ChargingEtaBatch
from ev_charger_recall.connector_compat_gate.contracts import ConnectorCompatBatch
from ev_charger_recall.core.grid_state_db import compute_stable_digest
from ev_charger_recall.grid_load_throttler.contracts import GridThrottleSnapshot
from ev_charger_recall.pile_fault_barrier.contracts import FaultBarrierSnapshot
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    RecallChannelBundle,
)


def verify_candidate_conservation(
    recalled_ids: tuple[str, ...],
    playable_ids: tuple[str, ...],
    rejected_ids: tuple[str, ...],
) -> ConservationCheckResult:
    """Verify exact disjoint partition: recalled == playable U rejected, playable & rejected == {}."""
    recalled_set = set(recalled_ids)
    playable_set = set(playable_ids)
    rejected_set = set(rejected_ids)

    overlap = sorted(playable_set & rejected_set)
    seen_union = playable_set | rejected_set
    missing = sorted(recalled_set - seen_union)
    extra = sorted(seen_union - recalled_set)

    # Also detect duplicate entries within playable or rejected lists
    dup_playable = len(playable_ids) != len(playable_set)
    dup_rejected = len(rejected_ids) != len(rejected_set)
    if dup_playable or dup_rejected:
        seen_all: set[str] = set()
        for sid in list(playable_ids) + list(rejected_ids):
            if sid in seen_all and sid not in overlap:
                overlap.append(sid)
            seen_all.add(sid)
        overlap = sorted(set(overlap))

    conserved = (
        not overlap
        and not missing
        and not extra
        and (len(playable_ids) + len(rejected_ids) == len(recalled_set))
    )
    return ConservationCheckResult(
        recalled_count=len(recalled_set),
        playable_count=len(playable_set),
        rejected_count=len(rejected_set),
        missing_ids=tuple(missing),
        duplicate_or_overlap_ids=tuple(overlap),
        extra_ids=tuple(extra),
        conserved=conserved,
    )


class ConservationLedgerBuilder:
    """Constructs tamper-evident recall and rejection conservation ledgers."""

    def build_record(
        self,
        query: DriverRecallQuery,
        recall_bundle: RecallChannelBundle,
        fault_snapshot: FaultBarrierSnapshot,
        throttle_snapshot: GridThrottleSnapshot,
        compat_batch: ConnectorCompatBatch,
        eta_batch: ChargingEtaBatch,
        created_at: int | None = None,
    ) -> RecallLedgerRecord:
        """Attribute every recalled station to either playable output or one rejection stage."""
        recalled_ids = tuple(sorted(set(recall_bundle.unique_station_ids)))
        playable_ids = tuple(rec.station_id for rec in eta_batch.recommendations)
        playable_set = set(playable_ids)

        rejected_tickets: list[RejectedStationTicket] = []
        breakdown: dict[str, int] = {
            "FAULT_BARRIER": 0,
            "GRID_THROTTLE": 0,
            "CONNECTOR_OOD": 0,
            "CONNECTOR_INCOMPATIBLE": 0,
        }

        for sid in recalled_ids:
            if sid in playable_set:
                continue

            fault_v = fault_snapshot.verdicts.get(sid)
            if fault_v is not None and fault_v.blocked:
                ticket = RejectedStationTicket(
                    station_id=sid,
                    rejection_stage="FAULT_BARRIER",
                    reason_code=fault_v.winning_action,
                    detail=fault_v.reason,
                    epoch_ref=fault_snapshot.fault_epoch,
                )
                rejected_tickets.append(ticket)
                breakdown["FAULT_BARRIER"] += 1
                continue

            throttle_v = throttle_snapshot.verdicts.get(sid)
            if throttle_v is not None and throttle_v.throttled:
                ticket = RejectedStationTicket(
                    station_id=sid,
                    rejection_stage="GRID_THROTTLE",
                    reason_code=throttle_v.tariff_band,
                    detail=throttle_v.reason,
                    epoch_ref=throttle_snapshot.throttle_epoch,
                )
                rejected_tickets.append(ticket)
                breakdown["GRID_THROTTLE"] += 1
                continue

            compat_v = compat_batch.verdicts.get(sid)
            if compat_v is not None and not compat_v.compatible:
                stage = "CONNECTOR_OOD" if compat_v.ood_rejected else "CONNECTOR_INCOMPATIBLE"
                ticket = RejectedStationTicket(
                    station_id=sid,
                    rejection_stage=stage,
                    reason_code=compat_v.decision_code,
                    detail=compat_v.reason,
                    epoch_ref=fault_snapshot.fault_epoch,
                )
                rejected_tickets.append(ticket)
                breakdown[stage] += 1
                continue

            # Fallback attribution if excluded by missing catalog metadata
            ticket = RejectedStationTicket(
                station_id=sid,
                rejection_stage="CONNECTOR_INCOMPATIBLE",
                reason_code="UPSTREAM_EXCLUDED",
                detail="excluded_before_eta_ranking",
                epoch_ref=fault_snapshot.fault_epoch,
            )
            rejected_tickets.append(ticket)
            breakdown["CONNECTOR_INCOMPATIBLE"] += 1

        rejected_ids = tuple(t.station_id for t in rejected_tickets)
        conservation = verify_candidate_conservation(
            recalled_ids=recalled_ids,
            playable_ids=playable_ids,
            rejected_ids=rejected_ids,
        )
        now_ts = int(time.time()) if created_at is None else int(created_at)
        ledger_id = f"LDG-{query.query_id}-{uuid.uuid4().hex[:8].upper()}"

        checksum_material = {
            "ledger_id": ledger_id,
            "query_id": query.query_id,
            "fault_epoch": fault_snapshot.fault_epoch,
            "throttle_epoch": throttle_snapshot.throttle_epoch,
            "fault_digest": fault_snapshot.fault_digest,
            "throttle_digest": throttle_snapshot.throttle_digest,
            "recalled": list(recalled_ids),
            "playable": list(playable_ids),
            "rejected": [t.to_dict() for t in rejected_tickets],
            "conserved": conservation.conserved,
        }
        checksum = compute_stable_digest(checksum_material)[:24]

        return RecallLedgerRecord(
            ledger_id=ledger_id,
            query_id=query.query_id,
            driver_id=query.driver_id,
            query_ts=query.query_ts,
            created_at=now_ts,
            fault_epoch=fault_snapshot.fault_epoch,
            throttle_epoch=throttle_snapshot.throttle_epoch,
            fault_digest=fault_snapshot.fault_digest,
            throttle_digest=throttle_snapshot.throttle_digest,
            recalled_station_ids=recalled_ids,
            playable_station_ids=playable_ids,
            rejected_tickets=tuple(rejected_tickets),
            rejection_breakdown=breakdown,
            conservation=conservation,
            record_checksum=checksum,
        )
