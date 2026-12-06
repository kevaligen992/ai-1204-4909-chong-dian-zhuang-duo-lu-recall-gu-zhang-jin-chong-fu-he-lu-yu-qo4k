"""Unit tests for M3 pile_fault_barrier including  priority and  overlapping windows."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ev_charger_recall.core.grid_state_db import GridStateDatabase
from ev_charger_recall.pile_fault_barrier.contracts import FaultRuleRecord
from ev_charger_recall.pile_fault_barrier.outage_arbitrator import merge_outage_intervals
from ev_charger_recall.pile_fault_barrier.service import PileFaultBarrierService


class TestPileFaultBarrier(unittest.TestCase):
    """Tests for fault priority arbitration, overlapping windows, and SQLite WAL."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "fault_test.sqlite3"
        self.db = GridStateDatabase(self.db_path)
        self.svc = PileFaultBarrierService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_emergency_thermal_cutoff_overrides_newer_allow_and_derate(self) -> None:
        """explicit action priority prevents newer low-priority ALLOW/DERATE from masking cutoff."""
        self.svc.register_rules(
            [
                {
                    "rule_id": "R-ALLOW-NEW",
                    "station_id": "ST-1",
                    "action": "MANUAL_ALLOW_OVERRIDE",
                    "severity": 15,
                    "start_ts": 1000,
                    "end_ts": 5000,
                    "updated_at": 4900,
                    "reason": "stale operator allow",
                },
                {
                    "rule_id": "R-THERM-OLD",
                    "station_id": "ST-1",
                    "action": "EMERGENCY_THERMAL_CUTOFF",
                    "severity": 100,
                    "start_ts": 1000,
                    "end_ts": 3000,
                    "updated_at": 1100,
                    "reason": "coolant overtemp 68C",
                },
                {
                    "rule_id": "R-DERATE-MID",
                    "station_id": "ST-1",
                    "action": "PARTIAL_POWER_DERATE",
                    "severity": 35,
                    "derate_ratio": 0.6,
                    "start_ts": 1000,
                    "end_ts": 4000,
                    "updated_at": 3000,
                    "reason": "rectifier derate",
                },
            ]
        )
        snap = self.svc.evaluate_stations(["ST-1"], query_ts=2000)
        v = snap.verdicts["ST-1"]
        self.assertTrue(v.blocked)
        self.assertEqual(v.winning_action, "EMERGENCY_THERMAL_CUTOFF")
        self.assertEqual(v.winning_rule_id, "R-THERM-OLD")
        self.assertEqual(v.effective_derate_ratio, 0.0)

    def test_overlapping_maintenance_windows_merge_without_double_count(self) -> None:
        """overlapping [1000, 2000) and [1500, 3000) merge to single [1000, 3000) = 2000s."""
        self.svc.register_rules(
            [
                {
                    "rule_id": "M-A",
                    "station_id": "ST-3",
                    "action": "SCHEDULED_MAINTENANCE",
                    "severity": 60,
                    "start_ts": 1000,
                    "end_ts": 2000,
                    "updated_at": 900,
                    "reason": "window A",
                },
                {
                    "rule_id": "M-B",
                    "station_id": "ST-3",
                    "action": "SCHEDULED_MAINTENANCE",
                    "severity": 60,
                    "start_ts": 1500,
                    "end_ts": 3000,
                    "updated_at": 950,
                    "reason": "window B",
                },
                {
                    "rule_id": "M-C",
                    "station_id": "ST-3",
                    "action": "SCHEDULED_MAINTENANCE",
                    "severity": 60,
                    "start_ts": 4000,
                    "end_ts": 4600,
                    "updated_at": 960,
                    "reason": "separate window C",
                },
            ]
        )
        merged = self.svc.inspect_merged_outage("ST-3")
        self.assertEqual(merged["merged_window_count"], 2)
        self.assertEqual(merged["total_outage_seconds"], 2600)
        self.assertEqual(merged["windows"][0]["start_ts"], 1000)
        self.assertEqual(merged["windows"][0]["end_ts"], 3000)

    def test_half_open_boundary_blocks_start_and_releases_exact_end(self) -> None:
        """strict [start_ts, end_ts) blocks at start_ts and releases cleanly at end_ts."""
        self.svc.register_rules(
            [
                {
                    "rule_id": "R-EDGE",
                    "station_id": "ST-9",
                    "action": "OFFLINE_HEARTBEAT_LOST",
                    "severity": 85,
                    "start_ts": 2000,
                    "end_ts": 3000,
                    "updated_at": 1990,
                    "reason": "heartbeat lost",
                }
            ]
        )
        self.assertFalse(self.svc.evaluate_stations(["ST-9"], query_ts=1999).verdicts["ST-9"].blocked)
        self.assertTrue(self.svc.evaluate_stations(["ST-9"], query_ts=2000).verdicts["ST-9"].blocked)
        self.assertTrue(self.svc.evaluate_stations(["ST-9"], query_ts=2999).verdicts["ST-9"].blocked)
        self.assertFalse(self.svc.evaluate_stations(["ST-9"], query_ts=3000).verdicts["ST-9"].blocked)

    def test_invalid_inverted_window_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            FaultRuleRecord.from_dict(
                {
                    "rule_id": "BAD-WIN",
                    "station_id": "ST-X",
                    "action": "SCHEDULED_MAINTENANCE",
                    "start_ts": 3000,
                    "end_ts": 3000,
                }
            )

    def test_partial_derate_takes_strictest_ratio_without_blocking(self) -> None:
        self.svc.register_rules(
            [
                {
                    "rule_id": "D-1",
                    "station_id": "ST-7",
                    "action": "PARTIAL_POWER_DERATE",
                    "severity": 35,
                    "derate_ratio": 0.75,
                    "start_ts": 1000,
                    "end_ts": 5000,
                    "updated_at": 1000,
                    "reason": "derate 75%",
                },
                {
                    "rule_id": "D-2",
                    "station_id": "ST-7",
                    "action": "PARTIAL_POWER_DERATE",
                    "severity": 35,
                    "derate_ratio": 0.55,
                    "start_ts": 1000,
                    "end_ts": 5000,
                    "updated_at": 1100,
                    "reason": "derate 55%",
                },
            ]
        )
        v = self.svc.evaluate_stations(["ST-7"], query_ts=2500).verdicts["ST-7"]
        self.assertFalse(v.blocked)
        self.assertAlmostEqual(v.effective_derate_ratio, 0.55, places=6)

    def test_sqlite_wal_epoch_advances_on_register_and_remove(self) -> None:
        self.assertEqual(self.db.get_journal_mode(), "wal")
        ep0, dig0 = self.svc.current_epoch()
        ep1, dig1 = self.svc.register_rules(
            [
                {
                    "rule_id": "R-WAL",
                    "station_id": "ST-W",
                    "action": "GRID_RELAY_TRIP",
                    "severity": 80,
                    "start_ts": 100,
                    "end_ts": 200,
                    "updated_at": 100,
                    "reason": "relay trip",
                }
            ]
        )
        self.assertGreater(ep1, ep0)
        self.assertNotEqual(dig1, dig0)
        removed, ep2, dig2 = self.svc.remove_rule("R-WAL")
        self.assertTrue(removed)
        self.assertGreater(ep2, ep1)
        self.assertNotEqual(dig2, dig1)
        self.assertEqual(merge_outage_intervals([]), ())


if __name__ == "__main__":
    unittest.main()
