"""M2: Numerically stable multi-channel score calibration, RRF fusion, and position-bias IPS debiasing."""

from ev_charger_recall.station_channel_merger.contracts import (
    ChannelCalibrationStats,
    FusedStationCandidate,
    FusionBatchReport,
    FusionConfig,
)
from ev_charger_recall.station_channel_merger.service import StationChannelMergerService

__all__ = [
    "ChannelCalibrationStats",
    "FusedStationCandidate",
    "FusionBatchReport",
    "FusionConfig",
    "StationChannelMergerService",
]
