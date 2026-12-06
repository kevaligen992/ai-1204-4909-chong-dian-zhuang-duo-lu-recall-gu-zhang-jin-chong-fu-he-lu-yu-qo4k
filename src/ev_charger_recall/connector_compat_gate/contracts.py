"""Data contracts for vehicle connector compatibility and temperature-calibrated OOD gating."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_KNOWN_PROTOCOLS: tuple[str, ...] = (
    "GB_T_2015_DC",
    "GB_T_2015_AC",
    "CCS2_DC",
    "CHADEMO_DC",
    "NACS_J3400",
)


@dataclass(frozen=True)
class CompatGateConfig:
    """Calibration temperature, OOD entropy thresholds, and known connector taxonomy."""

    calibration_temperature: float = 1.65
    min_calibrated_confidence: float = 0.52
    max_normalized_entropy: float = 0.78
    known_protocols: tuple[str, ...] = DEFAULT_KNOWN_PROTOCOLS

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> CompatGateConfig:
        cfg = (policy or {}).get("connector_gate", {})
        known = tuple(str(p) for p in cfg.get("known_protocols", DEFAULT_KNOWN_PROTOCOLS))
        return cls(
            calibration_temperature=max(0.1, float(cfg.get("calibration_temperature", 1.65))),
            min_calibrated_confidence=min(0.99, max(0.05, float(cfg.get("min_calibrated_confidence", 0.52)))),
            max_normalized_entropy=min(1.0, max(0.05, float(cfg.get("max_normalized_entropy", 0.78)))),
            known_protocols=known or DEFAULT_KNOWN_PROTOCOLS,
        )


@dataclass(frozen=True)
class ConnectorCompatVerdict:
    """Protocol, voltage, and calibrated OOD decision for one candidate station."""

    station_id: str
    compatible: bool
    ood_rejected: bool
    decision_code: str
    vehicle_protocol: str
    vehicle_voltage_v: int
    station_voltage_range_v: tuple[int, int]
    raw_softmax_prob: float
    calibrated_confidence: float
    normalized_entropy: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "compatible": self.compatible,
            "ood_rejected": self.ood_rejected,
            "decision_code": self.decision_code,
            "vehicle_protocol": self.vehicle_protocol,
            "vehicle_voltage_v": self.vehicle_voltage_v,
            "station_voltage_range_v": list(self.station_voltage_range_v),
            "raw_softmax_prob": round(self.raw_softmax_prob, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "normalized_entropy": round(self.normalized_entropy, 6),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ConnectorCompatBatch:
    """Filtered eligibility result carrying upstream fault/throttle epoch digests forward."""

    query_id: str
    vehicle_protocol: str
    vehicle_voltage_v: int
    fault_epoch: int
    fault_digest: str
    throttle_epoch: int
    throttle_digest: str
    eligible_station_ids: tuple[str, ...]
    compat_rejected_ids: tuple[str, ...]
    ood_rejected_ids: tuple[str, ...]
    upstream_excluded_ids: tuple[str, ...]
    verdicts: dict[str, ConnectorCompatVerdict]

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "vehicle_protocol": self.vehicle_protocol,
            "vehicle_voltage_v": self.vehicle_voltage_v,
            "fault_epoch": self.fault_epoch,
            "fault_digest": self.fault_digest,
            "throttle_epoch": self.throttle_epoch,
            "throttle_digest": self.throttle_digest,
            "eligible_station_ids": list(self.eligible_station_ids),
            "compat_rejected_ids": list(self.compat_rejected_ids),
            "ood_rejected_ids": list(self.ood_rejected_ids),
            "upstream_excluded_ids": list(self.upstream_excluded_ids),
            "verdicts": {sid: v.to_dict() for sid, v in sorted(self.verdicts.items())},
        }
