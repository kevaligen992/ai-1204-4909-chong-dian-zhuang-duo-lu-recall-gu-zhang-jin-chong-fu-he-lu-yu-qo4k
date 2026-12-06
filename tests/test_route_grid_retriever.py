"""Unit tests for M1 route_grid_retriever including  empty-hit safe metrics."""

from __future__ import annotations

import math
import unittest

from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)
from ev_charger_recall.route_grid_retriever.corridor_recall_engine import (
    compute_grid_cell,
    haversine_km,
    point_to_segment_distance_km,
    safe_recall_metrics,
)
from ev_charger_recall.route_grid_retriever.service import RouteGridRetrieverService


def _sample_stations() -> list[StationCatalogEntry]:
    raw = [
        {
            "station_id": "ST-A",
            "station_name": "Alpha Fast Hub",
            "feeder_id": "FD-1",
            "grid_cell": "G1",
            "lat": 30.210,
            "lon": 120.210,
            "rated_kw": 240.0,
            "voltage_range_v": [400, 1000],
            "protocols": ["GB_T_2015_DC"],
            "total_stalls": 10,
            "busy_stalls": 2,
            "queue_cars": 0,
            "historical_display_pos": 1,
            "channel_scores": {"corridor_geo": 0.92, "fast_power_pref": 0.85, "driver_history": 0.80},
        },
        {
            "station_id": "ST-B",
            "station_name": "Beta Ultra Plaza",
            "feeder_id": "FD-2",
            "grid_cell": "G1",
            "lat": 30.230,
            "lon": 120.240,
            "rated_kw": 360.0,
            "voltage_range_v": [400, 1000],
            "protocols": ["GB_T_2015_DC"],
            "total_stalls": 12,
            "busy_stalls": 3,
            "queue_cars": 0,
            "historical_display_pos": 5,
            "channel_scores": {"corridor_geo": 0.86, "fast_power_pref": 0.97, "driver_history": 0.65},
        },
        {
            "station_id": "ST-C",
            "station_name": "Gamma Slow AC",
            "feeder_id": "FD-3",
            "grid_cell": "G2",
            "lat": 30.220,
            "lon": 120.225,
            "rated_kw": 22.0,
            "voltage_range_v": [220, 400],
            "protocols": ["GB_T_2015_AC"],
            "total_stalls": 8,
            "busy_stalls": 1,
            "queue_cars": 0,
            "historical_display_pos": 8,
            "channel_scores": {"corridor_geo": 0.75, "fast_power_pref": 0.10, "driver_history": 0.30},
        },
    ]
    return [StationCatalogEntry.from_dict(item) for item in raw]


def _base_query(**overrides: object) -> DriverRecallQuery:
    base = {
        "query_id": "Q-M1-01",
        "driver_id": "DRV-1",
        "query_ts": 1764844200,
        "origin_lat": 30.205,
        "origin_lon": 120.205,
        "dest_lat": 30.245,
        "dest_lon": 120.255,
        "corridor_radius_km": 8.0,
        "preferred_min_kw": 120.0,
        "required_charge_kw": 80.0,
        "battery_soc_pct": 20.0,
        "target_soc_pct": 80.0,
        "battery_capacity_kwh": 75.0,
        "vehicle_voltage_v": 800,
        "connector_protocol": "GB_T_2015_DC",
        "history_station_ids": ["ST-A"],
        "ground_truth_relevant": ["ST-A", "ST-B"],
    }
    base.update(overrides)
    return DriverRecallQuery.from_dict(base)


class TestRouteGridRetriever(unittest.TestCase):
    """Tests for three-channel corridor recall and  empty-hit safety."""

    def test_three_channel_retrieval_splits_geo_power_and_history(self) -> None:
        svc = RouteGridRetrieverService()
        bundle = svc.recall(_base_query(), _sample_stations())
        self.assertEqual(len(bundle.channels["corridor_geo"]), 3)
        # ST-C is 22kW << 120kW * 0.55 so it must be excluded from fast_power_pref
        power_ids = [c.station_id for c in bundle.channels["fast_power_pref"]]
        self.assertEqual(power_ids, ["ST-B", "ST-A"])
        hist_ids = [c.station_id for c in bundle.channels["driver_history"]]
        self.assertEqual(hist_ids, ["ST-A"])

    def test_empty_corridor_hit_returns_safe_zero_metrics(self) -> None:
        """remote corridor with zero matched stations returns finite 0.0 metrics."""
        svc = RouteGridRetrieverService()
        remote_q = _base_query(
            origin_lat=39.904,
            origin_lon=116.407,
            dest_lat=39.950,
            dest_lon=116.450,
            corridor_radius_km=4.0,
            history_station_ids=[],
        )
        bundle = svc.recall(remote_q, _sample_stations())
        self.assertTrue(bundle.metrics.empty_hit_flag)
        self.assertEqual(bundle.metrics.unique_recalled_count, 0)
        self.assertEqual(bundle.metrics.recall_at_k, 0.0)
        self.assertEqual(bundle.metrics.ndcg_at_k, 0.0)
        self.assertEqual(bundle.metrics.precision_at_k, 0.0)
        self.assertEqual(bundle.metrics.zero_recall_reason, "no_corridor_or_channel_hits")

    def test_empty_ground_truth_and_non_positive_k_do_not_divide_by_zero(self) -> None:
        """empty ground truth or k=0 never raises ZeroDivisionError or produces NaN."""
        m_no_gt = safe_recall_metrics(["ST-A", "ST-B"], [], {"corridor_geo": 2}, k=5)
        self.assertFalse(m_no_gt.empty_hit_flag)
        self.assertEqual(m_no_gt.recall_at_k, 0.0)
        self.assertEqual(m_no_gt.ndcg_at_k, 0.0)
        self.assertEqual(m_no_gt.zero_recall_reason, "no_ground_truth_labels")

        m_zero_k = safe_recall_metrics(["ST-A"], ["ST-A"], {"corridor_geo": 1}, k=0)
        self.assertTrue(m_zero_k.empty_hit_flag)
        self.assertTrue(math.isfinite(m_zero_k.ndcg_at_k))
        self.assertEqual(m_zero_k.zero_recall_reason, "non_positive_k")

    def test_recall_ndcg_perfect_hit_scores_one(self) -> None:
        m = safe_recall_metrics(["ST-A", "ST-B", "ST-C"], ["ST-A", "ST-B"], {"corridor_geo": 3}, k=3)
        self.assertAlmostEqual(m.recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(m.ndcg_at_k, 1.0, places=6)
        self.assertAlmostEqual(m.precision_at_k, 2.0 / 3.0, places=6)

    def test_point_to_segment_distance_handles_degenerate_route_point(self) -> None:
        d_same = point_to_segment_distance_km(30.21, 120.21, 30.21, 120.21, 30.21, 120.21)
        self.assertAlmostEqual(d_same, 0.0, places=6)
        d_hav = haversine_km(30.21, 120.21, 30.22, 120.21)
        self.assertGreater(d_hav, 1.0)
        self.assertLess(d_hav, 1.2)

    def test_build_catalog_assigns_grid_cell_when_missing(self) -> None:
        svc = RouteGridRetrieverService()
        raw = [
            {
                "station_id": "ST-NOG",
                "feeder_id": "FD-9",
                "lat": 30.212,
                "lon": 120.218,
                "rated_kw": 180.0,
            }
        ]
        entries = svc.build_catalog(raw)
        self.assertEqual(entries[0].grid_cell, compute_grid_cell(30.212, 120.218, 0.05))


if __name__ == "__main__":
    unittest.main()
