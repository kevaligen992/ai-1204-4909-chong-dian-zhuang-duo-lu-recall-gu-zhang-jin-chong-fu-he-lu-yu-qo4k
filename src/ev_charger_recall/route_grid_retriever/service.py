"""Public service facade for three-channel EV station recall."""

from __future__ import annotations

from typing import Any

from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    RecallChannelBundle,
    StationCatalogEntry,
)
from ev_charger_recall.route_grid_retriever.corridor_recall_engine import (
    CorridorRecallEngine,
    compute_grid_cell,
    safe_recall_metrics,
)


class RouteGridRetrieverService:
    """Coordinates three-channel recall and produces empty-hit safe recall bundles."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        cfg = (policy or {}).get("retrieval", {})
        self.default_radius_km = float(cfg.get("corridor_radius_km", 12.0))
        self.grid_cell_size_deg = float(cfg.get("grid_cell_size_deg", 0.05))
        self._engine = CorridorRecallEngine(
            per_channel_limit=int(cfg.get("per_channel_limit", 20)),
            min_fast_kw_match_ratio=float(cfg.get("min_fast_kw_match_ratio", 0.55)),
            grid_cell_size_deg=self.grid_cell_size_deg,
        )

    def build_catalog(self, raw_stations: list[dict[str, Any]]) -> list[StationCatalogEntry]:
        """Convert raw JSON station dicts into typed catalog entries with computed grid cells."""
        entries: list[StationCatalogEntry] = []
        for item in raw_stations:
            entry = StationCatalogEntry.from_dict(item)
            if not entry.grid_cell:
                computed = compute_grid_cell(entry.lat, entry.lon, self.grid_cell_size_deg)
                enriched = dict(item)
                enriched["grid_cell"] = computed
                entry = StationCatalogEntry.from_dict(enriched)
            entries.append(entry)
        return entries

    def recall(
        self,
        query: DriverRecallQuery,
        catalog: list[StationCatalogEntry],
        score_overrides: dict[str, dict[str, float]] | None = None,
        eval_k: int = 10,
    ) -> RecallChannelBundle:
        """Execute three-channel recall and compute  safe recall metrics."""
        channels, detour_map = self._engine.retrieve_channels(
            query=query,
            catalog=catalog,
            score_overrides=score_overrides,
        )
        station_index = {st.station_id: st for st in catalog}
        hit_counts = {name: len(cands) for name, cands in channels.items()}

        ordered_unique: list[str] = []
        seen: set[str] = set()
        for cname in ("corridor_geo", "fast_power_pref", "driver_history"):
            for cand in channels.get(cname, ()):
                if cand.station_id not in seen:
                    seen.add(cand.station_id)
                    ordered_unique.append(cand.station_id)

        metrics = safe_recall_metrics(
            recalled_ids=ordered_unique,
            ground_truth_relevant=query.ground_truth_relevant,
            channel_hit_counts=hit_counts,
            k=eval_k,
        )
        return RecallChannelBundle(
            query_id=query.query_id,
            channels=channels,
            station_index=station_index,
            detour_km_by_station=detour_map,
            metrics=metrics,
        )
