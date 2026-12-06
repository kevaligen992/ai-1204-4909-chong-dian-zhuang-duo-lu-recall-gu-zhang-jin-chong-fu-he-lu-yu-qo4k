"""Ordering guard for late-arriving weak-network telemetry records.

Core invariant (INV-09): a telemetry record whose observation time is older than
the newest authoritative safety state must never rewrite a newer emergency
service shutdown. Delivery time (``received_at``) is irrelevant to ordering; only
the event/observation timestamp and the persisted state watermark decide.
"""

from __future__ import annotations

from dataclasses import dataclass

from ev_charger_recall.pile_fault_barrier.contracts import FaultRuleRecord, StationFaultVerdict

EMERGENCY_ACTION = "EMERGENCY_THERMAL_CUTOFF"

DISPOSITION_ACCEPTED = "ACCEPTED"
DISPOSITION_REJECTED_STALE_EMERGENCY = "REJECTED_STALE_TELEMETRY_NEWER_EMERGENCY"
DISPOSITION_REJECTED_STALE_OBSERVATION = "REJECTED_STALE_OBSERVATION"


@dataclass(frozen=True)
class TelemetryOrderingDecision:
    """Pure ordering verdict for one incoming telemetry record."""

    accepted: bool
    disposition: str
    reason_code: str
    reason: str
    watermark_ts: int

    def to_dict(self) -> dict[str, object]:
        return {
            "accepted": self.accepted,
            "disposition": self.disposition,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "watermark_ts": self.watermark_ts,
        }


def emergency_state_watermark(rules: list[FaultRuleRecord], station_id: str) -> int:
    """Newest authoritative timestamp carried by emergency cutoff rules.

    ``updated_at`` is the state-write/issuance time used by arbitration; it falls
    back to the window start for legacy records.
    """
    emergency = [
        r
        for r in rules
        if r.station_id == station_id and r.action == EMERGENCY_ACTION
    ]
    if not emergency:
        return 0
    return max(int(r.updated_at or r.start_ts) for r in emergency)


def evaluate_telemetry_ordering(
    *,
    station_id: str,
    observed_at: int,
    as_of_ts: int,
    rules: list[FaultRuleRecord],
    verdict: StationFaultVerdict | None,
    last_applied_observed_at: int | None = None,
) -> TelemetryOrderingDecision:
    """Decide whether a late telemetry record may be applied.

    A stale record is rejected when either:

    1. an emergency thermal cutoff is currently governing the station at
       ``as_of_ts`` and that emergency state is newer than the observation
       (the record must not rewrite the newer 紧急停服); or
    2. the observation is older than the newest already-applied telemetry
       watermark (monotonic event ordering).
    """
    observed_at = int(observed_at)
    as_of_ts = int(as_of_ts)
    watermark = emergency_state_watermark(rules, station_id)

    active_emergency = bool(
        verdict is not None
        and verdict.blocked
        and verdict.winning_action == EMERGENCY_ACTION
    )
    # Also recognise an active emergency rule directly even if a verdict object
    # was built with a different as_of by the caller.
    active_emergency_rule = any(
        r.station_id == station_id
        and r.action == EMERGENCY_ACTION
        and r.start_ts <= as_of_ts < r.end_ts
        for r in rules
    )
    if active_emergency or active_emergency_rule:
        emergency_ts = max(watermark, 0)
        if observed_at < emergency_ts:
            return TelemetryOrderingDecision(
                accepted=False,
                disposition=DISPOSITION_REJECTED_STALE_EMERGENCY,
                reason_code="STALE_TELEMETRY_CANNOT_OVERWRITE_NEWER_EMERGENCY",
                reason=(
                    f"telemetry observed_at={observed_at} is older than the active "
                    f"emergency cutoff state_ts={emergency_ts}; late record is quarantined "
                    "and the newer emergency shutdown is preserved"
                ),
                watermark_ts=emergency_ts,
            )
        # An observation at/after the emergency issuance is recorded as telemetry
        # evidence but cannot by itself clear the safety action; restoration always
        # flows through the clearance/adjudication entry.

    if last_applied_observed_at is not None and observed_at < int(last_applied_observed_at):
        return TelemetryOrderingDecision(
            accepted=False,
            disposition=DISPOSITION_REJECTED_STALE_OBSERVATION,
            reason_code="STALE_OBSERVATION_BEHIND_APPLIED_WATERMARK",
            reason=(
                f"observed_at={observed_at} older than applied telemetry "
                f"watermark={last_applied_observed_at}"
            ),
            watermark_ts=int(last_applied_observed_at),
        )

    return TelemetryOrderingDecision(
        accepted=True,
        disposition=DISPOSITION_ACCEPTED,
        reason_code="TELEMETRY_ORDERED_ACCEPTED",
        reason="observation is not older than authoritative state watermark",
        watermark_ts=max(watermark, int(last_applied_observed_at or 0)),
    )
