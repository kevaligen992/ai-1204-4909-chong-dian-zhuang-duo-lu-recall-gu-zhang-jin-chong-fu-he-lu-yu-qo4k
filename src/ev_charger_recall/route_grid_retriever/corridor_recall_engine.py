"""Core geometric corridor indexing, three-channel retrieval, and  safe metric guards."""

from __future__ import annotations

import math
from typing import Iterable

from ev_charger_recall.route_grid_retriever.contracts import (
    ChannelCandidate,
    DriverRecallQuery,
    RecallQualityMetrics,
    StationCatalogEntry,
)

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometers between two WGS-84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(dlambda / 2.0) ** 2)
    )
    clamped = min(1.0, max(0.0, a))
    return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(clamped))


def point_to_segment_distance_km(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> float:
    """Approximate perpendicular distance in km from a station to the origin-destination route segment."""
    abx = bx - ax
    aby = by - ay
    ab_len_sq = abx * abx + aby * aby
    if ab_len_sq <= 1e-12:
        return haversine_km(px, py, ax, ay)
    t = ((px - ax) * abx + (py - ay) * aby) / ab_len_sq
    t_clamped = max(0.0, min(1.0, t))
    proj_lat = ax + t_clamped * abx
    proj_lon = ay + t_clamped * aby
    return haversine_km(px, py, proj_lat, proj_lon)


def compute_grid_cell(lat: float, lon: float, cell_size_deg: float = 0.05) -> str:
    """Map latitude/longitude into a discrete route corridor grid bucket ID."""
    step = max(0.005, cell_size_deg)
    lat_idx = int(math.floor(lat / step))
    lon_idx = int(math.floor(lon / step))
    return f"CELL_{lat_idx}_{lon_idx}"


def safe_recall_metrics(
    recalled_ids: list[str],
    ground_truth_relevant: Iterable[str],
    channel_hit_counts: dict[str, int],
    k: int = 10,
) -> RecallQualityMetrics:
    """Compute Recall@K, NDCG@K, and Precision@K with  zero-denominator protection.

    Guarantees finite outputs in [0.0, 1.0] even when recalled_ids is empty,
    ground_truth_relevant is empty, or k <= 0.
    """
    effective_k = max(0, int(k))
    top_ids = recalled_ids[:effective_k] if effective_k > 0 else []
    gt_set = {str(s) for s in ground_truth_relevant if str(s).strip()}
    unique_count = len(recalled_ids)

    if unique_count == 0 or effective_k == 0:
        reason = "no_corridor_or_channel_hits" if unique_count == 0 else "non_positive_k"
        return RecallQualityMetrics(
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            precision_at_k=0.0,
            channel_hit_counts=dict(channel_hit_counts),
            unique_recalled_count=unique_count,
            empty_hit_flag=True,
            zero_recall_reason=reason,
        )

    if not gt_set:
        return RecallQualityMetrics(
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            precision_at_k=0.0,
            channel_hit_counts=dict(channel_hit_counts),
            unique_recalled_count=unique_count,
            empty_hit_flag=False,
            zero_recall_reason="no_ground_truth_labels",
        )

    hits = 0
    dcg = 0.0
    for idx, sid in enumerate(top_ids, start=1):
        if sid in gt_set:
            hits += 1
            dcg += 1.0 / math.log2(idx + 1.0)

    ideal_hits = min(len(gt_set), len(top_ids))
    idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_hits + 1))

    recall_at_k = hits / float(len(gt_set)) if len(gt_set) > 0 else 0.0
    precision_at_k = hits / float(len(top_ids)) if len(top_ids) > 0 else 0.0
    ndcg_at_k = (dcg / idcg) if idcg > 1e-12 else 0.0

    reason = "" if hits > 0 else "zero_overlap_with_ground_truth"
    return RecallQualityMetrics(
        recall_at_k=recall_at_k,
        ndcg_at_k=ndcg_at_k,
        precision_at_k=precision_at_k,
        channel_hit_counts=dict(channel_hit_counts),
        unique_recalled_count=unique_count,
        empty_hit_flag=False,
        zero_recall_reason=reason,
    )


