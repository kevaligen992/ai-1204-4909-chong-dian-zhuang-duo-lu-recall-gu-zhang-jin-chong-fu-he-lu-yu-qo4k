"""End-to-end integration tests covering full 7-module pipeline, CLI commands, and HTTP dispatch."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ev_charger_recall.api import dispatch
from ev_charger_recall.cli import EvChargerRecallRuntime, run_cli


class TestE2EEvChargerRecall(unittest.TestCase):
    """End-to-end tests for CLI, HTTP dispatch, cross-module epoch invalidation, and degraded suites."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e_ev_charger.sqlite3"
        self.runtime = EvChargerRecallRuntime(db_path=self.db_path)
        self.runtime.bootstrap_sample_state(force_reload=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_pipeline_enforces_fault_throttle_compat_and_conservation(self) -> None:
        demo = self.runtime.run_demo_suite()
        self.assertTrue(demo["all_conserved"])
        self.assertEqual(demo["query_count"], 2)
        first = demo["results"][0]
        # ST-HZ-001 has thermal cutoff, ST-HZ-003 has overlapping maintenance
        self.assertIn("ST-HZ-001", first["fault_barrier"]["blocked_station_ids"])
        self.assertIn("ST-HZ-003", first["fault_barrier"]["blocked_station_ids"])
        # ST-HZ-002 is on peak-shedding FD-BJ-01 with insufficient kW headroom for 90kW
        self.assertIn("ST-HZ-002", first["grid_throttler"]["throttled_station_ids"])
        # ST-HZ-004 and ST-HZ-007 survive to playable list
        playable_ids = [p["station_id"] for p in first["playable_chargers"]]
        self.assertIn("ST-HZ-004", playable_ids)
        self.assertIn("ST-HZ-007", playable_ids)
        self.assertTrue(first["ledger"]["conserved"])

    def test_cross_module_epoch_mutation_invalidates_eta_and_throttle_caches(self) -> None:
        sample_q = {
            "query_id": "Q-E2E-PROP",
            "driver_id": "DRV-PROP",
            "query_ts": 1764844200,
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
            "history_station_ids": ["ST-HZ-004", "ST-HZ-007"],
        }
        r1 = self.runtime.execute_recall_pipeline(sample_q)
        r2 = self.runtime.execute_recall_pipeline(sample_q)
        self.assertTrue(r2["eta_cache_stats"]["served_from_cache"])
        self.assertIn("ST-HZ-004", [p["station_id"] for p in r2["playable_chargers"]])

        # Inject an emergency fault on ST-HZ-004 -> fault_epoch bumps, ETA cache invalidates, ST-HZ-004 removed!
        self.runtime.fault_barrier.register_rules(
            [
                {
                    "rule_id": "FR-E2E-CUT-004",
                    "station_id": "ST-HZ-004",
                    "action": "EMERGENCY_THERMAL_CUTOFF",
                    "severity": 100,
                    "start_ts": 1764840000,
                    "end_ts": 1764850000,
                    "updated_at": 1764844100,
                    "reason": "e2e injected thermal fault",
                }
            ]
        )
        r3 = self.runtime.execute_recall_pipeline(sample_q)
        self.assertFalse(r3["eta_cache_stats"]["served_from_cache"])
        self.assertGreaterEqual(r3["eta_cache_stats"]["digest_invalidations"], 1)
        self.assertNotIn("ST-HZ-004", [p["station_id"] for p in r3["playable_chargers"]])
        self.assertIn("ST-HZ-004", r3["fault_barrier"]["blocked_station_ids"])
        self.assertTrue(r3["ledger"]["conserved"])

    def test_cli_demo_degraded_fault_recall_and_ledger_commands(self) -> None:
        db_str = str(self.db_path)
        demo_out = run_cli(["--db-path", db_str, "demo"])
        self.assertEqual(demo_out["mode"], "demo")
        self.assertTrue(demo_out["all_conserved"])

        deg_out = run_cli(["--db-path", db_str, "degraded"])
        self.assertEqual(deg_out["mode"], "degraded")
        self.assertTrue(deg_out["all_conserved"])
        by_id = {s["scenario_id"]: s for s in deg_out["scenarios"]}
        self.assertTrue(by_id["DEG-ZERO-CORRIDOR-HIT"]["empty_hit_flag"])
        self.assertGreater(len(by_id["DEG-OOD-LEGACY-CONNECTOR"]["ood_rejected_ids"]), 0)
        self.assertEqual(by_id["DEG-ALL-STALLS-BLOCKED"]["playable_count"], 0)

        fault_out = run_cli(["--db-path", db_str, "fault", "--station", "ST-HZ-003", "--merged"])
        self.assertEqual(fault_out["merged_window_count"], 1)
        self.assertEqual(fault_out["total_outage_seconds"], 7200)

        export_file = Path(self._tmp.name) / "cli_ledger.json"
        ledger_out = run_cli(["--db-path", db_str, "ledger", "--limit", "10", "--export", str(export_file)])
        self.assertTrue(ledger_out["all_conserved"])
        self.assertTrue(export_file.is_file())
        parsed = json.loads(export_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["export_checksum"], ledger_out["export_receipt"]["export_checksum"])

    def test_http_dispatch_healthz_routes_and_domain_endpoints(self) -> None:
        st_h, body_h = dispatch("GET", "/healthz", None, runtime=self.runtime)
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h["status"], "ok")
        self.assertEqual(body_h["journal_mode"], "wal")

        st_r, body_r = dispatch("GET", "/routes", None, runtime=self.runtime)
        self.assertEqual(st_r, 200)
        paths = {item["path"] for item in body_r["routes"]}
        self.assertIn("/api/recall", paths)
        self.assertIn("/api/faults", paths)
        self.assertIn("/api/throttles", paths)
        self.assertIn("/api/ledger/export", paths)

        st_rec, body_rec = dispatch("POST", "/api/recall", {}, runtime=self.runtime)
        self.assertEqual(st_rec, 200)
        self.assertTrue(body_rec["ledger"]["conserved"])

        st_f, body_f = dispatch(
            "POST",
            "/api/faults",
            {
                "rule_id": "FR-HTTP-99",
                "station_id": "ST-HZ-008",
                "action": "OFFLINE_HEARTBEAT_LOST",
                "severity": 85,
                "start_ts": 1764840000,
                "end_ts": 1764850000,
                "updated_at": 1764844100,
                "reason": "http api offline",
            },
            runtime=self.runtime,
        )
        self.assertEqual(st_f, 200)
        self.assertGreater(body_f["fault_epoch"], body_h["fault_epoch"])

        st_t, body_t = dispatch(
            "POST",
            "/api/throttles",
            {
                "schedule_id": "GT-HTTP-99",
                "feeder_id": "FD-LP-06",
                "start_ts": 1764840000,
                "end_ts": 1764850000,
                "feeder_cap_kw": 300.0,
                "current_load_kw": 290.0,
                "max_concurrent_stalls": 4,
                "active_stalls": 4,
                "tariff_band": "CRITICAL_CAP",
            },
            runtime=self.runtime,
        )
        self.assertEqual(st_t, 200)
        self.assertGreater(body_t["throttle_epoch"], body_h["throttle_epoch"])

        export_path = str(Path(self._tmp.name) / "http_ledger.json")
        st_ex, body_ex = dispatch("POST", "/api/ledger/export", {"export_path": export_path}, runtime=self.runtime)
        self.assertEqual(st_ex, 200)
        self.assertTrue(body_ex["all_conserved"])
        self.assertTrue(Path(export_path).is_file())

    def test_http_dispatch_returns_404_and_400_for_invalid_requests(self) -> None:
        st_404, _ = dispatch("GET", "/api/unknown", None, runtime=self.runtime)
        self.assertEqual(st_404, 404)

        st_400, _ = dispatch("POST", "/api/faults", {"bad": "payload"}, runtime=self.runtime)
        self.assertEqual(st_400, 400)


if __name__ == "__main__":
    unittest.main()
