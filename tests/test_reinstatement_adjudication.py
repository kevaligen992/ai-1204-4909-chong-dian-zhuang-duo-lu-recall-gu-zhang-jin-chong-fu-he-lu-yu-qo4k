"""Tests for the reinstatement adjudication feature (INV-09..INV-12).

Covers the four acceptance criteria from the task brief:
1. Manual clearance followed by a weak-network delayed warning produces a receipt
   that explicitly marks the 复服口径 and rules on the supplementary warning;
2. late old telemetry cannot overwrite a newer active emergency shutdown;
3. concurrent throttle plan modifications reject the earlier-issued stale plan;
4. retries of the same recall order (query_id) never duplicate the ledger row.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from ev_charger_recall.api import dispatch
from ev_charger_recall.charger_recall_ledger.service import ChargerRecallLedgerService
from ev_charger_recall.cli import EvChargerRecallRuntime, run_cli
from ev_charger_recall.core.grid_state_db import GridStateDatabase, load_json_file, load_policy_config
from ev_charger_recall.grid_load_throttler.concurrency import (
    StaleThrottlePlanError,
    evaluate_plan_write,
    newest_concurrent_plan,
)
from ev_charger_recall.grid_load_throttler.service import GridLoadThrottlerService
from ev_charger_recall.pile_fault_barrier.service import PileFaultBarrierService
from ev_charger_recall.reinstatement_adjudication.contracts import (
    RULING_DERATE_OBSERVATION,
    RULING_FULL_POWER_REVIEW,
    RULING_HOLD_EMERGENCY,
)
from ev_charger_recall.reinstatement_adjudication.service import ReinstatementAdjudicationService

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIO_PATH = REPO_ROOT / "sample_data" / "reinstatement_scenario.json"

POLICY = load_policy_config()

SAMPLE_RECALL_QUERY = {
    "query_id": "Q-RS-TEST-001",
    "driver_id": "DRV-RS-T",
    "query_ts": 1796523300,
    "origin_lat": 30.2120,
    "origin_lon": 120.2050,
    "dest_lat": 30.2420,
    "dest_lon": 120.2680,
    "corridor_radius_km": 10.5,
    "preferred_min_kw": 120.0,
    "required_charge_kw": 90.0,
    "battery_soc_pct": 19.0,
    "target_soc_pct": 80.0,
    "battery_capacity_kwh": 75.0,
    "vehicle_voltage_v": 800,
    "connector_protocol": "GB_T_2015_DC",
    "history_station_ids": ["ST-HZ-001", "ST-HZ-007"],
}


def _credential(**overrides):
    base = {
        "credential_id": "CLR-T-001",
        "station_id": "ST-T",
        "operator_id": "OP-T",
        "issued_at": 3000,
        "valid_until": 9000,
        "verified": True,
        "evidence_ref": "INS-T-1",
        "cleared_rule_ids": ["FR-THERM-OLD"],
    }
    base.update(overrides)
    return base


def _thermal_warning(**overrides):
    base = {
        "warning_id": "WN-T-001",
        "station_id": "ST-T",
        "warning_code": "THERMAL_RISK_DELAYED",
        "severity": "HIGH",
        "severity_level": 92,
        "observed_at": 3200,
        "received_at": 3600,
        "temperature_c": 71.8,
        "thermal_correlated": True,
    }
    base.update(overrides)
    return base


class _BaseServices(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "rs_test.sqlite3"
        self.db = GridStateDatabase(self.db_path)
        self.fault = PileFaultBarrierService(self.db, POLICY)
        self.throttler = GridLoadThrottlerService(self.db, POLICY)
        self.ledger = ChargerRecallLedgerService(self.db)
        self.adjudicator = ReinstatementAdjudicationService(self.db, self.fault, POLICY)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestTelemetryOrderingGuard(_BaseServices):
    """INV-09: late old telemetry must not rewrite a newer emergency shutdown."""

    def test_stale_healthy_snapshot_rejected_while_newer_emergency_active(self) -> None:
        self.fault.register_rules(
            [
                {
                    "rule_id": "FR-THERM-NEW",
                    "station_id": "ST-T",
                    "action": "EMERGENCY_THERMAL_CUTOFF",
                    "severity": 100,
                    "start_ts": 4000,
                    "end_ts": 8000,
                    "updated_at": 4000,
                    "reason": "newer emergency thermal cutoff",
                }
            ]
        )
        receipt = self.fault.ingest_telemetry_record(
            {
                "event_id": "TEL-OLD-1",
                "station_id": "ST-T",
                "observed_at": 100,
                "received_at": 5000,
                "as_of_ts": 5000,
                "state": "HEALTHY",
                "temperature_c": 40.0,
            }
        )
        self.assertFalse(receipt.accepted)
        self.assertEqual(
            receipt.reason_code,
            "STALE_TELEMETRY_CANNOT_OVERWRITE_NEWER_EMERGENCY",
        )
        self.assertEqual(receipt.current_winning_action, "EMERGENCY_THERMAL_CUTOFF")
        self.assertTrue(receipt.current_blocked)

        # The newer emergency state is untouched and still governs recall.
        snap = self.fault.evaluate_stations(["ST-T"], query_ts=5000)
        verdict = snap.verdicts["ST-T"]
        self.assertTrue(verdict.blocked)
        self.assertEqual(verdict.winning_rule_id, "FR-THERM-NEW")
        self.assertEqual(verdict.effective_derate_ratio, 0.0)

        # The rejection is audited in the telemetry event store but does not
        # advance the accepted-telemetry watermark.
        self.assertIsNone(self.db.latest_telemetry_observed_at("ST-T"))
        warnings_rows = self.db.list_supplementary_warnings  # API surface sanity
        self.assertTrue(callable(warnings_rows))

    def test_telemetry_at_or_after_emergency_watermark_is_accepted(self) -> None:
        self.fault.register_rules(
            [
                {
                    "rule_id": "FR-THERM-NEW2",
                    "station_id": "ST-T2",
                    "action": "EMERGENCY_THERMAL_CUTOFF",
                    "severity": 100,
                    "start_ts": 4000,
                    "end_ts": 8000,
                    "updated_at": 4000,
                    "reason": "emergency",
                }
            ]
        )
        receipt = self.fault.ingest_telemetry_record(
            {
                "event_id": "TEL-NEW-1",
                "station_id": "ST-T2",
                "observed_at": 4100,
                "received_at": 4200,
                "as_of_ts": 4200,
                "state": "THERMAL_WARNING",
                "temperature_c": 66.0,
            }
        )
        self.assertTrue(receipt.accepted, receipt.reason)
        self.assertEqual(receipt.disposition, "ACCEPTED")
        self.assertEqual(self.db.latest_telemetry_observed_at("ST-T2"), 4100)

    def test_late_telemetry_via_adjudication_service_same_guard(self) -> None:
        self.fault.register_rules(
            [
                {
                    "rule_id": "FR-THERM-X",
                    "station_id": "ST-T3",
                    "action": "EMERGENCY_THERMAL_CUTOFF",
                    "severity": 100,
                    "start_ts": 1000,
                    "end_ts": 9000,
                    "updated_at": 6000,
                    "reason": "newer cutoff at 6000",
                }
            ]
        )
        out = self.adjudicator.ingest_telemetry(
            {
                "station_id": "ST-T3",
                "observed_at": 2000,
                "received_at": 7000,
                "as_of_ts": 7000,
                "state": "HEALTHY",
            }
        )
        self.assertFalse(out["accepted"])
        self.assertEqual(out["watermark_ts"], 6000)


class TestThrottleCasConcurrency(_BaseServices):
    """INV-10: earlier-issued old plan must not overwrite the newer limit result."""

    def _plan(self, schedule_id="GT-CAS", *, updated_at, load, version=None, expected=None):
        return {
            "schedule_id": schedule_id,
            "feeder_id": "FD-CAS",
            "start_ts": 1000,
            "end_ts": 9000,
            "feeder_cap_kw": 800.0,
            "current_load_kw": float(load),
            "max_concurrent_stalls": 10,
            "active_stalls": 5,
            "tariff_band": "SHOULDER",
            "updated_at": updated_at,
            **({"version": version} if version is not None else {}),
        }

    def test_newer_plan_persisted_then_late_older_plan_rejected(self) -> None:
        newer = self.throttler.submit_schedule_update(self._plan(updated_at=2000, load=512))
        self.assertTrue(newer.applied)
        self.assertEqual(newer.version, 1)

        older = self.throttler.submit_schedule_update(self._plan(updated_at=1000, load=768))
        self.assertFalse(older.applied)
        self.assertEqual(older.reason_code, "STALE_PLAN_OLDER_THAN_CURRENT")

        stored = self.throttler.list_schedules(feeder_id="FD-CAS")[0].to_dict()
        self.assertEqual(stored["updated_at"], 2000)
        self.assertAlmostEqual(stored["current_load_kw"], 512.0)

    def test_expected_version_cas_conflict_rejects_lost_update(self) -> None:
        base = self.throttler.submit_schedule_update(self._plan(updated_at=1000, load=400))
        self.assertTrue(base.applied)
        # Another writer advanced the revision to 2.
        advanced = self.throttler.submit_schedule_update(
            self._plan(updated_at=2000, load=420), expected_version=1
        )
        self.assertTrue(advanced.applied)
        stale_cas = self.throttler.submit_schedule_update(
            self._plan(updated_at=2100, load=430), expected_version=1
        )
        self.assertFalse(stale_cas.applied)
        self.assertEqual(stale_cas.reason_code, "VERSION_CONFLICT")
        stored = self.throttler.list_schedules(feeder_id="FD-CAS")[0]
        self.assertAlmostEqual(stored.current_load_kw, 420.0)

    def test_raise_on_conflict_raises_stale_plan_error(self) -> None:
        self.throttler.submit_schedule_update(self._plan(updated_at=2000, load=500))
        with self.assertRaises(StaleThrottlePlanError) as ctx:
            self.throttler.submit_schedule_update(
                self._plan(updated_at=1000, load=700), raise_on_conflict=True
            )
        self.assertEqual(ctx.exception.decision.reason_code, "STALE_PLAN_OLDER_THAN_CURRENT")

    def test_threaded_concurrent_writes_newer_plan_always_wins(self) -> None:
        # No CAS token: the monotonic issuance-time guard total-orders concurrent
        # plans under the SQLite write lock, so the earlier-issued old plan can
        # never be the final limit result no matter which thread writes first.
        barrier = threading.Barrier(2)
        outcomes: list = []

        def write(plan_ts: int, load: float) -> None:
            barrier.wait()
            outcomes.append(
                self.throttler.submit_schedule_update(
                    self._plan(schedule_id="GT-CAS", updated_at=plan_ts, load=load),
                )
            )

        t_old = threading.Thread(target=write, args=(1500, 760.0))
        t_new = threading.Thread(target=write, args=(2500, 520.0))
        t_old.start()
        t_new.start()
        t_old.join(timeout=10)
        t_new.join(timeout=10)
        self.assertEqual(len(outcomes), 2)

        stored_rows = self.db.list_grid_throttles(feeder_id="FD-CAS")
        self.assertEqual(len(stored_rows), 1)
        final = stored_rows[0]
        # The newer plan (issued at 2500, load 520) is the persisted result.
        self.assertEqual(int(final["updated_at"]), 2500)
        self.assertAlmostEqual(float(final["current_load_kw"]), 520.0)

        applied = [o for o in outcomes if o.applied]
        rejected = [o for o in outcomes if not o.applied]
        if rejected:
            # If the newer plan landed first, the late old plan is stale-rejected.
            self.assertEqual(len(applied), 1)
            self.assertEqual(len(rejected), 1)
            self.assertEqual(rejected[0].reason_code, "STALE_PLAN_OLDER_THAN_CURRENT")
        else:
            # If the old plan landed first, the newer one still overwrites it.
            self.assertEqual(len(applied), 2)
            self.assertEqual(final["version"], 2)

    def test_pure_plan_ordering_helpers(self) -> None:
        decision = evaluate_plan_write(
            "S",
            current_exists=True,
            current_version=3,
            current_updated_at=2000,
            incoming_updated_at=1000,
        )
        self.assertFalse(decision.apply)
        self.assertEqual(decision.reason_code, "STALE_PLAN_OLDER_THAN_CURRENT")
        newest = newest_concurrent_plan(
            [
                {"schedule_id": "S", "updated_at": 1000, "version": 1},
                {"schedule_id": "S", "updated_at": 2000, "version": 2},
            ]
        )
        self.assertEqual(newest["updated_at"], 2000)


class TestReinstatementAdjudication(_BaseServices):
    """The core adjudication + receipt 复服口径 contract."""

    def _seed_closed_emergency(self) -> None:
        # Emergency [1000,3000) is closed exactly at clearance issuance 3000.
        self.fault.register_rules(
            [
                {
                    "rule_id": "FR-THERM-OLD",
                    "station_id": "ST-T",
                    "action": "EMERGENCY_THERMAL_CUTOFF",
                    "severity": 100,
                    "start_ts": 1000,
                    "end_ts": 3000,
                    "updated_at": 1000,
                    "reason": "original overheat cutoff",
                }
            ]
        )

    def test_clearance_then_late_thermal_warning_rules_derate_observation_with_basis(self) -> None:
        self._seed_closed_emergency()
        receipt = self.adjudicator.adjudicate_case(
            {
                "case_id": "CASE-T-MAIN",
                "station_id": "ST-T",
                "as_of_ts": 3600,
                "clearance": _credential(),
                "warning": _thermal_warning(),
            }
        )
        d = receipt.to_dict()
        self.assertEqual(d["ruling"], RULING_DERATE_OBSERVATION)
        self.assertTrue(d["restored"])
        self.assertFalse(d["blocked"])
        self.assertFalse(d["full_power_restored"])
        self.assertAlmostEqual(d["effective_derate_ratio"], 0.5)
        self.assertEqual(
            d["restoration_basis_code"],
            "CONDITIONAL_DERATE_OBSERVATION_PENDING_REINSPECTION",
        )
        self.assertIn("复服口径", d["restoration_basis_label_zh"])
        self.assertIn("50%", d["restoration_basis_label_zh"])
        self.assertIn("CLR-T-001", d["restoration_basis_label_zh"])
        self.assertTrue(d["receipt_checksum"])

        action_types = {(a["action_type"], a["target_id"]) for a in d["actions"]}
        self.assertIn(("register_fault_rule", "FR-OBS-WN-T-001"), action_types)
        self.assertIn(("create_reinspection_ticket", "TKT-REINSPECT-WN-T-001"), action_types)
        self.assertIn(("create_review_alert", "ALT-REVIEW-WN-T-001"), action_types)

        # The ruling is live in M3: station is open but derated to 50%.
        verdict = self.fault.evaluate_stations(["ST-T"], query_ts=3600).verdicts["ST-T"]
        self.assertFalse(verdict.blocked)
        self.assertEqual(verdict.winning_action, "PARTIAL_POWER_DERATE")
        self.assertAlmostEqual(verdict.effective_derate_ratio, 0.5)

        # Ticket and alert persisted; receipt persisted and replay is idempotent.
        self.assertEqual(len(self.db.list_reinspection_tickets("ST-T")), 1)
        self.assertEqual(len(self.db.list_review_alerts("ST-T")), 1)
        replay = self.adjudicator.adjudicate_case({"case_id": "CASE-T-MAIN", "station_id": "ST-T"})
        self.assertEqual(replay.receipt_id, receipt.receipt_id)
        self.assertEqual(len(self.adjudicator.list_receipts()), 1)

    def test_active_newer_emergency_holds_over_clearance_and_late_warning(self) -> None:
        self.fault.register_rules(
            [
                {
                    "rule_id": "FR-THERM-ACTIVE",
                    "station_id": "ST-T",
                    "action": "EMERGENCY_THERMAL_CUTOFF",
                    "severity": 100,
                    "start_ts": 1000,
                    "end_ts": 9000,
                    "updated_at": 4500,
                    "reason": "newer active emergency",
                }
            ]
        )
        receipt = self.adjudicator.adjudicate_case(
            {
                "case_id": "CASE-T-HOLD",
                "station_id": "ST-T",
                "as_of_ts": 4500,
                "clearance": _credential(issued_at=4000, valid_until=9000),
                "warning": _thermal_warning(observed_at=4400, received_at=4500),
            }
        )
        d = receipt.to_dict()
        self.assertEqual(d["ruling"], RULING_HOLD_EMERGENCY)
        self.assertFalse(d["restored"])
        self.assertTrue(d["blocked"])
        self.assertEqual(d["effective_derate_ratio"], 0.0)
        self.assertIn("复服口径", d["restoration_basis_label_zh"])
        self.assertIn("紧急停服", d["restoration_basis_label_zh"])
        # No observation/emergency rule is newly registered by the ruling; only an alert.
        rule_actions = [a for a in d["actions"] if a["action_type"] == "register_fault_rule"]
        self.assertEqual(rule_actions, [])
        verdict = self.fault.evaluate_stations(["ST-T"], query_ts=4500).verdicts["ST-T"]
        self.assertEqual(verdict.winning_rule_id, "FR-THERM-ACTIVE")

    def test_low_severity_non_thermal_warning_with_valid_credential_keeps_full_power(self) -> None:
        self._seed_closed_emergency()
        receipt = self.adjudicator.adjudicate_case(
            {
                "case_id": "CASE-T-FULL",
                "station_id": "ST-T",
                "as_of_ts": 3600,
                "clearance": _credential(),
                "warning": _thermal_warning(
                    warning_id="WN-INFO-1",
                    warning_code="WEAK_NETWORK_DELAYED_INFO",
                    severity="LOW",
                    severity_level=20,
                    temperature_c=41.0,
                    thermal_correlated=False,
                ),
            }
        )
        d = receipt.to_dict()
        self.assertEqual(d["ruling"], RULING_FULL_POWER_REVIEW)
        self.assertTrue(d["full_power_restored"])
        self.assertAlmostEqual(d["effective_derate_ratio"], 1.0)
        self.assertEqual(
            d["restoration_basis_code"],
            "FULL_POWER_MANUAL_CLEARANCE_WITH_REVIEW_ALERT",
        )
        self.assertIn("满功率开放", d["restoration_basis_label_zh"])
        # Only the review alert side effect; no derate rule.
        self.assertEqual(
            [a["action_type"] for a in d["actions"]], ["create_review_alert"]
        )
        verdict = self.fault.evaluate_stations(["ST-T"], query_ts=3600).verdicts["ST-T"]
        self.assertFalse(verdict.blocked)
        self.assertEqual(verdict.effective_derate_ratio, 1.0)

    def test_missing_credential_with_high_thermal_warning_escalates_emergency(self) -> None:
        receipt = self.adjudicator.adjudicate_case(
            {
                "case_id": "CASE-T-ESC",
                "station_id": "ST-T",
                "as_of_ts": 3600,
                "warning": _thermal_warning(),
            }
        )
        d = receipt.to_dict()
        self.assertEqual(d["ruling"], "EMERGENCY_CUTOFF_FROM_DELAYED_WARNING")
        self.assertTrue(d["blocked"])
        self.assertEqual(
            d["restoration_basis_code"],
            "EMERGENCY_STOP_NO_VALID_CLEARANCE_CREDENTIAL",
        )
        verdict = self.fault.evaluate_stations(["ST-T"], query_ts=3600).verdicts["ST-T"]
        self.assertTrue(verdict.blocked)
        self.assertEqual(verdict.winning_action, "EMERGENCY_THERMAL_CUTOFF")
        self.assertEqual(verdict.winning_rule_id, "FR-THERM-LATE-WN-T-001")

    def test_expired_credential_is_treated_as_no_valid_clearance(self) -> None:
        receipt = self.adjudicator.adjudicate_case(
            {
                "case_id": "CASE-T-EXPIRED",
                "station_id": "ST-T",
                "as_of_ts": 5000,
                "clearance": _credential(issued_at=1000, valid_until=4000),
                "warning": _thermal_warning(observed_at=4500, received_at=5000),
            }
        )
        self.assertEqual(receipt.ruling, "EMERGENCY_CUTOFF_FROM_DELAYED_WARNING")


class TestLedgerRetryIdempotency(unittest.TestCase):
    """INV-11: same recall order retries must not write duplicate ledger rows."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger_retry.sqlite3"
        self.runtime = EvChargerRecallRuntime(db_path=self.db_path)
        self.runtime.bootstrap_sample_state(force_reload=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_same_query_id_retry_writes_single_ledger_record(self) -> None:
        first = self.runtime.execute_recall_order(SAMPLE_RECALL_QUERY)
        second = self.runtime.execute_recall_order(SAMPLE_RECALL_QUERY)
        qid = SAMPLE_RECALL_QUERY["query_id"]

        self.assertEqual(first["ledger"]["query_id"], qid)
        self.assertEqual(first["ledger"]["ledger_id"], second["ledger"]["ledger_id"])
        self.assertTrue(first["ledger"]["conserved"])
        self.assertTrue(second["ledger"]["conserved"])

        registry = self.runtime.ledger.get_recall_order(qid)
        self.assertIsNotNone(registry)
        self.assertEqual(registry["retry_count"], 1)
        self.assertEqual(self.runtime.ledger.count_order_ledger_rows(qid), 1)
        self.assertFalse(first["ledger_idempotency"]["duplicate"])
        self.assertTrue(first["ledger_idempotency"]["created"])
        self.assertTrue(second["ledger_idempotency"]["duplicate"])
        self.assertEqual(second["ledger_idempotency"]["retry_count"], 1)
        self.assertEqual(second["ledger_idempotency"]["physical_ledger_rows_for_query"], 1)

        # A third retry keeps the same original ledger id and increments counter.
        third = self.runtime.execute_recall_order(SAMPLE_RECALL_QUERY)
        self.assertEqual(third["ledger"]["ledger_id"], first["ledger"]["ledger_id"])
        self.assertEqual(self.runtime.ledger.count_order_ledger_rows(qid), 1)
        self.assertEqual(self.runtime.ledger.get_recall_order(qid)["retry_count"], 2)

    def test_standard_pipeline_remains_append_only_when_idempotency_disabled(self) -> None:
        # Existing semantics: explicit pipeline runs each produce a ledger row.
        r1 = self.runtime.execute_recall_pipeline(SAMPLE_RECALL_QUERY)
        r2 = self.runtime.execute_recall_pipeline(SAMPLE_RECALL_QUERY)
        self.assertNotEqual(r1["ledger"]["ledger_id"], r2["ledger"]["ledger_id"])
        self.assertEqual(self.runtime.ledger.count_order_ledger_rows(SAMPLE_RECALL_QUERY["query_id"]), 2)
        self.assertIsNone(r1["ledger_idempotency"])


class TestReinstatementScenarioAndHttp(unittest.TestCase):
    """End-to-end shipped scenario + CLI + HTTP dispatch coverage."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "scenario.sqlite3"
        self.runtime = EvChargerRecallRuntime(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_shipped_scenario_report_satisfies_all_four_invariants(self) -> None:
        scenario = load_json_file(SCENARIO_PATH)
        report = self.runtime.run_reinstatement_scenario(scenario)
        receipt = report["adjudication_receipt"]
        self.assertEqual(receipt["ruling"], RULING_DERATE_OBSERVATION)
        self.assertIn("复服口径", receipt["restoration_basis_label_zh"])

        guard = report["stale_telemetry_guard"]
        self.assertFalse(guard["accepted"])
        self.assertEqual(
            guard["reason_code"], "STALE_TELEMETRY_CANNOT_OVERWRITE_NEWER_EMERGENCY"
        )

        cas = report["throttle_cas"]
        self.assertTrue(cas["older_plan_rejected"])
        self.assertEqual(cas["older_reason_code"], "STALE_PLAN_OLDER_THAN_CURRENT")
        self.assertTrue(cas["newer_values_preserved"])

        retry = report["ledger_retry"]
        self.assertTrue(retry["same_ledger_id"])
        self.assertEqual(retry["physical_ledger_rows_for_query"], 1)
        self.assertEqual(retry["retry_count"], 1)

    def test_cli_adjudicate_command_runs_scenario(self) -> None:
        out = run_cli(
            [
                "--db-path", str(self.db_path),
                "adjudicate",
                "--scenario-file", str(SCENARIO_PATH),
            ]
        )
        self.assertEqual(out["scenario_id"], "RS-SCENE-20261206-001")
        self.assertEqual(
            out["adjudication_receipt"]["ruling"],
            RULING_DERATE_OBSERVATION,
        )

    def test_http_new_endpoints_and_recall_order_retry(self) -> None:
        scenario = load_json_file(SCENARIO_PATH)

        # Full scenario over HTTP.
        status, body = dispatch(
            "POST", "/api/reinstatement/scenario", {"scenario": scenario}, runtime=self.runtime
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["adjudication_receipt"]["ruling"], RULING_DERATE_OBSERVATION)

        # Single case endpoint with a compact inline case on a fresh station.
        status, body = dispatch(
            "POST",
            "/api/reinstatement/cases",
            {
                "case_id": "HTTP-CASE-1",
                "station_id": "ST-HTTP",
                "as_of_ts": 3600,
                "clearance": _credential(station_id="ST-HTTP"),
                "warning": _thermal_warning(station_id="ST-HTTP"),
            },
            runtime=self.runtime,
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["ruling"], RULING_DERATE_OBSERVATION)
        self.assertIn("复服口径", body["restoration_basis_label_zh"])

        # Telemetry guard endpoint returns 202 for rejected stale record.
        status, body = dispatch(
            "POST",
            "/api/telemetry/ingest",
            {
                "station_id": "ST-HZ-005",
                "observed_at": 1796515800,
                "received_at": 1796523600,
                "as_of_ts": 1796523600,
                "state": "HEALTHY",
            },
            runtime=self.runtime,
        )
        self.assertIn(status, (200, 202))
        self.assertFalse(body["accepted"])

        # CAS endpoint rejects the stale older plan.
        status, body = dispatch(
            "POST",
            "/api/throttles/cas",
            {
                "schedule": {
                    "schedule_id": "GT-HTTP-CAS",
                    "feeder_id": "FD-HTTP-CAS",
                    "start_ts": 1000,
                    "end_ts": 9000,
                    "feeder_cap_kw": 800.0,
                    "current_load_kw": 512.0,
                    "max_concurrent_stalls": 10,
                    "active_stalls": 5,
                    "tariff_band": "SHOULDER",
                    "updated_at": 2000,
                }
            },
            runtime=self.runtime,
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["applied"])
        status, body = dispatch(
            "POST",
            "/api/throttles/cas",
            {
                "schedule": {
                    "schedule_id": "GT-HTTP-CAS",
                    "feeder_id": "FD-HTTP-CAS",
                    "start_ts": 1000,
                    "end_ts": 9000,
                    "feeder_cap_kw": 800.0,
                    "current_load_kw": 768.0,
                    "max_concurrent_stalls": 10,
                    "active_stalls": 9,
                    "tariff_band": "PEAK_SHEDDING",
                    "updated_at": 1000,
                }
            },
            runtime=self.runtime,
        )
        self.assertEqual(status, 200, body)
        self.assertFalse(body["applied"])
        self.assertEqual(body["reason_code"], "STALE_PLAN_OLDER_THAN_CURRENT")

        # Dedicated retry-safe recall endpoint: two POSTs -> one ledger row.
        query = dict(SAMPLE_RECALL_QUERY, query_id="Q-HTTP-ORDER-1")
        s1, b1 = dispatch("POST", "/api/recall/order", {"query": query}, runtime=self.runtime)
        s2, b2 = dispatch("POST", "/api/recall/order", {"query": query}, runtime=self.runtime)
        self.assertEqual(s1, 200, b1)
        self.assertEqual(s2, 200, b2)
        self.assertEqual(b1["ledger"]["ledger_id"], b2["ledger"]["ledger_id"])
        self.assertTrue(b2["ledger_idempotency"]["duplicate"])
        self.assertEqual(b2["ledger_idempotency"]["physical_ledger_rows_for_query"], 1)

        # Routes manifest advertises the new endpoints.
        _, routes_body = dispatch("GET", "/routes", None, runtime=self.runtime)
        paths = {item["path"] for item in routes_body["routes"]}
        for path in (
            "/api/recall/order",
            "/api/telemetry/ingest",
            "/api/throttles/cas",
            "/api/reinstatement/cases",
            "/api/reinstatement/scenario",
        ):
            self.assertIn(path, paths)

    def test_invalid_case_payload_returns_400(self) -> None:
        status, body = dispatch(
            "POST", "/api/reinstatement/cases", {"station_id": "ST-X"}, runtime=self.runtime
        )
        self.assertEqual(status, 400)
        self.assertIn("error", body)


if __name__ == "__main__":
    unittest.main()
