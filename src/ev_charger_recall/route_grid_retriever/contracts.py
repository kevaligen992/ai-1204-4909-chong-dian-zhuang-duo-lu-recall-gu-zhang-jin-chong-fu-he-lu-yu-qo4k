"""Data contracts for three-channel EV station recall and empty-hit safe metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class StationCatalogEntry:
    """Normalized charging station metadata used during multi-channel recall."""

    station_id: str
    station_name: str
    feeder_id: str
    grid_cell: str
    lat: float
    lon: float
    rated_kw: float
    voltage_range_v: tuple[int, int]
    protocols: tuple[str, ...]
    total_stalls: int
    busy_stalls: int
    queue_cars: int
    historical_display_pos: int
    channel_scores: dict[str, float] = field(default_factory=dict)
    connector_logits: dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StationCatalogEntry:
        vrange = raw.get("voltage_range_v", [400, 800])
        return cls(
            station_id=str(raw["station_id"]),
            station_name=str(raw.get("station_name", raw["station_id"])),
            feeder_id=str(raw["feeder_id"]),
            grid_cell=str(raw.get("grid_cell", "")),
            lat=float(raw["lat"]),
            lon=float(raw["lon"]),
            rated_kw=float(raw["rated_kw"]),
            voltage_range_v=(int(vrange[0]), int(vrange[1])),
            protocols=tuple(str(p) for p in raw.get("protocols", [])),
            total_stalls=int(raw.get("total_stalls", 1)),
            busy_stalls=int(raw.get("busy_stalls", 0)),
            queue_cars=int(raw.get("queue_cars", 0)),
            historical_display_pos=max(1, int(raw.get("historical_display_pos", 1))),
            channel_scores={str(k): float(v) for k, v in dict(raw.get("channel_scores", {})).items()},
            connector_logits={str(k): float(v) for k, v in dict(raw.get("connector_logits", {})).items()},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "station_name": self.station_name,
            "feeder_id": self.feeder_id,
            "grid_cell": self.grid_cell,
            "lat": self.lat,
            "lon": self.lon,
            "rated_kw": self.rated_kw,
            "voltage_range_v": list(self.voltage_range_v),
            "protocols": list(self.protocols),
            "total_stalls": self.total_stalls,
            "busy_stalls": self.busy_stalls,
            "queue_cars": self.queue_cars,
            "historical_display_pos": self.historical_display_pos,
        }


@dataclass(frozen=True)
class DriverRecallQuery:
    """Driver route request containing spatial corridor, power, and vehicle protocol state."""

    query_id: str
    driver_id: str
    query_ts: int
    origin_lat: float
    origin_lon: float
    dest_lat: float
    dest_lon: float
    corridor_radius_km: float
    preferred_min_kw: float
    required_charge_kw: float
    battery_soc_pct: float
    target_soc_pct: float
    battery_capacity_kwh: float
    vehicle_voltage_v: int
    connector_protocol: str
    history_station_ids: tuple[str, ...] = ()
    ground_truth_relevant: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DriverRecallQuery:
        return cls(
            query_id=str(raw["query_id"]),
            driver_id=str(raw.get("driver_id", "DRV-ANON")),
            query_ts=int(raw["query_ts"]),
            origin_lat=float(raw["origin_lat"]),
            origin_lon=float(raw["origin_lon"]),
            dest_lat=float(raw["dest_lat"]),
            dest_lon=float(raw["dest_lon"]),
            corridor_radius_km=max(0.5, float(raw.get("corridor_radius_km", 12.0))),
            preferred_min_kw=max(7.0, float(raw.get("preferred_min_kw", 60.0))),
            required_charge_kw=max(7.0, float(raw.get("required_charge_kw", 45.0))),
            battery_soc_pct=float(raw.get("battery_soc_pct", 20.0)),
            target_soc_pct=float(raw.get("target_soc_pct", 80.0)),
            battery_capacity_kwh=max(10.0, float(raw.get("battery_capacity_kwh", 70.0))),
            vehicle_voltage_v=int(raw.get("vehicle_voltage_v", 400)),
            connector_protocol=str(raw.get("connector_protocol", "GB_T_2015_DC")),
            history_station_ids=tuple(str(s) for s in raw.get("history_station_ids", [])),
            ground_truth_relevant=tuple(str(s) for s in raw.get("ground_truth_relevant", [])),
        )


@dataclass(frozen=True)
class ChannelCandidate:
    """Single station hit emitted by one retrieval channel."""

    station_id: str
    channel_name: str
    raw_score: float
    channel_rank: int
    detour_km: float
    historical_display_pos: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "station_id": self.station_id,
            "channel_name": self.channel_name,
            "raw_score": round(self.raw_score, 6),
            "channel_rank": self.channel_rank,
            "detour_km": round(self.detour_km, 4),
            "historical_display_pos": self.historical_display_pos,
        }


@dataclass(frozen=True)
class RecallQualityMetrics:
    """Empty-hit safe recall evaluation summary."""

    recall_at_k: float
    ndcg_at_k: float
    precision_at_k: float
    channel_hit_counts: dict[str, int]
    unique_recalled_count: int
    empty_hit_flag: bool
    zero_recall_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "recall_at_k": round(self.recall_at_k, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "precision_at_k": round(self.precision_at_k, 6),
            "channel_hit_counts": dict(self.channel_hit_counts),
            "unique_recalled_count": self.unique_recalled_count,
            "empty_hit_flag": self.empty_hit_flag,
            "zero_recall_reason": self.zero_recall_reason,
        }


@dataclass(frozen=True)
class RecallChannelBundle:
    """Aggregated multi-channel retrieval payload handed to channel merger."""

    query_id: str
    channels: dict[str, tuple[ChannelCandidate, ...]]
    station_index: dict[str, StationCatalogEntry]
    detour_km_by_station: dict[str, float]
    metrics: RecallQualityMetrics

    @property
    def unique_station_ids(self) -> tuple[str, ...]:
        seen: list[str] = []
        seen_set: set[str] = set()
        for channel_name in sorted(self.channels):
            for cand in self.channels[channel_name]:
                if cand.station_id not in seen_set:
                    seen_set.add(cand.station_id)
                    seen.append(cand.station_id)
        return tuple(seen)
