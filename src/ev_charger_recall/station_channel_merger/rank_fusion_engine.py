"""Welford Z-score / quantile calibration, RRF fusion, and clipped IPS debiasing."""

from __future__ import annotations

import math

from ev_charger_recall.route_grid_retriever.contracts import ChannelCandidate
from ev_charger_recall.station_channel_merger.contracts import (
    ChannelCalibrationStats,
    FusedStationCandidate,
    FusionConfig,
)


def welford_mean_std(values: list[float], variance_epsilon: float = 1e-9) -> tuple[float, float, bool]:
    """Compute numerically stable mean and population std using Welford's online algorithm.

     protection: avoids catastrophic cancellation on large-offset low-variance scores
    such as 100000.0 + 1e-4, and detects constant-variance channels cleanly.
    """
    n = len(values)
    if n == 0:
        return 0.0, 0.0, True
    mean = 0.0
    m2 = 0.0
    for idx, x in enumerate(values, start=1):
        delta = x - mean
        mean += delta / float(idx)
        delta2 = x - mean
        m2 += delta * delta2
    variance = max(0.0, m2 / float(n))
    std = math.sqrt(variance)
    is_constant = std <= variance_epsilon or n < 2
    return mean, (0.0 if is_constant else std), is_constant


def compute_empirical_quantiles(values: list[float], tie_epsilon: float = 1e-12) -> list[float]:
    """Map raw scores to scale-invariant empirical quantiles in [0.0, 1.0] using mid-ranks."""
    n = len(values)
    if n == 0:
        return []
    if n == 1:
        return [0.5]
    indexed = sorted(enumerate(values), key=lambda item: item[1])
    quantiles = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and abs(indexed[j][1] - indexed[i][1]) <= tie_epsilon:
            j += 1
        avg_rank = 0.5 * (i + (j - 1))
        q_val = avg_rank / float(n - 1)
        for k in range(i, j):
            quantiles[indexed[k][0]] = q_val
        i = j
    return quantiles


def compute_examination_propensity(
    display_pos: int,
    decay: float,
    eta: float,
    clip_floor: float,
) -> float:
    """Estimate click/charge examination propensity at historical display slot."""
    pos = max(1, int(display_pos))
    raw_prop = 1.0 / ((1.0 + decay * float(pos - 1)) ** eta)
    return max(clip_floor, min(1.0, raw_prop))


def sigmoid_unit(z_val: float) -> float:
    """Stable logistic squashing mapping Z-score into (0, 1)."""
    clamped = max(-30.0, min(30.0, z_val))
    return 1.0 / (1.0 + math.exp(-clamped))


