"""Public service facade filtering fault/throttle-clean stations through connector OOD gating."""

from __future__ import annotations

from typing import Any

from ev_charger_recall.connector_compat_gate.contracts import (
    CompatGateConfig,
    ConnectorCompatBatch,
    ConnectorCompatVerdict,
)
from ev_charger_recall.connector_compat_gate.protocol_calib_gate import (
    ProtocolCalibGateEngine,
    normalized_shannon_entropy,
    temperature_scaled_softmax,
)
from ev_charger_recall.grid_load_throttler.contracts import GridThrottleSnapshot
from ev_charger_recall.pile_fault_barrier.contracts import FaultBarrierSnapshot
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)


class ConnectorCompatGateService:
    """Filters candidate stations using upstream fault/throttle state and calibrated OOD gating."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        self.config = CompatGateConfig.from_policy(policy)
        self._engine = ProtocolCalibGateEngine(self.config)

    def filter_candidates(
        self,
        query: DriverRecallQuery,
        candidate_station_ids: list[str] | tuple[str, ...],
        station_index: dict[str, StationCatalogEntry],
        fault_snapshot: FaultBarrierSnapshot,
        throttle_snapshot: GridThrottleSnapshot,
    ) -> ConnectorCompatBatch:
        """Evaluate connector compatibility only on stations surviving fault and throttle gates."""
        eligible: list[str] = []
        compat_rejected: list[str] = []
        ood_rejected: list[str] = []
        upstream_excluded: list[str] = []
        verdicts: dict[str, ConnectorCompatVerdict] = {}

        for sid in candidate_station_ids:
            fault_v = fault_snapshot.verdicts.get(sid)
            throttle_v = throttle_snapshot.verdicts.get(sid)
            if (fault_v is not None and fault_v.blocked) or (throttle_v is not None and throttle_v.throttled):
                upstream_excluded.append(sid)
                continue

            station = station_index.get(sid)
            if station is None:
                upstream_excluded.append(sid)
                continue

            verdict = self._engine.evaluate_station(
                station=station,
                vehicle_protocol=query.connector_protocol,
                vehicle_voltage_v=query.vehicle_voltage_v,
            )
            verdicts[sid] = verdict
            if verdict.compatible:
                eligible.append(sid)
            else:
                compat_rejected.append(sid)
                if verdict.ood_rejected:
                    ood_rejected.append(sid)

        return ConnectorCompatBatch(
            query_id=query.query_id,
            vehicle_protocol=query.connector_protocol,
            vehicle_voltage_v=query.vehicle_voltage_v,
            fault_epoch=fault_snapshot.fault_epoch,
            fault_digest=fault_snapshot.fault_digest,
            throttle_epoch=throttle_snapshot.throttle_epoch,
            throttle_digest=throttle_snapshot.throttle_digest,
            eligible_station_ids=tuple(eligible),
            compat_rejected_ids=tuple(compat_rejected),
            ood_rejected_ids=tuple(ood_rejected),
            upstream_excluded_ids=tuple(upstream_excluded),
            verdicts=verdicts,
        )

    def calibrate_logits(self, logits: dict[str, float]) -> dict[str, Any]:
        """Diagnostic helper exposing temperature-scaled probabilities and entropy."""
        cal_probs = temperature_scaled_softmax(logits, self.config.calibration_temperature)
        return {
            "temperature": self.config.calibration_temperature,
            "probabilities": {k: round(v, 6) for k, v in cal_probs.items()},
            "normalized_entropy": round(normalized_shannon_entropy(cal_probs), 6),
        }
