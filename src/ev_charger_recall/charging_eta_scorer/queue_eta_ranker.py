"""Queue wait ETA computation, derate-aware charging time modeling, and epoch-keyed ETA cache."""

from __future__ import annotations

import hashlib
import json
import math

from ev_charger_recall.charging_eta_scorer.contracts import (
    EtaCacheStats,
    EtaRecommendation,
    EtaScorerConfig,
)
from ev_charger_recall.connector_compat_gate.contracts import ConnectorCompatBatch
from ev_charger_recall.grid_load_throttler.contracts import GridThrottleSnapshot
from ev_charger_recall.pile_fault_barrier.contracts import FaultBarrierSnapshot
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)
from ev_charger_recall.station_channel_merger.contracts import FusionBatchReport


def build_eta_cache_key(
    query: DriverRecallQuery,
    eligible_station_ids: tuple[str, ...],
    station_index: dict[str, StationCatalogEntry],
    fault_epoch: int,
    fault_digest: str,
    throttle_epoch: int,
    throttle_digest: str,
) -> str:
    """Generate a SHA-256 fingerprint combining query context, live queue state, and upstream digests."""
    occupancy_sig = [
        (
            sid,
            station_index[sid].busy_stalls if sid in station_index else -1,
            station_index[sid].queue_cars if sid in station_index else -1,
            station_index[sid].total_stalls if sid in station_index else -1,
        )
        for sid in eligible_station_ids
    ]
    payload = {
        "query_id": query.query_id,
        "query_ts": query.query_ts,
        "soc": [round(query.battery_soc_pct, 2), round(query.target_soc_pct, 2), round(query.battery_capacity_kwh, 2)],
        "preferred_kw": round(query.preferred_min_kw, 2),
        "occupancy_sig": occupancy_sig,
        "fault_epoch": fault_epoch,
        "fault_digest": fault_digest,
        "throttle_epoch": throttle_epoch,
        "throttle_digest": throttle_digest,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


class QueueEtaRanker:
    """Computes travel + queue + charge ETA and invalidates cache on upstream digest changes."""

    def __init__(self, config: EtaScorerConfig) -> None:
        self.config = config
        self._cache: dict[str, tuple[EtaRecommendation, ...]] = {}
        self._active_state_pair: tuple[str, str] | None = None
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    def _sync_upstream_digests(self, fault_digest: str, throttle_digest: str) -> None:
        pair = (fault_digest, throttle_digest)
        if self._active_state_pair is not None and pair != self._active_state_pair:
            self._cache.clear()
            self._invalidations += 1
        self._active_state_pair = pair

    def score_and_rank(
        self,
        query: DriverRecallQuery,
        station_index: dict[str, StationCatalogEntry],
        fusion_report: FusionBatchReport,
        fault_snapshot: FaultBarrierSnapshot,
        throttle_snapshot: GridThrottleSnapshot,
        compat_batch: ConnectorCompatBatch,
    ) -> tuple[tuple[EtaRecommendation, ...], EtaCacheStats]:
        """Score all eligible charging stations with ETA and composite recommendation score."""
        self._sync_upstream_digests(fault_snapshot.fault_digest, throttle_snapshot.throttle_digest)
        cache_key = build_eta_cache_key(
            query=query,
            eligible_station_ids=compat_batch.eligible_station_ids,
            station_index=station_index,
            fault_epoch=fault_snapshot.fault_epoch,
            fault_digest=fault_snapshot.fault_digest,
            throttle_epoch=throttle_snapshot.throttle_epoch,
            throttle_digest=throttle_snapshot.throttle_digest,
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._hits += 1
            return cached, EtaCacheStats(
                cache_hits=self._hits,
                cache_misses=self._misses,
                digest_invalidations=self._invalidations,
                cached_entries=len(self._cache),
                served_from_cache=True,
                cache_key=cache_key,
            )

        self._misses += 1
        fused_by_id = {c.station_id: c for c in fusion_report.candidates}
        energy_needed_kwh = max(
            0.0,
            (query.target_soc_pct - query.battery_soc_pct) / 100.0 * query.battery_capacity_kwh,
        )

        preliminary: list[EtaRecommendation] = []
        for sid in compat_batch.eligible_station_ids:
            station = station_index.get(sid)
            fused = fused_by_id.get(sid)
            if station is None or fused is None:
                continue

            fault_v = fault_snapshot.verdicts.get(sid)
            throttle_v = throttle_snapshot.verdicts.get(sid)
            compat_v = compat_batch.verdicts.get(sid)

            derate_ratio = fault_v.effective_derate_ratio if fault_v is not None else 1.0
            feeder_avail_kw = throttle_v.available_kw if throttle_v is not None else station.rated_kw
            cal_conf = compat_v.calibrated_confidence if compat_v is not None else 1.0

            derated_station_kw = station.rated_kw * derate_ratio
            effective_kw = max(7.0, min(derated_station_kw, feeder_avail_kw))
            is_derated = derate_ratio < 0.999

            travel_eta_min = (fused.detour_km / self.config.travel_speed_kmh) * 60.0
            free_stalls = max(0, station.total_stalls - station.busy_stalls)
            if free_stalls > 0 and station.queue_cars == 0:
                queue_wait_min = 0.0
            else:
                effective_queue = station.queue_cars + (1 if free_stalls == 0 else 0)
                active_stalls = max(1, station.total_stalls)
                penalty = self.config.derate_eta_penalty_factor if is_derated else 1.0
                queue_wait_min = (effective_queue / float(active_stalls)) * self.config.base_session_minutes * penalty

            charge_duration_min = (energy_needed_kwh / effective_kw) * 60.0
            if is_derated:
                charge_duration_min *= 1.05
            total_eta_min = travel_eta_min + queue_wait_min + charge_duration_min

            eta_utility = math.exp(-total_eta_min / 45.0)
            power_headroom = min(1.0, effective_kw / max(query.preferred_min_kw, 1.0))
            recommend_score = (
                self.config.fusion_weight * fused.fused_score
                + self.config.eta_weight * eta_utility
                + self.config.power_headroom_weight * power_headroom
            )
            preliminary.append(
                EtaRecommendation(
                    station_id=station.station_id,
                    station_name=station.station_name,
                    feeder_id=station.feeder_id,
                    final_rank=0,
                    recommend_score=recommend_score,
                    fused_score=fused.fused_score,
                    effective_kw=effective_kw,
                    effective_derate_ratio=derate_ratio,
                    calibrated_confidence=cal_conf,
                    travel_eta_min=travel_eta_min,
                    queue_wait_min=queue_wait_min,
                    charge_duration_min=charge_duration_min,
                    total_eta_min=total_eta_min,
                    free_stalls=free_stalls,
                    detour_km=fused.detour_km,
                )
            )

        preliminary.sort(key=lambda item: (-item.recommend_score, item.total_eta_min, item.station_id))
        ranked = tuple(
            EtaRecommendation(
                station_id=item.station_id,
                station_name=item.station_name,
                feeder_id=item.feeder_id,
                final_rank=idx,
                recommend_score=item.recommend_score,
                fused_score=item.fused_score,
                effective_kw=item.effective_kw,
                effective_derate_ratio=item.effective_derate_ratio,
                calibrated_confidence=item.calibrated_confidence,
                travel_eta_min=item.travel_eta_min,
                queue_wait_min=item.queue_wait_min,
                charge_duration_min=item.charge_duration_min,
                total_eta_min=item.total_eta_min,
                free_stalls=item.free_stalls,
                detour_km=item.detour_km,
            )
            for idx, item in enumerate(preliminary, start=1)
        )

        if len(self._cache) >= self.config.max_cache_entries:
            self._cache.clear()
        self._cache[cache_key] = ranked

        return ranked, EtaCacheStats(
            cache_hits=self._hits,
            cache_misses=self._misses,
            digest_invalidations=self._invalidations,
            cached_entries=len(self._cache),
            served_from_cache=False,
            cache_key=cache_key,
        )
