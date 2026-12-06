"""Data contracts for EV charging queue wait ETA estimation and composite ranking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EtaScorerConfig:
    """Weights and physical speed parameters for travel, queue, and charge ETA scoring."""

    base_session_minutes: float = 24.0
    travel_speed_kmh: float = 42.0
    derate_eta_penalty_factor: float = 1.35
    fusion_weight: float = 0.50
    eta_weight: float = 0.35
    power_headroom_weight: float = 0.15
    max_cache_entries: int = 256

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None) -> EtaScorerConfig:
        cfg = (policy or {}).get("eta_scorer", {})
        return cls(
            base_session_minutes=max(5.0, float(cfg.get("base_session_minutes", 24.0))),
            travel_speed_kmh=max(10.0, float(cfg.get("travel_speed_kmh", 42.0))),
            derate_eta_penalty_factor=max(1.0, float(cfg.get("derate_eta_penalty_factor", 1.35))),
            fusion_weight=float(cfg.get("fusion_weight", 0.50)),
            eta_weight=float(cfg.get("eta_weight", 0.35)),
            power_headroom_weight=float(cfg.get("power_headroom_weight", 0.15)),
            max_cache_entries=max(16, int(cfg.get("max_cache_entries", 256))),
        )


@dataclass(frozen=True)
class EtaRecommendation:
    """Final playable charging station recommendation with ETA breakdown and power headroom."""

    station_id: str
    station_name: str
    feeder_id: str
    final_rank: int
    recommend_score: float
    fused_score: float
    effective_kw: float
    effective_derate_ratio: float
    calibrated_confidence: float
    travel_eta_min: float
    queue_wait_min: float
    charge_duration_min: float
    total_eta_min: float
    free_stalls: int
    detour_km: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "station_name": self.station_name,
            "feeder_id": self.feeder_id,
            "final_rank": self.final_rank,
            "recommend_score": round(self.recommend_score, 6),
            "fused_score": round(self.fused_score, 6),
            "effective_kw": round(self.effective_kw, 2),
            "effective_derate_ratio": round(self.effective_derate_ratio, 4),
            "calibrated_confidence": round(self.calibrated_confidence, 4),
            "travel_eta_min": round(self.travel_eta_min, 2),
            "queue_wait_min": round(self.queue_wait_min, 2),
            "charge_duration_min": round(self.charge_duration_min, 2),
            "total_eta_min": round(self.total_eta_min, 2),
            "free_stalls": self.free_stalls,
            "detour_km": round(self.detour_km, 3),
        }


@dataclass(frozen=True)
class EtaCacheStats:
    """Cache telemetry confirming ETA cache invalidation on fault/throttle digest shifts."""

    cache_hits: int
    cache_misses: int
    digest_invalidations: int
    cached_entries: int
    served_from_cache: bool
    cache_key: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "digest_invalidations": self.digest_invalidations,
            "cached_entries": self.cached_entries,
            "served_from_cache": self.served_from_cache,
            "cache_key": self.cache_key,
        }


@dataclass(frozen=True)
class ChargingEtaBatch:
    """Ranked list of playable charging stations stamped with upstream state digests."""

    query_id: str
    fault_epoch: int
    fault_digest: str
    throttle_epoch: int
    throttle_digest: str
    recommendations: tuple[EtaRecommendation, ...]
    cache_stats: EtaCacheStats

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "fault_epoch": self.fault_epoch,
            "fault_digest": self.fault_digest,
            "throttle_epoch": self.throttle_epoch,
            "throttle_digest": self.throttle_digest,
            "playable_count": len(self.recommendations),
            "cache_stats": self.cache_stats.to_dict(),
            "recommendations": [r.to_dict() for r in self.recommendations],
        }
