"""Unit tests for M4 grid_load_throttler including  half-open quotas and  cache invalidation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ev_charger_recall.core.grid_state_db import GridStateDatabase
from ev_charger_recall.grid_load_throttler.contracts import FeederThrottleSchedule
from ev_charger_recall.grid_load_throttler.service import GridLoadThrottlerService


class TestGridLoadThrottler(unittest.TestCase):
    """Tests for half-open peak load quotas and epoch-keyed cache invalidation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "throttle_test.sqlite3"
        self.db = GridStateDatabase(self.db_path)
        self.svc = GridLoadThrottlerService(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_half_open_window_enforces_start_and_releases_exact_end(self) -> None:
        """schedule [1000, 2000) throttles at 1000 and 1999, but opens at exact end 2000."""
        self.svc.register_schedules(
            [
                {
                    "schedule_id": "SCH-PEAK-1",
                    "feeder_id": "FD-1",
                    "start_ts": 1000,
                    "end_ts": 2000,
                    "feeder_cap_kw": 500.0,
                    "current_load_kw": 470.0,
                    "max_concurrent_stalls": 8,
                    "active_stalls": 4,
                    "tariff_band": "PEAK_SHEDDING",
                }
            ]
        )
        before = self.svc.evaluate_stations({"ST-1": "FD-1"}, query_ts=999, required_charge_kw=60.0)
        at_start = self.svc.evaluate_stations({"ST-1": "FD-1"}, query_ts=1000, required_charge_kw=60.0)
        at_end = self.svc.evaluate_stations({"ST-1": "FD-1"}, query_ts=2000, required_charge_kw=60.0)

        self.assertFalse(before.verdicts["ST-1"].throttled)
        self.assertTrue(at_start.verdicts["ST-1"].throttled)
        self.assertEqual(at_start.verdicts["ST-1"].reason, "feeder_kw_headroom_below_required")
        self.assertFalse(at_end.verdicts["ST-1"].throttled)

    def test_concurrent_stall_quota_exhaustion_blocks_even_with_kw_headroom(self) -> None:
        """zero remaining concurrent stall quota throttles even when feeder kW has headroom."""
        self.svc.register_schedules(
            [
                {
                    "schedule_id": "SCH-STALL-FULL",
                    "feeder_id": "FD-2",
                    "start_ts": 1000,
                    "end_ts": 5000,
                    "feeder_cap_kw": 1200.0,
                    "current_load_kw": 300.0,
                    "max_concurrent_stalls": 6,
                    "active_stalls": 6,
                    "tariff_band": "CRITICAL_CAP",
                }
            ]
        )
        snap = self.svc.evaluate_stations({"ST-2": "FD-2"}, query_ts=2000, required_charge_kw=50.0)
        v = snap.verdicts["ST-2"]
        self.assertTrue(v.throttled)
        self.assertEqual(v.remaining_stall_quota, 0)
        self.assertEqual(v.reason, "feeder_concurrent_stall_quota_full")

    def test_cache_hit_and_instant_invalidation_on_schedule_mutation(self) -> None:
        """repeated evaluation hits cache, then updating schedule bumps epoch and invalidates cache."""
        self.svc.register_schedules(
            [
                {
                    "schedule_id": "SCH-CACHE-1",
                    "feeder_id": "FD-C",
                    "start_ts": 1000,
                    "end_ts": 5000,
                    "feeder_cap_kw": 1000.0,
                    "current_load_kw": 400.0,
                    "max_concurrent_stalls": 10,
                    "active_stalls": 2,
                    "tariff_band": "SHOULDER",
                }
            ]
        )
        first = self.svc.evaluate_stations({"ST-C": "FD-C"}, query_ts=2000, required_charge_kw=60.0)
        second = self.svc.evaluate_stations({"ST-C": "FD-C"}, query_ts=2010, required_charge_kw=60.0)
        self.assertFalse(first.verdicts["ST-C"].throttled)
        self.assertFalse(first.verdicts["ST-C"].served_from_cache)
        self.assertTrue(second.verdicts["ST-C"].served_from_cache)
        self.assertEqual(second.cache_telemetry.cache_hits, 1)

        # Mutate feeder load into peak shedding -> must invalidate cache immediately!
        ep_new, dig_new = self.svc.register_schedules(
            [
                {
                    "schedule_id": "SCH-CACHE-1",
                    "feeder_id": "FD-C",
                    "start_ts": 1000,
                    "end_ts": 5000,
                    "feeder_cap_kw": 1000.0,
                    "current_load_kw": 970.0,
                    "max_concurrent_stalls": 10,
                    "active_stalls": 9,
                    "tariff_band": "PEAK_SHEDDING",
                }
            ]
        )
        after = self.svc.evaluate_stations({"ST-C": "FD-C"}, query_ts=2010, required_charge_kw=60.0)
        self.assertTrue(after.verdicts["ST-C"].throttled)
        self.assertFalse(after.verdicts["ST-C"].served_from_cache)
        self.assertEqual(after.throttle_epoch, ep_new)
        self.assertEqual(after.throttle_digest, dig_new)
        self.assertGreaterEqual(after.cache_telemetry.epoch_invalidations, 1)
        self.assertNotEqual(first.verdicts["ST-C"].cache_fingerprint, after.verdicts["ST-C"].cache_fingerprint)

    def test_reserve_margin_deducted_from_available_kw(self) -> None:
        self.svc.register_schedules(
            [
                {
                    "schedule_id": "SCH-RES",
                    "feeder_id": "FD-R",
                    "start_ts": 100,
                    "end_ts": 500,
                    "feeder_cap_kw": 500.0,
                    "current_load_kw": 420.0,
                    "max_concurrent_stalls": 10,
                    "active_stalls": 3,
                }
            ]
        )
        # 500 - 420 - 15 reserve = 65 kW available; requesting 70 kW must throttle
        snap = self.svc.evaluate_stations({"ST-R": "FD-R"}, query_ts=200, required_charge_kw=70.0)
        self.assertAlmostEqual(snap.verdicts["ST-R"].available_kw, 65.0, places=3)
        self.assertTrue(snap.verdicts["ST-R"].throttled)

    def test_invalid_schedule_window_rejected(self) -> None:
        with self.assertRaises(ValueError):
            FeederThrottleSchedule.from_dict(
                {
                    "schedule_id": "SCH-BAD",
                    "feeder_id": "FD-X",
                    "start_ts": 5000,
                    "end_ts": 4000,
                    "feeder_cap_kw": 500.0,
                    "current_load_kw": 100.0,
                    "max_concurrent_stalls": 4,
                    "active_stalls": 1,
                }
            )

    def test_strictest_overlapping_schedule_wins_for_feeder(self) -> None:
        self.svc.register_schedules(
            [
                {
                    "schedule_id": "SCH-LOOSE",
                    "feeder_id": "FD-M",
                    "start_ts": 1000,
                    "end_ts": 4000,
                    "feeder_cap_kw": 1200.0,
                    "current_load_kw": 300.0,
                    "max_concurrent_stalls": 20,
                    "active_stalls": 2,
                    "tariff_band": "SHOULDER",
                },
                {
                    "schedule_id": "SCH-STRICT",
                    "feeder_id": "FD-M",
                    "start_ts": 1500,
                    "end_ts": 2500,
                    "feeder_cap_kw": 400.0,
                    "current_load_kw": 380.0,
                    "max_concurrent_stalls": 6,
                    "active_stalls": 6,
                    "tariff_band": "CRITICAL_CAP",
                },
            ]
        )
        snap = self.svc.evaluate_stations({"ST-M": "FD-M"}, query_ts=2000, required_charge_kw=50.0)
        self.assertTrue(snap.verdicts["ST-M"].throttled)
        self.assertEqual(snap.verdicts["ST-M"].matched_schedule_id, "SCH-STRICT")


if __name__ == "__main__":
    unittest.main()
