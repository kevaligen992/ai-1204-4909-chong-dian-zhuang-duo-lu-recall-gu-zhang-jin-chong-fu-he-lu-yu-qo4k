"""Public facade for manual-clearance + late-warning reinstatement adjudication.

Coordinates the M3 fault barrier (rules/verdicts/telemetry ordering) with the
shared SQLite WAL state store (credentials, warnings, tickets, alerts, receipts)
and produces the adjudication receipt carrying the 复服口径.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from ev_charger_recall.core.grid_state_db import GridStateDatabase, compute_stable_digest
from ev_charger_recall.pile_fault_barrier.service import PileFaultBarrierService
from ev_charger_recall.reinstatement_adjudication.adjudicator import ReinstatementAdjudicator
from ev_charger_recall.reinstatement_adjudication.contracts import (
    AdjudicationAction,
    AdjudicationReceipt,
    ClearanceCredential,
    SupplementaryWarning,
)

RECEIPT_SCHEMA = "ev_charger_recall.reinstatement_receipt.v1"


class ReinstatementAdjudicationService:
    """Entry service that rules on a weak-network supplementary warning after manual clearance."""

    def __init__(
        self,
        db: GridStateDatabase,
        fault_barrier: PileFaultBarrierService,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        self.fault_barrier = fault_barrier
        self.policy = policy or {}
        self._adjudicator = ReinstatementAdjudicator(self.policy)

    # -- individual intake paths --------------------------------------------

    def register_clearance(self, raw: dict[str, Any]) -> ClearanceCredential:
        """Validate and persist a manual clearance credential (人工撤障凭证)."""
        credential = ClearanceCredential.from_dict(raw)
        self.db.insert_clearance_credential(credential.to_dict())
        return credential

    def record_warning(self, raw: dict[str, Any]) -> SupplementaryWarning:
        """Validate and persist a weak-network delayed supplementary warning."""
        warning = SupplementaryWarning.from_dict(raw)
        self.db.insert_supplementary_warning(warning.to_dict())
        return warning

    def ingest_telemetry(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Ordering-guarded late telemetry intake delegated to M3."""
        return self.fault_barrier.ingest_telemetry_record(raw).to_dict()

    def list_receipts(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.db.list_reinstatement_receipts(limit=limit)

    def get_receipt_by_case(self, case_id: str) -> dict[str, Any] | None:
        return self.db.get_reinstatement_receipt_by_case(str(case_id))

    # -- main adjudication entry --------------------------------------------

    def adjudicate_case(self, case: dict[str, Any]) -> AdjudicationReceipt:
        """Adjudicate one clearance + late-warning case and persist the receipt.

        The case dict accepts:
        ``case_id``, ``station_id``, ``as_of_ts``, optional inline
        ``clearance`` credential, optional inline ``warning``, and optional
        ``clearance_id`` / ``warning_id`` references to already-recorded rows.
        Re-adjudicating the same ``case_id`` replays the stored receipt without
        reapplying side effects unless ``force=True``.
        """
        station_id = str(case["station_id"])
        case_id = str(case.get("case_id") or f"CASE-{station_id}-{uuid.uuid4().hex[:10].upper()}")

        stored = self.db.get_reinstatement_receipt_by_case(case_id)
        if stored is not None and not bool(case.get("force", False)):
            return AdjudicationReceipt.from_dict(stored)

        epoch_before, _ = self.fault_barrier.current_epoch()
        adjudicated_at = int(
            case.get("as_of_ts")
            or (case.get("warning") or {}).get("received_at")
            or int(time.time())
        )

        # 1) Manual clearance credential + its full-power allow rule.
        credential: ClearanceCredential | None = None
        clearance_raw = case.get("clearance")
        if isinstance(clearance_raw, dict):
            credential = self.register_clearance(clearance_raw)
            if credential.verified:
                allow_rule = {
                    "rule_id": f"FR-CLEAR-{credential.credential_id}",
                    "station_id": station_id,
                    "action": "MANUAL_ALLOW_OVERRIDE",
                    "severity": 15,
                    "derate_ratio": 1.0,
                    "start_ts": credential.issued_at,
                    "end_ts": credential.valid_until,
                    "updated_at": credential.issued_at,
                    "reason": (
                        f"MANUAL_CLEARANCE_CREDENTIAL:{credential.credential_id} "
                        f"operator={credential.operator_id}"
                    ),
                }
                self.fault_barrier.register_rules([allow_rule])
        elif case.get("clearance_id"):
            rows = self.db.list_clearance_credentials(station_id=station_id)
            match = next((r for r in rows if r.get("credential_id") == case["clearance_id"]), None)
            if match is not None:
                credential = ClearanceCredential.from_dict(match)

        # 2) Weak-network delayed supplementary warning.
        warning: SupplementaryWarning | None = None
        warning_raw = case.get("warning")
        if isinstance(warning_raw, dict):
            warning = self.record_warning(warning_raw)
        elif case.get("warning_id"):
            rows = self.db.list_supplementary_warnings(station_id=station_id)
            match = next((r for r in rows if r.get("warning_id") == case["warning_id"]), None)
            if match is not None:
                warning = SupplementaryWarning.from_dict(match)

        # 3) Current authoritative fault state at the adjudication instant.
        snapshot = self.fault_barrier.evaluate_stations(
            station_ids=[station_id],
            query_ts=adjudicated_at,
        )
        verdict = snapshot.verdicts[station_id]
        rules = self.fault_barrier.list_rules(station_id=station_id)

        # 4) Pure deterministic ruling.
        decision = self._adjudicator.adjudicate(
            station_id=station_id,
            as_of_ts=adjudicated_at,
            warning=warning,
            credential=credential,
            rules=rules,
            verdict=verdict,
        )

        # 5) Execute proposed side effects through the domain services/DB.
        executed: list[AdjudicationAction] = []
        for proposal in decision.proposed_actions:
            action_type = str(proposal["action_type"])
            target_id = str(proposal["target_id"])
            detail: dict[str, Any] = {"proposal": proposal}
            if action_type == "register_fault_rule":
                rule = dict(proposal["rule"])
                epoch_after_rule, digest_after_rule = self.fault_barrier.register_rules([rule])
                detail.update(
                    {
                        "applied": True,
                        "fault_epoch": epoch_after_rule,
                        "fault_digest": digest_after_rule,
                        "rule_action": rule["action"],
                        "rule_id": rule["rule_id"],
                    }
                )
            elif action_type == "create_reinspection_ticket":
                ticket = dict(proposal["ticket"])
                self.db.insert_reinspection_ticket(ticket)
                detail.update({"applied": True, "ticket_status": ticket["status"]})
            elif action_type == "create_review_alert":
                alert = dict(proposal["alert"])
                self.db.insert_review_alert(alert)
                detail.update({"applied": True, "alert_status": alert["status"]})
            else:  # pragma: no cover - defensive
                detail.update({"applied": False, "reason": "unknown_action_type"})
            executed.append(AdjudicationAction(action_type=action_type, target_id=target_id, detail=detail))

        if warning is not None:
            self.db.update_warning_disposition(warning.warning_id, decision.warning_disposition)

        epoch_after, _ = self.fault_barrier.current_epoch()

        # 6) Build the receipt with explicit 复服口径 and tamper checksum.
        receipt_id = f"RCPT-{case_id}"
        checksum_material = {
            "schema": RECEIPT_SCHEMA,
            "receipt_id": receipt_id,
            "case_id": case_id,
            "station_id": station_id,
            "adjudicated_at": adjudicated_at,
            "ruling": decision.ruling,
            "restoration_basis": decision.basis.to_dict(),
            "restored": decision.restored,
            "effective_derate_ratio": decision.effective_derate_ratio,
            "credential_id": credential.credential_id if credential else None,
            "warning_id": warning.warning_id if warning else None,
            "actions": [a.to_dict() for a in executed],
            "reasons": list(decision.reasons),
            "guard_info": decision.guard_info,
            "fault_epoch_before": epoch_before,
            "fault_epoch_after": epoch_after,
        }
        checksum = compute_stable_digest(checksum_material)[:24]

        receipt = AdjudicationReceipt(
            receipt_id=receipt_id,
            case_id=case_id,
            station_id=station_id,
            schema=RECEIPT_SCHEMA,
            adjudicated_at=adjudicated_at,
            ruling=decision.ruling,
            ruling_label_zh=decision.ruling_label_zh,
            restoration_basis=decision.basis,
            restored=decision.restored,
            full_power_restored=decision.full_power_restored,
            blocked=decision.blocked,
            effective_derate_ratio=decision.effective_derate_ratio,
            credential=credential.to_dict() if credential is not None else None,
            warning=warning.to_dict() if warning is not None else None,
            actions=tuple(executed),
            decision_reasons=decision.reasons,
            ordering_guards=dict(decision.guard_info),
            fault_epoch_before=epoch_before,
            fault_epoch_after=epoch_after,
            receipt_checksum=checksum,
        )
        self.db.insert_reinstatement_receipt(receipt.to_dict())
        return receipt
