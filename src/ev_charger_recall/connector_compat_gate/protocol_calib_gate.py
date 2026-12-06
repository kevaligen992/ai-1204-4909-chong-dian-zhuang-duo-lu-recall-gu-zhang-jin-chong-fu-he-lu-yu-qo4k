"""Temperature-scaled softmax calibration and OOD legacy connector rejection."""

from __future__ import annotations

import math

from ev_charger_recall.connector_compat_gate.contracts import (
    CompatGateConfig,
    ConnectorCompatVerdict,
)
from ev_charger_recall.route_grid_retriever.contracts import StationCatalogEntry


def temperature_scaled_softmax(logits: dict[str, float], temperature: float) -> dict[str, float]:
    """Compute numerically stable temperature-scaled softmax over protocol logits."""
    if not logits:
        return {}
    temp = max(1e-6, float(temperature))
    scaled = {k: float(v) / temp for k, v in logits.items()}
    max_val = max(scaled.values())
    exps = {k: math.exp(val - max_val) for k, val in scaled.items()}
    total = sum(exps.values())
    if total <= 0.0:
        uniform = 1.0 / float(len(logits))
        return {k: uniform for k in logits}
    return {k: v / total for k, v in exps.items()}


def temperature_scaled_sigmoid(logit: float, temperature: float) -> float:
    """Compute numerically stable temperature-scaled logistic confidence."""
    temp = max(1e-6, float(temperature))
    scaled = max(-30.0, min(30.0, float(logit) / temp))
    return 1.0 / (1.0 + math.exp(-scaled))


def binary_normalized_entropy(prob: float) -> float:
    """Compute binary Shannon entropy normalized to [0.0, 1.0] (bits)."""
    p = min(1.0 - 1e-12, max(1e-12, float(prob)))
    return -(p * math.log2(p) + (1.0 - p) * math.log2(1.0 - p))


def normalized_shannon_entropy(probs: dict[str, float]) -> float:
    """Compute Shannon entropy normalized to [0.0, 1.0] for OOD uncertainty detection."""
    k = len(probs)
    if k <= 1:
        return 0.0
    entropy = 0.0
    for p in probs.values():
        if p > 1e-12:
            entropy -= p * math.log(p)
    max_ent = math.log(float(k))
    return min(1.0, max(0.0, entropy / max_ent))


class ProtocolCalibGateEngine:
    """Matches EV connector protocol/voltage and abstains on unknown or uncertain OOD plugs."""

    def __init__(self, config: CompatGateConfig) -> None:
        self.config = config
        self._known_set = frozenset(config.known_protocols)

    def evaluate_station(
        self,
        station: StationCatalogEntry,
        vehicle_protocol: str,
        vehicle_voltage_v: int,
    ) -> ConnectorCompatVerdict:
        """Run protocol taxonomy check, voltage window check, and calibrated OOD gating."""
        v_min, v_max = station.voltage_range_v

        # 1. Explicit OOD unknown / legacy protocol rejection
        if vehicle_protocol not in self._known_set:
            return ConnectorCompatVerdict(
                station_id=station.station_id,
                compatible=False,
                ood_rejected=True,
                decision_code="OOD_UNKNOWN_PROTOCOL",
                vehicle_protocol=vehicle_protocol,
                vehicle_voltage_v=vehicle_voltage_v,
                station_voltage_range_v=station.voltage_range_v,
                raw_softmax_prob=0.0,
                calibrated_confidence=0.0,
                normalized_entropy=1.0,
                reason=f"unknown_or_legacy_protocol:{vehicle_protocol}",
            )

        # 2. Hard hardware protocol presence check
        if vehicle_protocol not in station.protocols:
            return ConnectorCompatVerdict(
                station_id=station.station_id,
                compatible=False,
                ood_rejected=False,
                decision_code="PROTOCOL_UNSUPPORTED",
                vehicle_protocol=vehicle_protocol,
                vehicle_voltage_v=vehicle_voltage_v,
                station_voltage_range_v=station.voltage_range_v,
                raw_softmax_prob=0.0,
                calibrated_confidence=0.0,
                normalized_entropy=0.0,
                reason=f"station_lacks_connector:{vehicle_protocol}",
            )

        # 3. Voltage platform window check (e.g., 800V vehicle cannot use 400V-only AC/low-V stall)
        if not (v_min <= vehicle_voltage_v <= v_max):
            return ConnectorCompatVerdict(
                station_id=station.station_id,
                compatible=False,
                ood_rejected=False,
                decision_code="VOLTAGE_PLATFORM_MISMATCH",
                vehicle_protocol=vehicle_protocol,
                vehicle_voltage_v=vehicle_voltage_v,
                station_voltage_range_v=station.voltage_range_v,
                raw_softmax_prob=0.0,
                calibrated_confidence=0.0,
                normalized_entropy=0.0,
                reason=f"vehicle_{vehicle_voltage_v}V_outside_[{v_min},{v_max}]V",
            )

        # 4. Temperature-calibrated confidence & entropy OOD guard
        logits = station.connector_logits or {
            proto: (2.8 if proto in station.protocols else -2.0)
            for proto in self.config.known_protocols
        }
        proto_logit = float(logits.get(vehicle_protocol, -2.5))
        raw_p = temperature_scaled_sigmoid(proto_logit, temperature=1.0)
        cal_p = temperature_scaled_sigmoid(proto_logit, temperature=self.config.calibration_temperature)
        norm_ent = binary_normalized_entropy(cal_p)

        if cal_p < self.config.min_calibrated_confidence or norm_ent > self.config.max_normalized_entropy:
            return ConnectorCompatVerdict(
                station_id=station.station_id,
                compatible=False,
                ood_rejected=True,
                decision_code="OOD_LOW_CALIBRATED_CONFIDENCE",
                vehicle_protocol=vehicle_protocol,
                vehicle_voltage_v=vehicle_voltage_v,
                station_voltage_range_v=station.voltage_range_v,
                raw_softmax_prob=raw_p,
                calibrated_confidence=cal_p,
                normalized_entropy=norm_ent,
                reason=(
                    f"calibrated_conf={cal_p:.3f}<{self.config.min_calibrated_confidence:.2f}"
                    f"_or_entropy={norm_ent:.3f}>{self.config.max_normalized_entropy:.2f}"
                ),
            )

        return ConnectorCompatVerdict(
            station_id=station.station_id,
            compatible=True,
            ood_rejected=False,
            decision_code="COMPATIBLE_VERIFIED",
            vehicle_protocol=vehicle_protocol,
            vehicle_voltage_v=vehicle_voltage_v,
            station_voltage_range_v=station.voltage_range_v,
            raw_softmax_prob=raw_p,
            calibrated_confidence=cal_p,
            normalized_entropy=norm_ent,
            reason="protocol_voltage_and_calibrated_confidence_verified",
        )
