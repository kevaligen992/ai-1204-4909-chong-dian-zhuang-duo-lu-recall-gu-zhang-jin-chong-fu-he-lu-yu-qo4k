"""Contracts for manual-clearance + weak-network late-warning reinstatement adjudication.

The entry handles the sequence
``manual fault clearance (人工撤障凭证) -> weak-network supplementary warning
(弱网延迟补传预警)`` and emits a receipt whose ``restoration_basis`` explicitly
states the 复服口径 (service-restoration criterion) under which the station is
returned to the recall entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Rulings (system adjudication of the late supplementary warning)
# ---------------------------------------------------------------------------

RULING_HOLD_EMERGENCY = "HOLD_EMERGENCY_CUTOFF"
RULING_DERATE_OBSERVATION = "DERATE_OBSERVATION_PENDING_REINSPECTION"
RULING_FULL_POWER_REVIEW = "FULL_POWER_OPEN_REVIEW_ONLY"
RULING_EMERGENCY_FROM_WARNING = "EMERGENCY_CUTOFF_FROM_DELAYED_WARNING"
RULING_DERATE_WITHOUT_CREDENTIAL = "DERATE_OBSERVATION_NO_VALID_CLEARANCE"

RULING_LABEL_ZH: dict[str, str] = {
    RULING_HOLD_EMERGENCY: "维持紧急停服，不予复服（旧记录不得改写较新急停）",
    RULING_DERATE_OBSERVATION: "降功率限流观察待复检，凭证下有限复服",
    RULING_FULL_POWER_REVIEW: "凭撤障凭证满功率开放，仅登记复核告警",
    RULING_EMERGENCY_FROM_WARNING: "无有效撤障凭证，补传高热预警升级紧急停服",
    RULING_DERATE_WITHOUT_CREDENTIAL: "无有效撤障凭证，转入降功率观察待复检",
}

# ---------------------------------------------------------------------------
# Restoration-basis codes (复服口径)
# ---------------------------------------------------------------------------

BASIS_NONE_ACTIVE_EMERGENCY = "NO_RESTORATION_ACTIVE_EMERGENCY"
BASIS_STALE_TELEMETRY_REJECTED = "NO_RESTORATION_STALE_TELEMETRY_REJECTED"
BASIS_CONDITIONAL_DERATE_OBSERVATION = "CONDITIONAL_DERATE_OBSERVATION_PENDING_REINSPECTION"
BASIS_FULL_POWER_CLEARANCE_REVIEW = "FULL_POWER_MANUAL_CLEARANCE_WITH_REVIEW_ALERT"
BASIS_EMERGENCY_WITHOUT_CREDENTIAL = "EMERGENCY_STOP_NO_VALID_CLEARANCE_CREDENTIAL"
BASIS_DERATE_NO_CREDENTIAL = "DERATED_OBSERVATION_NO_VALID_CLEARANCE_CREDENTIAL"

SCOPE_NONE = "NONE"
SCOPE_DERATED_OBSERVATION = "DERATED_OBSERVATION"
SCOPE_FULL = "FULL_POWER"


@dataclass(frozen=True)
class ClearanceCredential:
    """Verified manual fault-clearance credential (人工撤障凭证)."""

    credential_id: str
    station_id: str
    operator_id: str
    issued_at: int
    valid_until: int
    verified: bool = True
    evidence_ref: str = ""
    cleared_rule_ids: tuple[str, ...] = ()
    note: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ClearanceCredential":
        issued_at = int(raw["issued_at"])
        valid_until = int(raw["valid_until"])
        if issued_at >= valid_until:
            raise ValueError(
                f"Clearance credential {raw.get('credential_id')} has invalid validity "
                f"[{issued_at}, {valid_until})"
            )
        return cls(
            credential_id=str(raw["credential_id"]),
            station_id=str(raw["station_id"]),
            operator_id=str(raw.get("operator_id", "UNKNOWN_OPERATOR")),
            issued_at=issued_at,
            valid_until=valid_until,
            verified=bool(raw.get("verified", True)),
            evidence_ref=str(raw.get("evidence_ref", "")),
            cleared_rule_ids=tuple(str(x) for x in raw.get("cleared_rule_ids", [])),
            note=str(raw.get("note", "")),
        )

    def is_valid_at(self, ts: int) -> bool:
        """Credential is verified and its validity half-open window covers ts."""
        return bool(self.verified and self.issued_at <= int(ts) < self.valid_until)

    def to_dict(self) -> dict[str, Any]:
        return {
            "credential_id": self.credential_id,
            "station_id": self.station_id,
            "operator_id": self.operator_id,
            "issued_at": self.issued_at,
            "valid_until": self.valid_until,
            "verified": self.verified,
            "evidence_ref": self.evidence_ref,
            "cleared_rule_ids": list(self.cleared_rule_ids),
            "note": self.note,
        }


@dataclass(frozen=True)
class SupplementaryWarning:
    """A weak-network store-and-forward delayed warning (弱网延迟补传预警)."""

    warning_id: str
    station_id: str
    warning_code: str
    observed_at: int
    received_at: int
    severity: str = "MEDIUM"
    severity_level: int = 50
    source: str = "PILE_TELEMETRY"
    network: str = "WEAK_NETWORK_STORE_FORWARD"
    temperature_c: float | None = None
    thermal_correlated: bool | None = None
    message: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SupplementaryWarning":
        observed_at = int(raw["observed_at"])
        received_at = int(raw.get("received_at", observed_at))
        temp = raw.get("temperature_c")
        thermal = raw.get("thermal_correlated")
        return cls(
            warning_id=str(raw["warning_id"]),
            station_id=str(raw["station_id"]),
            warning_code=str(raw["warning_code"]),
            observed_at=observed_at,
            received_at=received_at,
            severity=str(raw.get("severity", "MEDIUM")).upper(),
            severity_level=int(raw.get("severity_level", 50)),
            source=str(raw.get("source", "PILE_TELEMETRY")),
            network=str(raw.get("network", "WEAK_NETWORK_STORE_FORWARD")),
            temperature_c=float(temp) if temp is not None else None,
            thermal_correlated=None if thermal is None else bool(thermal),
            message=str(raw.get("message", "")),
            extra={k: v for k, v in raw.items() if k not in {
                "warning_id", "station_id", "warning_code", "observed_at", "received_at",
                "severity", "severity_level", "source", "network", "temperature_c",
                "thermal_correlated", "message",
            }},
        )

    @property
    def delay_seconds(self) -> int:
        return max(0, self.received_at - self.observed_at)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "warning_id": self.warning_id,
            "station_id": self.station_id,
            "warning_code": self.warning_code,
            "severity": self.severity,
            "severity_level": self.severity_level,
            "observed_at": self.observed_at,
            "received_at": self.received_at,
            "delay_seconds": self.delay_seconds,
            "source": self.source,
            "network": self.network,
            "temperature_c": self.temperature_c,
            "thermal_correlated": self.thermal_correlated,
            "message": self.message,
        }
        out.update(self.extra)
        return out


@dataclass(frozen=True)
class RestorationBasis:
    """Explicit 复服口径 stamped on the adjudication receipt."""

    code: str
    label_zh: str
    restoration_scope: str
    effective_derate_ratio: float
    criterion: str
    required_before_full_restore: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label_zh": self.label_zh,
            "restoration_scope": self.restoration_scope,
            "effective_derate_ratio": round(float(self.effective_derate_ratio), 4),
            "criterion": self.criterion,
            "required_before_full_restore": list(self.required_before_full_restore),
        }


@dataclass(frozen=True)
class ReinspectionTicket:
    """Pending re-inspection work order opened by the observation ruling."""

    ticket_id: str
    station_id: str
    credential_id: str
    warning_id: str
    reason: str
    due_at: int
    created_at: int
    status: str = "OPEN"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "station_id": self.station_id,
            "credential_id": self.credential_id,
            "warning_id": self.warning_id,
            "status": self.status,
            "reason": self.reason,
            "due_at": self.due_at,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ReviewAlert:
    """Review-only alert recorded when full-power operation is retained."""

    alert_id: str
    station_id: str
    warning_id: str
    credential_id: str
    severity: str
    message: str
    created_at: int
    status: str = "OPEN"

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "station_id": self.station_id,
            "warning_id": self.warning_id,
            "credential_id": self.credential_id,
            "severity": self.severity,
            "status": self.status,
            "message": self.message,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class AdjudicationAction:
    """One concrete side effect taken while executing the ruling."""

    action_type: str
    target_id: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_type": self.action_type,
            "target_id": self.target_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AdjudicationReceipt:
    """The 回执 returned at the fault-governance / recall entry.

    Carries the system ruling for the late supplementary warning and the explicit
    service-restoration criterion (复服口径).
    """

    receipt_id: str
    case_id: str
    station_id: str
    schema: str
    adjudicated_at: int
    ruling: str
    ruling_label_zh: str
    restoration_basis: RestorationBasis
    restored: bool
    full_power_restored: bool
    blocked: bool
    effective_derate_ratio: float
    credential: dict[str, Any] | None
    warning: dict[str, Any] | None
    actions: tuple[AdjudicationAction, ...]
    decision_reasons: tuple[str, ...]
    ordering_guards: dict[str, Any]
    fault_epoch_before: int
    fault_epoch_after: int
    receipt_checksum: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "receipt_id": self.receipt_id,
            "case_id": self.case_id,
            "station_id": self.station_id,
            "adjudicated_at": self.adjudicated_at,
            "ruling": self.ruling,
            "ruling_label_zh": self.ruling_label_zh,
            "restoration_basis": self.restoration_basis.to_dict(),
            # Convenience aliases so callers can assert the 复服口径 directly.
            "restoration_basis_code": self.restoration_basis.code,
            "restoration_basis_label_zh": self.restoration_basis.label_zh,
            "service_restoration_criterion_zh": self.restoration_basis.label_zh,
            "restored": self.restored,
            "full_power_restored": self.full_power_restored,
            "blocked": self.blocked,
            "effective_derate_ratio": round(float(self.effective_derate_ratio), 4),
            "clearance_credential": self.credential,
            "supplementary_warning": self.warning,
            "actions": [a.to_dict() for a in self.actions],
            "decision_reasons": list(self.decision_reasons),
            "ordering_guards": dict(self.ordering_guards),
            "fault_epoch_before": self.fault_epoch_before,
            "fault_epoch_after": self.fault_epoch_after,
            "receipt_checksum": self.receipt_checksum,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AdjudicationReceipt":
        basis_raw = raw.get("restoration_basis") or {}
        basis = RestorationBasis(
            code=str(basis_raw.get("code", raw.get("restoration_basis_code", ""))),
            label_zh=str(basis_raw.get("label_zh", raw.get("restoration_basis_label_zh", ""))),
            restoration_scope=str(basis_raw.get("restoration_scope", "")),
            effective_derate_ratio=float(
                basis_raw.get("effective_derate_ratio", raw.get("effective_derate_ratio", 1.0))
            ),
            criterion=str(basis_raw.get("criterion", "")),
            required_before_full_restore=tuple(basis_raw.get("required_before_full_restore", [])),
        )
        actions = tuple(
            AdjudicationAction(
                action_type=str(a.get("action_type", "")),
                target_id=str(a.get("target_id", "")),
                detail=dict(a.get("detail", {})),
            )
            for a in raw.get("actions", [])
        )
        return cls(
            receipt_id=str(raw["receipt_id"]),
            case_id=str(raw["case_id"]),
            station_id=str(raw["station_id"]),
            schema=str(raw.get("schema", "ev_charger_recall.reinstatement_receipt.v1")),
            adjudicated_at=int(raw["adjudicated_at"]),
            ruling=str(raw["ruling"]),
            ruling_label_zh=str(raw.get("ruling_label_zh", "")),
            restoration_basis=basis,
            restored=bool(raw.get("restored", False)),
            full_power_restored=bool(raw.get("full_power_restored", False)),
            blocked=bool(raw.get("blocked", False)),
            effective_derate_ratio=float(raw.get("effective_derate_ratio", basis.effective_derate_ratio)),
            credential=raw.get("clearance_credential") if isinstance(raw.get("clearance_credential"), dict) else None,
            warning=raw.get("supplementary_warning") if isinstance(raw.get("supplementary_warning"), dict) else None,
            actions=actions,
            decision_reasons=tuple(raw.get("decision_reasons", [])),
            ordering_guards=dict(raw.get("ordering_guards", {})),
            fault_epoch_before=int(raw.get("fault_epoch_before", 0)),
            fault_epoch_after=int(raw.get("fault_epoch_after", 0)),
            receipt_checksum=str(raw.get("receipt_checksum", "")),
        )
