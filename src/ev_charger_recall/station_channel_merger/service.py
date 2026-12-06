"""Public service facade for calibrating and merging multi-channel EV recall lists."""

from __future__ import annotations

from typing import Any

from ev_charger_recall.route_grid_retriever.contracts import RecallChannelBundle
from ev_charger_recall.station_channel_merger.contracts import (
    FusionBatchReport,
    FusionConfig,
)
from ev_charger_recall.station_channel_merger.rank_fusion_engine import (
    RankFusionEngine,
    compute_examination_propensity,
    welford_mean_std,
)


class StationChannelMergerService:
    """Merges heterogeneous recall channels with Welford calibration, RRF, and IPS debiasing."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        self.config = FusionConfig.from_policy(policy)
        self._engine = RankFusionEngine(self.config)

    def merge(
        self,
        recall_bundle: RecallChannelBundle,
        debias_channels: tuple[str, ...] = ("driver_history",),
        enable_ips: bool = True,
    ) -> FusionBatchReport:
        """Merge a RecallChannelBundle into a calibrated, position-debiased candidate ranking."""
        candidates, stats = self._engine.fuse_channels(
            channels=recall_bundle.channels,
            detour_km_by_station=recall_bundle.detour_km_by_station,
            debias_channels=debias_channels,
            enable_ips=enable_ips,
        )
        applied = tuple(
            cname for cname, st in sorted(stats.items()) if st.ips_applied
        )
        return FusionBatchReport(
            query_id=recall_bundle.query_id,
            candidates=candidates,
            channel_stats=stats,
            debiased_channels=applied,
        )

    def inspect_channel_stability(self, raw_scores: list[float]) -> dict[str, Any]:
        """Diagnostic helper exposing Welford mean/std and constant-variance flag."""
        mean, std, is_const = welford_mean_std(raw_scores, self.config.variance_epsilon)
        return {
            "count": len(raw_scores),
            "mean": round(mean, 6),
            "std": round(std, 6),
            "is_constant_variance": is_const,
        }

    def estimate_propensity(self, display_pos: int) -> float:
        """Return clipped examination propensity for a historical display position."""
        return compute_examination_propensity(
            display_pos=display_pos,
            decay=self.config.position_decay,
            eta=self.config.position_eta,
            clip_floor=self.config.propensity_clip_floor,
        )
