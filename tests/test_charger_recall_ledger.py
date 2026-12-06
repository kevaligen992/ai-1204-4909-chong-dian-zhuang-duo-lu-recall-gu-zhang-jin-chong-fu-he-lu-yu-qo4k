"""Unit tests for M7 charger_recall_ledger candidate conservation and atomic JSON export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ev_charger_recall.charger_recall_ledger.conservation_ledger import (
    verify_candidate_conservation,
)
from ev_charger_recall.charger_recall_ledger.service import ChargerRecallLedgerService
from ev_charger_recall.charging_eta_scorer.contracts import (
    ChargingEtaBatch,
    EtaCacheStats,
    EtaRecommendation,
)
from ev_charger_recall.connector_compat_gate.contracts import (
    ConnectorCompatBatch,
    ConnectorCompatVerdict,
)
from ev_charger_recall.core.grid_state_db import GridStateDatabase
from ev_charger_recall.grid_load_throttler.contracts import (
    FeederThrottleVerdict,
    GridThrottleSnapshot,
    ThrottleCacheTelemetry,
)
from ev_charger_recall.pile_fault_barrier.contracts import (
    FaultBarrierSnapshot,
    StationFaultVerdict,
)
from ev_charger_recall.route_grid_retriever.contracts import (
    ChannelCandidate,
    DriverRecallQuery,
    RecallChannelBundle,
    RecallQualityMetrics,
)


def _build_stage_outputs():
    q = DriverRecallQuery.from_dict(
        {
            "query_id": "Q-M7-01",
            "driver_id": "DRV-7",
            "query_ts": 1764844200,
            "origin_lat": 30.21,
            "origin_lon": 120.21,
            "dest_lat": 30.24,
            "dest_lon": 120.25,
        }
    )
    cands = tuple(
        ChannelCandidate(sid, "corridor_geo", 0.9 - i * 0.1, i + 1, 1.0 + i, 1)
        for i, sid in enumerate(["ST-1", "ST-2", "ST-3", "ST-4"])
    )
    recall = RecallChannelBundle(
        query_id=q.query_id,
        channels={"corridor_geo": cands},
        station_index={},
        detour_km_by_station={"ST-1": 1.0, "ST-2": 2.0, "ST-3": 3.0, "ST-4": 4.0},
        metrics=RecallQualityMetrics(1.0, 1.0, 1.0, {"corridor_geo": 4}, 4, False, ""),
    )
    fault = FaultBarrierSnapshot(
        query_ts=q.query_ts,
        fault_epoch=4,
        fault_digest="fdig-4",
        verdicts={
            "ST-1": StationFaultVerdict("ST-1", True, "EMERGENCY_THERMAL_CUTOFF", "R1", 100, 0.0, ("R1",), (), 3600, "overtemp"),
            "ST-2": StationFaultVerdict("ST-2", False, "HEALTHY", "", 0, 1.0, (), (), 0, "ok"),
            "ST-3": StationFaultVerdict("ST-3", False, "HEALTHY", "", 0, 1.0, (), (), 0, "ok"),
            "ST-4": StationFaultVerdict("ST-4", False, "HEALTHY", "", 0, 1.0, (), (), 0, "ok"),
        },
    )
    throttle = GridThrottleSnapshot(
        query_ts=q.query_ts,
        throttle_epoch=5,
        throttle_digest="tdig-5",
        verdicts={
            "ST-1": FeederThrottleVerdict("ST-1", "FD-1", False, 500.0, 8, "", "SHOULDER", "fp1", False, "ok"),
            "ST-2": FeederThrottleVerdict("ST-2", "FD-2", True, 10.0, 0, "S2", "CRITICAL_CAP", "fp2", False, "quota_full"),
            "ST-3": FeederThrottleVerdict("ST-3", "FD-3", False, 500.0, 8, "", "SHOULDER", "fp3", False, "ok"),
            "ST-4": FeederThrottleVerdict("ST-4", "FD-4", False, 500.0, 8, "", "SHOULDER", "fp4", False, "ok"),
        },
        cache_telemetry=ThrottleCacheTelemetry(0, 4, 0, 4, 5, "tdig-5"),
    )
    compat = ConnectorCompatBatch(
        query_id=q.query_id,
        vehicle_protocol="GB_T_2015_DC",
        vehicle_voltage_v=800,
        fault_epoch=4,
        fault_digest="fdig-4",
        throttle_epoch=5,
        throttle_digest="tdig-5",
        eligible_station_ids=("ST-4",),
        compat_rejected_ids=("ST-3",),
        ood_rejected_ids=("ST-3",),
        upstream_excluded_ids=("ST-1", "ST-2"),
        verdicts={
            "ST-3": ConnectorCompatVerdict("ST-3", False, True, "OOD_UNKNOWN_PROTOCOL", "LEGACY", 800, (400, 1000), 0.0, 0.0, 1.0, "ood"),
            "ST-4": ConnectorCompatVerdict("ST-4", True, False, "COMPATIBLE_VERIFIED", "GB_T_2015_DC", 800, (400, 1000), 0.95, 0.90, 0.40, "ok"),
        },
    )
    eta = ChargingEtaBatch(
        query_id=q.query_id,
        fault_epoch=4,
        fault_digest="fdig-4",
        throttle_epoch=5,
        throttle_digest="tdig-5",
        recommendations=(
            EtaRecommendation("ST-4", "Station 4", "FD-4", 1, 0.88, 0.82, 240.0, 1.0, 0.90, 5.0, 0.0, 11.2, 16.2, 8, 4.0),
        ),
        cache_stats=EtaCacheStats(0, 1, 0, 1, False, "eta-key"),
    )
    return q, recall, fault, throttle, compat, eta


class TestChargerRecallLedger(unittest.TestCase):
    """Tests for recall/rejection candidate conservation, SQLite WAL persistence, and atomic JSON export."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger_test.sqlite3"
        self.db = GridStateDatabase(self.db_path)
        self.svc = ChargerRecallLedgerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_conservation_exact_partition_across_fault_throttle_ood_and_playable(self) -> None:
        q, recall, fault, throttle, compat, eta = _build_stage_outputs()
        record = self.svc.record_pipeline_run(q, recall, fault, throttle, compat, eta)
        self.assertTrue(record.conservation.conserved)
        self.assertEqual(record.conservation.recalled_count, 4)
        self.assertEqual(record.conservation.playable_count, 1)
        self.assertEqual(record.conservation.rejected_count, 3)
        self.assertEqual(record.rejection_breakdown["FAULT_BARRIER"], 1)
        self.assertEqual(record.rejection_breakdown["GRID_THROTTLE"], 1)
        self.assertEqual(record.rejection_breakdown["CONNECTOR_OOD"], 1)

    def test_verify_candidate_conservation_detects_missing_and_overlapping_ids(self) -> None:
        missing_res = verify_candidate_conservation(("ST-1", "ST-2"), ("ST-1",), ())
        self.assertFalse(missing_res.conserved)
        self.assertEqual(missing_res.missing_ids, ("ST-2",))

        overlap_res = verify_candidate_conservation(("ST-1", "ST-2"), ("ST-1", "ST-2"), ("ST-2",))
        self.assertFalse(overlap_res.conserved)
        self.assertEqual(overlap_res.duplicate_or_overlap_ids, ("ST-2",))

    def test_sqlite_wal_persists_and_retrieves_ledger_by_id(self) -> None:
        q, recall, fault, throttle, compat, eta = _build_stage_outputs()
        record = self.svc.record_pipeline_run(q, recall, fault, throttle, compat, eta)
        fetched = self.svc.get_record(record.ledger_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["record_checksum"], record.record_checksum)
        self.assertEqual(fetched["fault_epoch"], 4)
        self.assertEqual(fetched["throttle_epoch"], 5)

    def test_atomic_json_export_writes_valid_payload_without_leftover_temp_files(self) -> None:
        q, recall, fault, throttle, compat, eta = _build_stage_outputs()
        self.svc.record_pipeline_run(q, recall, fault, throttle, compat, eta)
        export_path = Path(self._tmp.name) / "exports" / "ledger_dump.json"
        receipt = self.svc.export_atomic_json(export_path)
        self.assertTrue(export_path.is_file())
        self.assertEqual(receipt.record_count, 1)
        self.assertTrue(receipt.all_conserved)
        loaded = json.loads(export_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["export_checksum"], receipt.export_checksum)
        leftovers = list(export_path.parent.glob(".ledger_tmp_*"))
        self.assertEqual(leftovers, [])

    def test_zero_recalled_candidates_is_conserved(self) -> None:
        res = verify_candidate_conservation((), (), ())
        self.assertTrue(res.conserved)
        self.assertEqual(res.recalled_count, 0)

    def test_list_recent_respects_limit_ordering(self) -> None:
        q, recall, fault, throttle, compat, eta = _build_stage_outputs()
        self.svc.record_pipeline_run(q, recall, fault, throttle, compat, eta, created_at=100)
        self.svc.record_pipeline_run(q, recall, fault, throttle, compat, eta, created_at=200)
        self.svc.record_pipeline_run(q, recall, fault, throttle, compat, eta, created_at=300)
        recent = self.svc.list_recent(limit=2)
        self.assertEqual(len(recent), 2)
        self.assertEqual(recent[0]["created_at"], 300)


if __name__ == "__main__":
    unittest.main()
