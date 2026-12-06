"""Public service facade for queue/charging ETA recomputation and digest-bound caching."""

from __future__ import annotations

from typing import Any

from ev_charger_recall.charging_eta_scorer.contracts import (
    ChargingEtaBatch,
    EtaScorerConfig,
)
from ev_charger_recall.charging_eta_scorer.queue_eta_ranker import QueueEtaRanker
from ev_charger_recall.connector_compat_gate.contracts import ConnectorCompatBatch
from ev_charger_recall.grid_load_throttler.contracts import GridThrottleSnapshot
from ev_charger_recall.pile_fault_barrier.contracts import FaultBarrierSnapshot
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)
from ev_charger_recall.station_channel_merger.contracts import FusionBatchReport


class ChargingEtaScorerService:
    """Ranks playable EV stations by travel, queue, and derated charging ETA."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        self.config = EtaScorerConfig.from_policy(policy)
        self._ranker = QueueEtaRanker(self.config)

    def rank_playable_stations(
        self,
        query: DriverRecallQuery,
        station_index: dict[str, StationCatalogEntry],
        fusion_report: FusionBatchReport,
        fault_snapshot: FaultBarrierSnapshot,
        throttle_snapshot: GridThrottleSnapshot,
        compat_batch: ConnectorCompatBatch,
    ) -> ChargingEtaBatch:
        """Compute final playable charger rankings with automatic fault/throttle cache invalidation."""
        recommendations, cache_stats = self._ranker.score_and_rank(
            query=query,
            station_index=station_index,
            fusion_report=fusion_report,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            compat_batch=compat_batch,
        )
        return ChargingEtaBatch(
            query_id=query.query_id,
            fault_epoch=fault_snapshot.fault_epoch,
            fault_digest=fault_snapshot.fault_digest,
            throttle_epoch=throttle_snapshot.throttle_epoch,
            throttle_digest=throttle_snapshot.throttle_digest,
            recommendations=recommendations,
            cache_stats=cache_stats,
        )

    def summarize_top_eta(self, batch: ChargingEtaBatch) -> dict[str, Any]:
        """Return compact top-1 ETA telemetry for CLI/API diagnostic views."""
        if not batch.recommendations:
            return {
                "query_id": batch.query_id,
                "playable_count": 0,
                "top_station_id": "",
                "best_total_eta_min": None,
                "fault_epoch": batch.fault_epoch,
                "throttle_epoch": batch.throttle_epoch,
            }
        top = batch.recommendations[0]
        return {
            "query_id": batch.query_id,
            "playable_count": len(batch.recommendations),
            "top_station_id": top.station_id,
            "best_total_eta_min": round(top.total_eta_min, 2),
            "top_effective_kw": round(top.effective_kw, 2),
            "fault_epoch": batch.fault_epoch,
            "throttle_epoch": batch.throttle_epoch,
        }
