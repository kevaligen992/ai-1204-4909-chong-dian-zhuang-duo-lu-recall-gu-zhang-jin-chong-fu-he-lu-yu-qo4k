"""Data contracts for multi-channel score calibration, RRF rank fusion, and IPS position debiasing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FusionConfig:
    """Hyperparameters governing Welford Z-score, quantile calibration, RRF, and IPS debiasing."""

    rrf_k: float = 45.0
    zscore_weight: float = 0.35
    quantile_weight: float = 0.25
    rrf_weight: float = 0.40
    variance_epsilon: float = 1e-9
    position_decay: float = 0.42
    position_eta: float = 0.85
    propensity_clip_floor: float = 0.18
    channel_weights: dict[str, float] = field(
        default_factory=lambda: {
            "corridor_geo": 0.42,
            "fast_power_pref": 0.33,
            "driver_history": 0.25,
        }
    )

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> FusionConfig:
        cfg = (policy or {}).get("fusion", {})
        weights = dict(cfg.get("channel_weights", {})) or {
            "corridor_geo": 0.42,
            "fast_power_pref": 0.33,
            "driver_history": 0.25,
        }
        return cls(
            rrf_k=max(1.0, float(cfg.get("rrf_k", 45.0))),
            zscore_weight=float(cfg.get("zscore_weight", 0.35)),
            quantile_weight=float(cfg.get("quantile_weight", 0.25)),
            rrf_weight=float(cfg.get("rrf_weight", 0.40)),
            variance_epsilon=max(1e-12, float(cfg.get("variance_epsilon", 1e-9))),
            position_decay=max(0.0, float(cfg.get("position_decay", 0.42))),
            position_eta=max(0.1, float(cfg.get("position_eta", 0.85))),
            propensity_clip_floor=min(1.0, max(0.05, float(cfg.get("propensity_clip_floor", 0.18)))),
            channel_weights={str(k): float(v) for k, v in weights.items()},
        )


@dataclass(frozen=True)
class ChannelCalibrationStats:
    """Numerically stable summary statistics for a single retrieval channel."""

    channel_name: str
    sample_count: int
    mean: float
    std: float
    is_constant_variance: bool
    ips_applied: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel_name": self.channel_name,
            "sample_count": self.sample_count,
            "mean": round(self.mean, 6),
            "std": round(self.std, 6),
            "is_constant_variance": self.is_constant_variance,
            "ips_applied": self.ips_applied,
        }


@dataclass(frozen=True)
class FusedStationCandidate:
    """Unified ranked station produced by calibrating and fusing all retrieval channels."""

    station_id: str
    fused_score: float
    fused_rank: int
    rrf_component: float
    zscore_component: float
    quantile_component: float
    ips_weight: float
    detour_km: float
    contributing_channels: tuple[str, ...]
    channel_ranks: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "fused_score": round(self.fused_score, 6),
            "fused_rank": self.fused_rank,
            "rrf_component": round(self.rrf_component, 6),
            "zscore_component": round(self.zscore_component, 6),
            "quantile_component": round(self.quantile_component, 6),
            "ips_weight": round(self.ips_weight, 4),
            "detour_km": round(self.detour_km, 4),
            "contributing_channels": list(self.contributing_channels),
            "channel_ranks": dict(self.channel_ranks),
        }


@dataclass(frozen=True)
class FusionBatchReport:
    """Output bundle containing fused station ranking and per-channel calibration diagnostics."""

    query_id: str
    candidates: tuple[FusedStationCandidate, ...]
    channel_stats: dict[str, ChannelCalibrationStats]
    debiased_channels: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "candidate_count": len(self.candidates),
            "debiased_channels": list(self.debiased_channels),
            "channel_stats": {k: v.to_dict() for k, v in self.channel_stats.items()},
            "candidates": [c.to_dict() for c in self.candidates],
        }
