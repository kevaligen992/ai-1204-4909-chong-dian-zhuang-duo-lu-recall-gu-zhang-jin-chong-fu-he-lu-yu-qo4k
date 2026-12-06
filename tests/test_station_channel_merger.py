"""Unit tests for M2 station_channel_merger including  calibration and  IPS debiasing."""

from __future__ import annotations

import math
import unittest

from ev_charger_recall.route_grid_retriever.contracts import (
    ChannelCandidate,
    RecallChannelBundle,
    RecallQualityMetrics,
)
from ev_charger_recall.station_channel_merger.rank_fusion_engine import (
    compute_empirical_quantiles,
    compute_examination_propensity,
    welford_mean_std,
)
from ev_charger_recall.station_channel_merger.service import StationChannelMergerService


def _make_bundle(
    geo_scores: dict[str, float],
    power_scores: dict[str, float],
    hist_scores: dict[str, float],
    display_positions: dict[str, int] | None = None,
) -> RecallChannelBundle:
    pos = display_positions or {"ST-1": 1, "ST-2": 4, "ST-3": 8}
    detours = {"ST-1": 1.2, "ST-2": 1.4, "ST-3": 1.6}

    def _build_channel(name: str, scores: dict[str, float]) -> tuple[ChannelCandidate, ...]:
        ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        return tuple(
            ChannelCandidate(
                station_id=sid,
                channel_name=name,
                raw_score=val,
                channel_rank=idx,
                detour_km=detours.get(sid, 1.5),
                historical_display_pos=pos.get(sid, 1),
            )
            for idx, (sid, val) in enumerate(ordered, start=1)
        )

    channels = {
        "corridor_geo": _build_channel("corridor_geo", geo_scores),
        "fast_power_pref": _build_channel("fast_power_pref", power_scores),
        "driver_history": _build_channel("driver_history", hist_scores),
    }
    metrics = RecallQualityMetrics(
        recall_at_k=1.0,
        ndcg_at_k=1.0,
        precision_at_k=1.0,
        channel_hit_counts={k: len(v) for k, v in channels.items()},
        unique_recalled_count=len(set(geo_scores) | set(power_scores) | set(hist_scores)),
        empty_hit_flag=False,
        zero_recall_reason="",
    )
    return RecallChannelBundle(
        query_id="Q-M2-01",
        channels=channels,
        station_index={},
        detour_km_by_station=detours,
        metrics=metrics,
    )


class TestStationChannelMerger(unittest.TestCase):
    """Tests for Welford calibration, RRF scale invariance, and IPS debiasing."""

    def test_welford_handles_large_offset_constant_and_tiny_variance(self) -> None:
        """1e5 + eps constant/tiny variance avoids catastrophic cancellation and NaN."""
        mean_c, std_c, is_const = welford_mean_std([100000.0001, 100000.0001, 100000.0001])
        self.assertTrue(is_const)
        self.assertEqual(std_c, 0.0)
        self.assertAlmostEqual(mean_c, 100000.0001, places=6)

        mean_v, std_v, is_const_v = welford_mean_std([1e8 + 1.0, 1e8 + 2.0, 1e8 + 3.0])
        self.assertFalse(is_const_v)
        self.assertTrue(math.isfinite(std_v))
        self.assertAlmostEqual(std_v, math.sqrt(2.0 / 3.0), places=6)
        self.assertAlmostEqual(mean_v, 1e8 + 2.0, places=4)

    def test_scale_invariance_under_200x_channel_distortion_and_large_offset(self) -> None:
        """multiplying fast_power_pref by 200x and adding +1e5 to geo preserves exact fused rank."""
        svc = StationChannelMergerService()
        baseline = _make_bundle(
            geo_scores={"ST-1": 0.90, "ST-2": 0.82, "ST-3": 0.70},
            power_scores={"ST-1": 0.75, "ST-2": 0.95, "ST-3": 0.60},
            hist_scores={"ST-1": 0.80, "ST-2": 0.78, "ST-3": 0.50},
            display_positions={"ST-1": 1, "ST-2": 1, "ST-3": 1},
        )
        distorted = _make_bundle(
            geo_scores={"ST-1": 100000.90, "ST-2": 100000.82, "ST-3": 100000.70},
            power_scores={"ST-1": 150.0, "ST-2": 190.0, "ST-3": 120.0},
            hist_scores={"ST-1": 0.80, "ST-2": 0.78, "ST-3": 0.50},
            display_positions={"ST-1": 1, "ST-2": 1, "ST-3": 1},
        )
        rep_base = svc.merge(baseline, enable_ips=False)
        rep_dist = svc.merge(distorted, enable_ips=False)
        self.assertEqual(
            [c.station_id for c in rep_base.candidates],
            [c.station_id for c in rep_dist.candidates],
        )
        for cb, cd in zip(rep_base.candidates, rep_dist.candidates):
            self.assertAlmostEqual(cb.fused_score, cd.fused_score, places=5)

    def test_position_bias_ips_lifts_underexposed_lower_rank_station(self) -> None:
        """clipped SNIPS debiasing corrects rank-1 exposure bias on driver_history."""
        svc = StationChannelMergerService()
        bundle = _make_bundle(
            geo_scores={"ST-1": 0.85, "ST-2": 0.85},
            power_scores={"ST-1": 0.85, "ST-2": 0.85},
            # ST-1 was shown at pos 1 (high exposure), ST-2 buried at pos 8 (low exposure)
            hist_scores={"ST-1": 0.72, "ST-2": 0.62},
            display_positions={"ST-1": 1, "ST-2": 8},
        )
        biased = svc.merge(bundle, enable_ips=False)
        debiased = svc.merge(bundle, enable_ips=True)
        self.assertEqual(biased.candidates[0].station_id, "ST-1")
        self.assertEqual(debiased.candidates[0].station_id, "ST-2")
        self.assertIn("driver_history", debiased.debiased_channels)

    def test_propensity_clip_floor_prevents_weight_explosion(self) -> None:
        """extreme display positions are clipped at propensity_clip_floor."""
        p_pos1 = compute_examination_propensity(1, decay=0.42, eta=0.85, clip_floor=0.18)
        p_pos500 = compute_examination_propensity(500, decay=0.42, eta=0.85, clip_floor=0.18)
        self.assertAlmostEqual(p_pos1, 1.0, places=6)
        self.assertAlmostEqual(p_pos500, 0.18, places=6)

    def test_empirical_quantiles_handle_ties_and_singleton(self) -> None:
        self.assertEqual(compute_empirical_quantiles([42.0]), [0.5])
        qs = compute_empirical_quantiles([10.0, 20.0, 20.0, 40.0])
        self.assertAlmostEqual(qs[0], 0.0, places=6)
        self.assertAlmostEqual(qs[1], 0.5, places=6)
        self.assertAlmostEqual(qs[2], 0.5, places=6)
        self.assertAlmostEqual(qs[3], 1.0, places=6)

    def test_empty_channel_bundle_merges_cleanly(self) -> None:
        svc = StationChannelMergerService()
        empty_bundle = _make_bundle({}, {}, {})
        rep = svc.merge(empty_bundle)
        self.assertEqual(rep.candidates, ())
        self.assertTrue(rep.channel_stats["corridor_geo"].is_constant_variance)


if __name__ == "__main__":
    unittest.main()