class RankFusionEngine:
    """Calibrates heterogeneous channels and fuses rankings with IPS position debiasing."""

    def __init__(self, config: FusionConfig) -> None:
        self.config = config

    def fuse_channels(
        self,
        channels: dict[str, tuple[ChannelCandidate, ...]],
        detour_km_by_station: dict[str, float],
        debias_channels: tuple[str, ...] = ("driver_history",),
        enable_ips: bool = True,
    ) -> tuple[tuple[FusedStationCandidate, ...], dict[str, ChannelCalibrationStats]]:
        """Calibrate each channel and compute scale-invariant RRF + Z-score + Quantile fusion."""
        channel_stats: dict[str, ChannelCalibrationStats] = {}
        accumulators: dict[str, dict[str, float]] = {}
        chan_membership: dict[str, list[str]] = {}
        chan_ranks: dict[str, dict[str, int]] = {}
        station_ips: dict[str, float] = {}

        active_weight_sum = 0.0
        for cname, cands in sorted(channels.items()):
            if not cands:
                channel_stats[cname] = ChannelCalibrationStats(
                    channel_name=cname,
                    sample_count=0,
                    mean=0.0,
                    std=0.0,
                    is_constant_variance=True,
                    ips_applied=False,
                )
                continue

            c_weight = self.config.channel_weights.get(cname, 0.25)
            active_weight_sum += c_weight
            apply_ips = enable_ips and (cname in debias_channels)

            raw_values: list[float] = []
            raw_ips_weights: list[float] = []
            for cand in cands:
                if apply_ips:
                    prop = compute_examination_propensity(
                        display_pos=cand.historical_display_pos,
                        decay=self.config.position_decay,
                        eta=self.config.position_eta,
                        clip_floor=self.config.propensity_clip_floor,
                    )
                    inv_prop = 1.0 / prop
                else:
                    inv_prop = 1.0
                raw_ips_weights.append(inv_prop)
                raw_values.append(float(cand.raw_score))

            # Self-Normalized IPS (SNIPS) keeps mean multiplier at 1.0 while correcting exposure skew
            mean_ips = sum(raw_ips_weights) / float(len(raw_ips_weights))
            snips_weights = [w / max(mean_ips, 1e-9) for w in raw_ips_weights]
            adjusted_values = [
                raw * sw if apply_ips else raw
                for raw, sw in zip(raw_values, snips_weights)
            ]

            mean, std, is_const = welford_mean_std(adjusted_values, self.config.variance_epsilon)
            quantiles = compute_empirical_quantiles(adjusted_values, tie_epsilon=self.config.variance_epsilon)

            # Re-rank within channel using IPS-adjusted scores so RRF also reflects debiasing
            adj_order = sorted(
                range(len(cands)),
                key=lambda idx: (-adjusted_values[idx], cands[idx].detour_km, cands[idx].station_id),
            )
            effective_ranks = [0] * len(cands)
            for new_rank, orig_idx in enumerate(adj_order, start=1):
                effective_ranks[orig_idx] = new_rank

            channel_stats[cname] = ChannelCalibrationStats(
                channel_name=cname,
                sample_count=len(cands),
                mean=mean,
                std=std,
                is_constant_variance=is_const,
                ips_applied=apply_ips,
            )

            max_rrf = 1.0 / (self.config.rrf_k + 1.0)
            for idx, cand in enumerate(cands):
                sid = cand.station_id
                z_norm = 0.5 if is_const else sigmoid_unit((adjusted_values[idx] - mean) / std)
                q_norm = quantiles[idx]
                eff_rank = effective_ranks[idx]
                rrf_norm = (1.0 / (self.config.rrf_k + float(eff_rank))) / max_rrf

                acc = accumulators.setdefault(
                    sid,
                    {"rrf": 0.0, "zscore": 0.0, "quantile": 0.0},
                )
                acc["rrf"] += c_weight * rrf_norm
                acc["zscore"] += c_weight * z_norm
                acc["quantile"] += c_weight * q_norm
                chan_membership.setdefault(sid, []).append(cname)
                chan_ranks.setdefault(sid, {})[cname] = eff_rank
                if apply_ips:
                    station_ips[sid] = snips_weights[idx]
                else:
                    station_ips.setdefault(sid, 1.0)

        norm_denom = active_weight_sum if active_weight_sum > 1e-12 else 1.0
        scored: list[FusedStationCandidate] = []
        for sid, acc in accumulators.items():
            rrf_c = acc["rrf"] / norm_denom
            z_c = acc["zscore"] / norm_denom
            q_c = acc["quantile"] / norm_denom
            total = (
                self.config.rrf_weight * rrf_c
                + self.config.zscore_weight * z_c
                + self.config.quantile_weight * q_c
            )
            scored.append(
                FusedStationCandidate(
                    station_id=sid,
                    fused_score=total,
                    fused_rank=0,
                    rrf_component=rrf_c,
                    zscore_component=z_c,
                    quantile_component=q_c,
                    ips_weight=station_ips.get(sid, 1.0),
                    detour_km=detour_km_by_station.get(sid, 0.0),
                    contributing_channels=tuple(sorted(chan_membership[sid])),
                    channel_ranks=dict(chan_ranks[sid]),
                )
            )

        scored.sort(key=lambda c: (-c.fused_score, c.detour_km, c.station_id))
        ranked = tuple(
            FusedStationCandidate(
                station_id=c.station_id,
                fused_score=c.fused_score,
                fused_rank=pos,
                rrf_component=c.rrf_component,
                zscore_component=c.zscore_component,
                quantile_component=c.quantile_component,
                ips_weight=c.ips_weight,
                detour_km=c.detour_km,
                contributing_channels=c.contributing_channels,
                channel_ranks=c.channel_ranks,
            )
            for pos, c in enumerate(scored, start=1)
        )
        return ranked, channel_stats
