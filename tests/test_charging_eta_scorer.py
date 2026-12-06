"""Unit tests for M6 charging_eta_scorer including derate ETA impact and upstream digest invalidation."""

from __future__ import annotations

import unittest

from ev_charger_recall.charging_eta_scorer.service import ChargingEtaScorerService
from ev_charger_recall.connector_compat_gate.contracts import (
    ConnectorCompatBatch,
    ConnectorCompatVerdict,
)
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
    DriverRecallQuery,
    StationCatalogEntry,
)
from ev_charger_recall.station_channel_merger.contracts import (
    FusedStationCandidate,
    FusionBatchReport,
)


def _build_fixture(
    derate_b: float = 1.0,
    fault_epoch: int = 1,
    fault_digest: str = "fdig-1",
    throttle_epoch: int = 1,
    throttle_digest: str = "tdig-1",
    queue_a: int = 0,
    busy_a: int = 2,
    feeder_kw_a: float = 400.0,
):
    q = DriverRecallQuery.from_dict(
        {
            "query_id": "Q-M6-01",
            "driver_id": "DRV-6",
            "query_ts": 1764844200,
            "origin_lat": 30.21,
            "origin_lon": 120.21,
            "dest_lat": 30.24,
            "dest_lon": 120.25,
            "preferred_min_kw": 240.0,
            "required_charge_kw": 90.0,
            "battery_soc_pct": 20.0,
            "target_soc_pct": 80.0,
            "battery_capacity_kwh": 75.0,
            "vehicle_voltage_v": 800,
            "connector_protocol": "GB_T_2015_DC",
        }
    )
    st_a = StationCatalogEntry.from_dict(
        {
            "station_id": "ST-A",
            "station_name": "Alpha",
            "feeder_id": "FD-A",
            "lat": 30.21,
            "lon": 120.21,
            "rated_kw": 240.0,
            "voltage_range_v": [400, 1000],
            "protocols": ["GB_T_2015_DC"],
            "total_stalls": 8,
            "busy_stalls": busy_a,
            "queue_cars": queue_a,
        }
    )
    st_b = StationCatalogEntry.from_dict(
        {
            "station_id": "ST-B",
            "station_name": "Beta",
            "feeder_id": "FD-B",
            "lat": 30.22,
            "lon": 120.22,
            "rated_kw": 360.0,
            "voltage_range_v": [400, 1000],
            "protocols": ["GB_T_2015_DC"],
            "total_stalls": 12,
            "busy_stalls": 2,
            "queue_cars": 0,
        }
    )
    fusion = FusionBatchReport(
        query_id=q.query_id,
        candidates=(
            FusedStationCandidate("ST-A", 0.80, 1, 0.8, 0.8, 0.8, 1.0, 2.0, ("corridor_geo",), {"corridor_geo": 1}),
            FusedStationCandidate("ST-B", 0.80, 2, 0.8, 0.8, 0.8, 1.0, 2.0, ("corridor_geo",), {"corridor_geo": 2}),
        ),
        channel_stats={},
        debiased_channels=(),
    )
    fault = FaultBarrierSnapshot(
        query_ts=q.query_ts,
        fault_epoch=fault_epoch,
        fault_digest=fault_digest,
        verdicts={
            "ST-A": StationFaultVerdict("ST-A", False, "HEALTHY", "", 0, 1.0, (), (), 0, "ok"),
            "ST-B": StationFaultVerdict(
                "ST-B",
                False,
                "PARTIAL_POWER_DERATE" if derate_b < 1.0 else "HEALTHY",
                "D1" if derate_b < 1.0 else "",
                35 if derate_b < 1.0 else 0,
                derate_b,
                (),
                (),
                0,
                "derated" if derate_b < 1.0 else "ok",
            ),
        },
    )
    throttle = GridThrottleSnapshot(
        query_ts=q.query_ts,
        throttle_epoch=throttle_epoch,
        throttle_digest=throttle_digest,
        verdicts={
            "ST-A": FeederThrottleVerdict("ST-A", "FD-A", False, feeder_kw_a, 6, "", "SHOULDER", "fpA", False, "ok"),
            "ST-B": FeederThrottleVerdict("ST-B", "FD-B", False, 500.0, 10, "", "SHOULDER", "fpB", False, "ok"),
        },
        cache_telemetry=ThrottleCacheTelemetry(0, 2, 0, 2, throttle_epoch, throttle_digest),
    )
    compat = ConnectorCompatBatch(
        query_id=q.query_id,
        vehicle_protocol=q.connector_protocol,
        vehicle_voltage_v=q.vehicle_voltage_v,
        fault_epoch=fault_epoch,
        fault_digest=fault_digest,
        throttle_epoch=throttle_epoch,
        throttle_digest=throttle_digest,
        eligible_station_ids=("ST-A", "ST-B"),
        compat_rejected_ids=(),
        ood_rejected_ids=(),
        upstream_excluded_ids=(),
        verdicts={
            "ST-A": ConnectorCompatVerdict("ST-A", True, False, "COMPATIBLE_VERIFIED", "GB_T_2015_DC", 800, (400, 1000), 0.96, 0.89, 0.45, "ok"),
            "ST-B": ConnectorCompatVerdict("ST-B", True, False, "COMPATIBLE_VERIFIED", "GB_T_2015_DC", 800, (400, 1000), 0.97, 0.91, 0.41, "ok"),
        },
    )
    return q, {"ST-A": st_a, "ST-B": st_b}, fusion, fault, throttle, compat


