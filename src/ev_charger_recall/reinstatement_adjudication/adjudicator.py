"""Deterministic adjudication of weak-network delayed warnings after manual clearance.

The ruling encodes the system's safety-first trade-off between:

* **derate observation** (降功率限流观察待复检): prevents missed detection of a
  recurring thermal fault but lowers per-pile efficiency; and
* **full-power review-only** (凭人工撤障凭证满功率开放 + 复核告警): preserves
  efficiency but risks a secondary overheat.

The decision table is pure (no SQLite), deterministic, and policy-driven. The
service facade executes the proposed actions atomically-ish through the shared
WAL database and stamps the receipt.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ev_charger_recall.reinstatement_adjudication.contracts import (
    BASIS_CONDITIONAL_DERATE_OBSERVATION,
    BASIS_EMERGENCY_WITHOUT_CREDENTIAL,
    BASIS_DERATE_NO_CREDENTIAL,
    BASIS_FULL_POWER_CLEARANCE_REVIEW,
    BASIS_NONE_ACTIVE_EMERGENCY,
    ClearanceCredential,
    RestorationBasis,
    RULING_DERATE_OBSERVATION,
    RULING_DERATE_WITHOUT_CREDENTIAL,
    RULING_EMERGENCY_FROM_WARNING,
    RULING_FULL_POWER_REVIEW,
    RULING_HOLD_EMERGENCY,
    RULING_LABEL_ZH,
    SCOPE_DERATED_OBSERVATION,
    SCOPE_FULL,
    SCOPE_NONE,
    SupplementaryWarning,
)
from ev_charger_recall.pile_fault_barrier.contracts import FaultRuleRecord, StationFaultVerdict
from ev_charger_recall.pile_fault_barrier.telemetry_guard import emergency_state_watermark

DEFAULT_HIGH_THERMAL_CODES: frozenset[str] = frozenset(
    {
        "THERMAL_RISK_DELAYED",
        "THERMAL_WARNING",
        "CABINET_OVER_TEMP_WARNING",
        "WEAK_NETWORK_THERMAL_ALERT",
        "OVERTEMPERATURE_DELAYED",
    }
)
HIGH_SEVERITY_TOKENS: frozenset[str] = frozenset({"HIGH", "CRITICAL", "P1", "P0"})


@dataclass(frozen=True)
class AdjudicationDecision:
    """Pure ruling result plus the actions the service should persist."""

    ruling: str
    ruling_label_zh: str
    basis: RestorationBasis
    restored: bool
    full_power_restored: bool
    blocked: bool
    effective_derate_ratio: float
    reasons: tuple[str, ...]
    proposed_actions: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    guard_info: dict[str, Any] = field(default_factory=dict)
    warning_disposition: str = "ADJUDICATED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling": self.ruling,
            "ruling_label_zh": self.ruling_label_zh,
            "basis": self.basis.to_dict(),
            "restored": self.restored,
            "full_power_restored": self.full_power_restored,
            "blocked": self.blocked,
            "effective_derate_ratio": self.effective_derate_ratio,
            "reasons": list(self.reasons),
            "proposed_actions": list(self.proposed_actions),
            "guard_info": dict(self.guard_info),
            "warning_disposition": self.warning_disposition,
        }


class ReinstatementAdjudicator:
    """Policy-driven deterministic decision table for clearance + late warning cases."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        cfg = (policy or {}).get("reinstatement_adjudication", {})
        self.observation_derate_ratio = float(cfg.get("observation_derate_ratio", 0.5))
        if not (0.0 < self.observation_derate_ratio <= 1.0):
            raise ValueError("observation_derate_ratio must be in (0, 1]")
        self.observation_window_seconds = int(cfg.get("observation_window_seconds", 4 * 3600))
        self.reinspection_due_seconds = int(cfg.get("reinspection_due_seconds", 24 * 3600))
        self.emergency_hold_seconds = int(cfg.get("emergency_hold_seconds", 2 * 3600))
        self.high_severity_level = int(cfg.get("high_severity_level", 70))
        self.thermal_temp_threshold_c = float(cfg.get("thermal_temp_threshold_c", 60.0))
        codes = cfg.get("high_thermal_warning_codes")
        self.high_thermal_codes = frozenset(str(c) for c in codes) if codes else DEFAULT_HIGH_THERMAL_CODES

    def is_thermal_high(self, warning: SupplementaryWarning) -> bool:
        """Classify whether the delayed warning carries a recurring thermal hazard."""
        if warning.thermal_correlated is not None:
            thermal = bool(warning.thermal_correlated)
        else:
            thermal = warning.warning_code in self.high_thermal_codes
        if warning.temperature_c is not None and warning.temperature_c >= self.thermal_temp_threshold_c:
            thermal = True
        high_severity = (
            warning.severity in HIGH_SEVERITY_TOKENS
            or warning.severity_level >= self.high_severity_level
        )
        if warning.warning_code in self.high_thermal_codes and high_severity:
            return True
        return bool(thermal and high_severity)

    def adjudicate(
        self,
        *,
        station_id: str,
        as_of_ts: int,
        warning: SupplementaryWarning | None,
        credential: ClearanceCredential | None,
        rules: list[FaultRuleRecord],
        verdict: StationFaultVerdict | None,
    ) -> AdjudicationDecision:
        """Run the decision table for one reinstatement case."""
        as_of_ts = int(as_of_ts)
        reasons: list[str] = []
        guard: dict[str, Any] = {
            "as_of_ts": as_of_ts,
            "emergency_watermark_ts": emergency_state_watermark(rules, station_id),
        }
        if warning is not None:
            guard.update(
                {
                    "warning_id": warning.warning_id,
                    "warning_observed_at": warning.observed_at,
                    "warning_received_at": warning.received_at,
                    "warning_delay_seconds": warning.delay_seconds,
                    "thermal_high": self.is_thermal_high(warning),
                }
            )

        credential_valid = bool(credential is not None and credential.is_valid_at(as_of_ts))
        guard["credential_id"] = credential.credential_id if credential else None
        guard["credential_valid_at_as_of"] = credential_valid
        if credential is not None and not credential_valid:
            reasons.append("clearance_credential_missing_unverified_or_expired")

        # Branch 0: a newer active emergency cutoff governs the station.
        # Manual clearance and a late warning cannot downgrade it (INV-01/INV-09).
        active_emergency = bool(
            verdict is not None
            and verdict.blocked
            and verdict.winning_action == "EMERGENCY_THERMAL_CUTOFF"
        ) or any(
            r.station_id == station_id
            and r.action == "EMERGENCY_THERMAL_CUTOFF"
            and r.start_ts <= as_of_ts < r.end_ts
            for r in rules
        )
        if active_emergency:
            reasons.append(
                "active_emergency_thermal_cutoff_precedence_overrides_clearance_and_late_warning"
            )
            if warning is not None:
                reasons.append("late_warning_recorded_as_review_evidence_but_state_unchanged")
            basis = RestorationBasis(
                code=BASIS_NONE_ACTIVE_EMERGENCY,
                label_zh=(
                    "复服口径：站点存在较新的活跃紧急停服（EMERGENCY_THERMAL_CUTOFF），"
                    "人工撤障凭证与晚到预警均不得改写该停服；本次不予复服，维持紧急停服，"
                    "待急停解除并复检合格后再按撤障流程复服。"
                ),
                restoration_scope=SCOPE_NONE,
                effective_derate_ratio=0.0,
                criterion=(
                    "active EMERGENCY_THERMAL_CUTOFF at as_of_ts dominates manual clearance "
                    "and supplementary warnings by explicit priority and event ordering"
                ),
                required_before_full_restore=("EMERGENCY_RULE_CLOSED", "REINSPECTION_PASSED"),
            )
            actions: list[dict[str, Any]] = []
            if warning is not None:
                actions.append(self._alert_action(warning, credential, severity="CRITICAL"))
            return AdjudicationDecision(
                ruling=RULING_HOLD_EMERGENCY,
                ruling_label_zh=RULING_LABEL_ZH[RULING_HOLD_EMERGENCY],
                basis=basis,
                restored=False,
                full_power_restored=False,
                blocked=True,
                effective_derate_ratio=0.0,
                reasons=tuple(reasons),
                proposed_actions=tuple(actions),
                guard_info=guard,
                warning_disposition="ATTACHED_TO_ACTIVE_EMERGENCY",
            )

        thermal_high = bool(warning is not None and self.is_thermal_high(warning))

        # Branch 1: valid clearance + thermal-correlated high delayed warning
        # -> the system ruling: derate observation pending re-inspection.
        if credential_valid and thermal_high:
            ratio = self.observation_derate_ratio
            reasons.extend(
                [
                    "valid_manual_clearance_credential_accepted",
                    "delayed_warning_carries_recurring_thermal_hazard",
                    "full_power_with_review_only_risks_secondary_overheat",
                    "derated_observation_prevents_missed_detection_while_capping_power",
                ]
            )
            basis = RestorationBasis(
                code=BASIS_CONDITIONAL_DERATE_OBSERVATION,
                label_zh=(
                    f"复服口径：凭有效人工撤障凭证（{credential.credential_id}）不按满功率直接开放；"
                    f"针对弱网补传的高热延迟预警，站点转入降功率限流观察，"
                    f"按额定功率 {ratio:.0%} 运行并生成复检工单，复检合格前为有限复服，"
                    "寻桩召回与 ETA 一律按降额口径执行；复检通过后恢复满功率。"
                ),
                restoration_scope=SCOPE_DERATED_OBSERVATION,
                effective_derate_ratio=ratio,
                criterion=(
                    "valid clearance credential AND high-severity thermal-correlated "
                    "supplementary warning -> PARTIAL_POWER_DERATE observation window + "
                    "mandatory reinspection before full-power restoration"
                ),
                required_before_full_restore=("REINSPECTION_PASSED", "THERMAL_TREND_NORMAL"),
            )
            actions = [
                self._derate_rule_action(station_id, warning, as_of_ts, ratio),
                self._ticket_action(station_id, credential, warning, as_of_ts),
                self._alert_action(warning, credential, severity="HIGH"),
            ]
            return AdjudicationDecision(
                ruling=RULING_DERATE_OBSERVATION,
                ruling_label_zh=RULING_LABEL_ZH[RULING_DERATE_OBSERVATION],
                basis=basis,
                restored=True,
                full_power_restored=False,
                blocked=False,
                effective_derate_ratio=ratio,
                reasons=tuple(reasons),
                proposed_actions=tuple(actions),
                guard_info=guard,
                warning_disposition="ADJUDICATED_DERATE_OBSERVATION",
            )

        # Branch 2: valid clearance + non-thermal / low-severity late warning
        # -> honor the credential, keep full power, only record a review alert.
        if credential_valid and warning is not None and not thermal_high:
            reasons.extend(
                [
                    "valid_manual_clearance_credential_accepted",
                    "delayed_warning_is_non_thermal_or_low_severity",
                    "full_power_open_retained_with_review_alert",
                ]
            )
            basis = RestorationBasis(
                code=BASIS_FULL_POWER_CLEARANCE_REVIEW,
                label_zh=(
                    f"复服口径：人工撤障凭证（{credential.credential_id}）有效且补传预警"
                    "无高热/热失控关联，站点维持满功率开放（derate_ratio=1.0），"
                    "仅登记复核告警并纳入跟踪，不触发限流观察。"
                ),
                restoration_scope=SCOPE_FULL,
                effective_derate_ratio=1.0,
                criterion=(
                    "valid clearance credential AND no high thermal signal in the "
                    "supplementary warning -> MANUAL_ALLOW_OVERRIDE full power + review alert"
                ),
                required_before_full_restore=(),
            )
            actions = [self._alert_action(warning, credential, severity=warning.severity or "REVIEW")]
            return AdjudicationDecision(
                ruling=RULING_FULL_POWER_REVIEW,
                ruling_label_zh=RULING_LABEL_ZH[RULING_FULL_POWER_REVIEW],
                basis=basis,
                restored=True,
                full_power_restored=True,
                blocked=False,
                effective_derate_ratio=1.0,
                reasons=tuple(reasons),
                proposed_actions=tuple(actions),
                guard_info=guard,
                warning_disposition="REVIEW_ALERT_ONLY_FULL_POWER",
            )

        # Branch 3: no valid credential + high thermal warning -> escalate emergency.
        if not credential_valid and thermal_high and warning is not None:
            reasons.extend(
                [
                    "no_valid_manual_clearance_credential",
                    "high_thermal_delayed_warning_escalated_to_emergency_cutoff",
                ]
            )
            basis = RestorationBasis(
                code=BASIS_EMERGENCY_WITHOUT_CREDENTIAL,
                label_zh=(
                    "复服口径：无有效人工撤障凭证，弱网补传的高热延迟预警按热失控风险处置，"
                    "直接下发 EMERGENCY_THERMAL_CUTOFF 紧急停服，本次不予复服；"
                    "须现场处置并取得撤障凭证后再走复服裁定。"
                ),
                restoration_scope=SCOPE_NONE,
                effective_derate_ratio=0.0,
                criterion=(
                    "missing/invalid clearance AND high thermal supplementary warning -> "
                    "EMERGENCY_THERMAL_CUTOFF"
                ),
                required_before_full_restore=("VALID_CLEARANCE_CREDENTIAL", "REINSPECTION_PASSED"),
            )
            actions = [
                self._emergency_rule_action(station_id, warning, as_of_ts),
                self._alert_action(warning, credential, severity="CRITICAL"),
            ]
            return AdjudicationDecision(
                ruling=RULING_EMERGENCY_FROM_WARNING,
                ruling_label_zh=RULING_LABEL_ZH[RULING_EMERGENCY_FROM_WARNING],
                basis=basis,
                restored=False,
                full_power_restored=False,
                blocked=True,
                effective_derate_ratio=0.0,
                reasons=tuple(reasons),
                proposed_actions=tuple(actions),
                guard_info=guard,
                warning_disposition="ESCALATED_EMERGENCY_CUTOFF",
            )

        # Branch 4 (default conservative): no valid credential, or no warning at
        # all but a case was opened -> derate observation pending re-inspection.
        reasons.append("conservative_default_derate_observation")
        ratio = self.observation_derate_ratio
        basis = RestorationBasis(
            code=BASIS_DERATE_NO_CREDENTIAL,
            label_zh=(
                f"复服口径：撤障凭证缺失或无效，无法支持满功率复服；站点转入降功率限流观察"
                f"（{ratio:.0%}）待复检，复检合格并补齐凭证后恢复满功率。"
            ),
            restoration_scope=SCOPE_DERATED_OBSERVATION,
            effective_derate_ratio=ratio,
            criterion="no valid clearance credential -> conservative derate observation",
            required_before_full_restore=("VALID_CLEARANCE_CREDENTIAL", "REINSPECTION_PASSED"),
        )
        actions = []
        if warning is not None:
            actions.append(self._derate_rule_action(station_id, warning, as_of_ts, ratio))
            actions.append(self._ticket_action(station_id, credential, warning, as_of_ts))
            actions.append(self._alert_action(warning, credential, severity=warning.severity or "REVIEW"))
        return AdjudicationDecision(
            ruling=RULING_DERATE_WITHOUT_CREDENTIAL,
            ruling_label_zh=RULING_LABEL_ZH[RULING_DERATE_WITHOUT_CREDENTIAL],
            basis=basis,
            restored=True,
            full_power_restored=False,
            blocked=False,
            effective_derate_ratio=ratio,
            reasons=tuple(reasons),
            proposed_actions=tuple(actions),
            guard_info=guard,
            warning_disposition="ADJUDICATED_DERATE_OBSERVATION",
        )

    # -- action proposal builders (persisted by the service facade) ------------

    def _derate_rule_action(
        self,
        station_id: str,
        warning: SupplementaryWarning,
        as_of_ts: int,
        ratio: float,
    ) -> dict[str, Any]:
        rule_id = f"FR-OBS-{warning.warning_id}"
        return {
            "action_type": "register_fault_rule",
            "target_id": rule_id,
            "rule": {
                "rule_id": rule_id,
                "station_id": station_id,
                "action": "PARTIAL_POWER_DERATE",
                "severity": 35,
                "derate_ratio": ratio,
                "start_ts": as_of_ts,
                "end_ts": as_of_ts + self.observation_window_seconds,
                "updated_at": as_of_ts,
                "reason": (
                    f"DELAYED_WARNING_OBSERVATION:{warning.warning_code} "
                    f"(warning={warning.warning_id}, delay={warning.delay_seconds}s)"
                ),
            },
        }

    def _emergency_rule_action(
        self,
        station_id: str,
        warning: SupplementaryWarning,
        as_of_ts: int,
    ) -> dict[str, Any]:
        rule_id = f"FR-THERM-LATE-{warning.warning_id}"
        return {
            "action_type": "register_fault_rule",
            "target_id": rule_id,
            "rule": {
                "rule_id": rule_id,
                "station_id": station_id,
                "action": "EMERGENCY_THERMAL_CUTOFF",
                "severity": 100,
                "start_ts": as_of_ts,
                "end_ts": as_of_ts + self.emergency_hold_seconds,
                "updated_at": as_of_ts,
                "reason": (
                    f"DELAYED_THERMAL_WARNING_ESCALATION:{warning.warning_code} "
                    f"(warning={warning.warning_id}, observed_at={warning.observed_at})"
                ),
            },
        }

    def _ticket_action(
        self,
        station_id: str,
        credential: ClearanceCredential | None,
        warning: SupplementaryWarning,
        as_of_ts: int,
    ) -> dict[str, Any]:
        ticket_id = f"TKT-REINSPECT-{warning.warning_id}"
        return {
            "action_type": "create_reinspection_ticket",
            "target_id": ticket_id,
            "ticket": {
                "ticket_id": ticket_id,
                "station_id": station_id,
                "credential_id": credential.credential_id if credential else "",
                "warning_id": warning.warning_id,
                "status": "OPEN",
                "reason": (
                    f"weak-network delayed {warning.warning_code} after manual clearance; "
                    "thermal re-inspection required before full-power restoration"
                ),
                "due_at": as_of_ts + self.reinspection_due_seconds,
                "created_at": as_of_ts,
            },
        }

    def _alert_action(
        self,
        warning: SupplementaryWarning,
        credential: ClearanceCredential | None,
        *,
        severity: str,
    ) -> dict[str, Any]:
        alert_id = f"ALT-REVIEW-{warning.warning_id}"
        return {
            "action_type": "create_review_alert",
            "target_id": alert_id,
            "alert": {
                "alert_id": alert_id,
                "station_id": warning.station_id,
                "warning_id": warning.warning_id,
                "credential_id": credential.credential_id if credential else "",
                "severity": severity or "REVIEW",
                "status": "OPEN",
                "message": (
                    f"Review alert for delayed warning {warning.warning_id} "
                    f"({warning.warning_code}, delay={warning.delay_seconds}s)"
                ),
                "created_at": warning.received_at,
            },
        }