class CorridorRecallEngine:
    """Executes geo-corridor, fast-charge power preference, and driver history recall."""

    def __init__(
        self,
        per_channel_limit: int = 20,
        min_fast_kw_match_ratio: float = 0.55,
        grid_cell_size_deg: float = 0.05,
    ) -> None:
        self.per_channel_limit = max(1, int(per_channel_limit))
        self.min_fast_kw_match_ratio = float(min_fast_kw_match_ratio)
        self.grid_cell_size_deg = float(grid_cell_size_deg)

    def retrieve_channels(
        self,
        query: DriverRecallQuery,
        catalog: list[StationCatalogEntry],
        score_overrides: dict[str, dict[str, float]] | None = None,
    ) -> tuple[dict[str, tuple[ChannelCandidate, ...]], dict[str, float]]:
        """Retrieve ranked candidates from three independent channels within route bounds."""
        overrides = score_overrides or {}
        detour_map: dict[str, float] = {}
        geo_hits: list[tuple[float, StationCatalogEntry]] = []
        power_hits: list[tuple[float, StationCatalogEntry]] = []
        history_hits: list[tuple[float, StationCatalogEntry]] = []
        history_set = set(query.history_station_ids)

        for station in catalog:
            detour_km = point_to_segment_distance_km(
                station.lat,
                station.lon,
                query.origin_lat,
                query.origin_lon,
                query.dest_lat,
                query.dest_lon,
            )
            detour_map[station.station_id] = detour_km
            st_override = overrides.get(station.station_id, {})

            # Channel 1: Corridor geo proximity
            if detour_km <= query.corridor_radius_km:
                if "corridor_geo" in st_override:
                    geo_score = float(st_override["corridor_geo"])
                elif "corridor_geo" in station.channel_scores:
                    geo_score = float(station.channel_scores["corridor_geo"])
                else:
                    geo_score = max(0.0, 1.0 - detour_km / max(query.corridor_radius_km, 0.1))
                geo_hits.append((geo_score, station))

            # Channel 2: Fast-charge power preference (within 1.5x corridor reach)
            power_reach_km = query.corridor_radius_km * 1.5
            kw_ratio = station.rated_kw / max(query.preferred_min_kw, 1.0)
            if detour_km <= power_reach_km and kw_ratio >= self.min_fast_kw_match_ratio:
                if "fast_power_pref" in st_override:
                    pwr_score = float(st_override["fast_power_pref"])
                elif "fast_power_pref" in station.channel_scores:
                    pwr_score = float(station.channel_scores["fast_power_pref"])
                else:
                    pwr_score = min(1.5, kw_ratio) * math.exp(-detour_km / max(power_reach_km, 1.0))
                power_hits.append((pwr_score, station))

            # Channel 3: Driver historical charging affinity (within 2.0x corridor reach)
            hist_reach_km = query.corridor_radius_km * 2.0
            if station.station_id in history_set and detour_km <= hist_reach_km:
                if "driver_history" in st_override:
                    hist_score = float(st_override["driver_history"])
                elif "driver_history" in station.channel_scores:
                    hist_score = float(station.channel_scores["driver_history"])
                else:
                    hist_score = 0.75 * math.exp(-detour_km / max(hist_reach_km, 1.0))
                history_hits.append((hist_score, station))

        channels = {
            "corridor_geo": self._rank_channel("corridor_geo", geo_hits, detour_map),
            "fast_power_pref": self._rank_channel("fast_power_pref", power_hits, detour_map),
            "driver_history": self._rank_channel("driver_history", history_hits, detour_map),
        }
        return channels, detour_map

    def _rank_channel(
        self,
        channel_name: str,
        scored_entries: list[tuple[float, StationCatalogEntry]],
        detour_map: dict[str, float],
    ) -> tuple[ChannelCandidate, ...]:
        ordered = sorted(
            scored_entries,
            key=lambda item: (-item[0], detour_map[item[1].station_id], item[1].station_id),
        )[: self.per_channel_limit]
        return tuple(
            ChannelCandidate(
                station_id=station.station_id,
                channel_name=channel_name,
                raw_score=float(score),
                channel_rank=rank,
                detour_km=detour_map[station.station_id],
                historical_display_pos=station.historical_display_pos,
            )
            for rank, (score, station) in enumerate(ordered, start=1)
        )