class TestChargingEtaScorer(unittest.TestCase):
    """Tests for ETA scoring, derate penalties, and fault/throttle digest cache invalidation."""

    def test_higher_effective_power_station_ranks_first_when_fusion_tied(self) -> None:
        svc = ChargingEtaScorerService()
        q, idx, fusion, fault, throttle, compat = _build_fixture(derate_b=1.0)
        batch = svc.rank_playable_stations(q, idx, fusion, fault, throttle, compat)
        self.assertEqual(batch.recommendations[0].station_id, "ST-B")
        self.assertLess(batch.recommendations[0].charge_duration_min, batch.recommendations[1].charge_duration_min)

    def test_partial_derate_increases_charge_eta_and_reorders_rank(self) -> None:
        svc = ChargingEtaScorerService()
        q, idx, fusion, fault, throttle, compat = _build_fixture(derate_b=0.25)
        batch = svc.rank_playable_stations(q, idx, fusion, fault, throttle, compat)
        self.assertEqual(batch.recommendations[0].station_id, "ST-A")
        rec_b = next(r for r in batch.recommendations if r.station_id == "ST-B")
        self.assertAlmostEqual(rec_b.effective_kw, 90.0, places=2)
        self.assertGreater(rec_b.charge_duration_min, batch.recommendations[0].charge_duration_min)

    def test_eta_cache_hits_on_same_digests_and_invalidates_on_fault_digest_change(self) -> None:
        """Cross-module digest propagation invalidates ETA cache when fault_digest mutates."""
        svc = ChargingEtaScorerService()
        args1 = _build_fixture(derate_b=1.0, fault_epoch=1, fault_digest="fdig-1")
        b1 = svc.rank_playable_stations(*args1)
        b2 = svc.rank_playable_stations(*args1)
        self.assertFalse(b1.cache_stats.served_from_cache)
        self.assertTrue(b2.cache_stats.served_from_cache)
        self.assertEqual(b2.cache_stats.cache_hits, 1)

        args_mutated = _build_fixture(derate_b=0.35, fault_epoch=2, fault_digest="fdig-2")
        b3 = svc.rank_playable_stations(*args_mutated)
        self.assertFalse(b3.cache_stats.served_from_cache)
        self.assertEqual(b3.cache_stats.digest_invalidations, 1)
        self.assertEqual(b3.recommendations[0].station_id, "ST-A")

    def test_queue_wait_increases_when_stalls_full_and_cars_queued(self) -> None:
        svc = ChargingEtaScorerService()
        args_free = _build_fixture(queue_a=0, busy_a=2)
        args_busy = _build_fixture(queue_a=4, busy_a=8)
        b_free = svc.rank_playable_stations(*args_free)
        b_busy = svc.rank_playable_stations(*args_busy)
        eta_free = next(r for r in b_free.recommendations if r.station_id == "ST-A").queue_wait_min
        eta_busy = next(r for r in b_busy.recommendations if r.station_id == "ST-A").queue_wait_min
        self.assertEqual(eta_free, 0.0)
        self.assertGreater(eta_busy, 10.0)

    def test_feeder_available_kw_caps_effective_charging_power(self) -> None:
        svc = ChargingEtaScorerService()
        args = _build_fixture(feeder_kw_a=80.0)
        batch = svc.rank_playable_stations(*args)
        rec_a = next(r for r in batch.recommendations if r.station_id == "ST-A")
        self.assertAlmostEqual(rec_a.effective_kw, 80.0, places=2)

    def test_summarize_top_eta_handles_empty_playable_batch(self) -> None:
        svc = ChargingEtaScorerService()
        q, idx, fusion, fault, throttle, compat = _build_fixture()
        empty_compat = ConnectorCompatBatch(
            query_id=q.query_id,
            vehicle_protocol=q.connector_protocol,
            vehicle_voltage_v=q.vehicle_voltage_v,
            fault_epoch=1,
            fault_digest="fdig-1",
            throttle_epoch=1,
            throttle_digest="tdig-1",
            eligible_station_ids=(),
            compat_rejected_ids=("ST-A", "ST-B"),
            ood_rejected_ids=(),
            upstream_excluded_ids=(),
            verdicts={},
        )
        batch = svc.rank_playable_stations(q, idx, fusion, fault, throttle, empty_compat)
        summary = svc.summarize_top_eta(batch)
        self.assertEqual(summary["playable_count"], 0)
        self.assertIsNone(summary["best_total_eta_min"])


if __name__ == "__main__":
    unittest.main()
