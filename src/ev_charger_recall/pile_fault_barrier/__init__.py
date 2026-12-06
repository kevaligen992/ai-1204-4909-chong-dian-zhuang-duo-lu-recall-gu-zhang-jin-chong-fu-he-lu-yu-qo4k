"""M3: Pile fault/outage explicit priority arbitration and overlapping window barrier."""

from ev_charger_recall.pile_fault_barrier.contracts import (
    FaultBarrierSnapshot,
    FaultRuleRecord,
    MergedOutageWindow,
    StationFaultVerdict,
    TelemetryIngestReceipt,
)
from ev_charger_recall.pile_fault_barrier.service import PileFaultBarrierService
from ev_charger_recall.pile_fault_barrier.telemetry_guard import (
    TelemetryOrderingDecision,
    evaluate_telemetry_ordering,
    emergency_state_watermark,
)

__all__ = [
    "FaultBarrierSnapshot",
    "FaultRuleRecord",
    "MergedOutageWindow",
    "PileFaultBarrierService",
    "StationFaultVerdict",
    "TelemetryIngestReceipt",
    "TelemetryOrderingDecision",
    "emergency_state_watermark",
    "evaluate_telemetry_ordering",
]
