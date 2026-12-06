"""Deterministic fault priority arbitration and half-open interval union."""

from __future__ import annotations

from ev_charger_recall.pile_fault_barrier.contracts import (
    FaultRuleRecord,
    MergedOutageWindow,
    StationFaultVerdict,
)

DEFAULT_PRIORITY_ORDER: dict[str, int] = {
    "EMERGENCY_THERMAL_CUTOFF": 100,
    "OFFLINE_HEARTBEAT_LOST": 85,
    "GRID_RELAY_TRIP": 80,
    "SCHEDULED_MAINTENANCE": 60,
    "PARTIAL_POWER_DERATE": 35,
    "MANUAL_ALLOW_OVERRIDE": 15,
}

DEFAULT_HARD_BLOCK_ACTIONS: frozenset[str] = frozenset(
    {
        "EMERGENCY_THERMAL_CUTOFF",
        "OFFLINE_HEARTBEAT_LOST",
        "GRID_RELAY_TRIP",
        "SCHEDULED_MAINTENANCE",
    }
)


def merge_outage_intervals(rules: list[FaultRuleRecord]) -> tuple[MergedOutageWindow, ...]:
    """Merge overlapping or adjacent half-open [start_ts, end_ts) intervals.

    Ensures overlapping maintenance windows are unioned without double-counting duration
    and preserves strict half-open semantics.
    """
    if not rules:
        return ()
    ordered = sorted(rules, key=lambda r: (r.start_ts, r.end_ts, r.rule_id))
    merged: list[MergedOutageWindow] = []
    cur_start = ordered[0].start_ts
    cur_end = ordered[0].end_ts
    cur_ids: list[str] = [ordered[0].rule_id]

    for rule in ordered[1:]:
        if rule.start_ts <= cur_end:
            cur_end = max(cur_end, rule.end_ts)
            cur_ids.append(rule.rule_id)
        else:
            merged.append(
                MergedOutageWindow(
                    start_ts=cur_start,
                    end_ts=cur_end,
                    source_rule_ids=tuple(sorted(cur_ids)),
                )
            )
            cur_start = rule.start_ts
            cur_end = rule.end_ts
            cur_ids = [rule.rule_id]

    merged.append(
        MergedOutageWindow(
            start_ts=cur_start,
            end_ts=cur_end,
            source_rule_ids=tuple(sorted(cur_ids)),
        )
    )
    return tuple(merged)


class OutageArbitrator:
    """Evaluates active half-open fault rules using explicit action precedence."""

    def __init__(
        self,
        priority_order: dict[str, int] | None = None,
        hard_block_actions: set[str] | frozenset[str] | None = None,
    ) -> None:
        self.priority_order = dict(DEFAULT_PRIORITY_ORDER)
        if priority_order:
            for k, v in priority_order.items():
                self.priority_order[str(k)] = int(v)
        self.hard_block_actions = (
            frozenset(hard_block_actions)
            if hard_block_actions is not None
            else DEFAULT_HARD_BLOCK_ACTIONS
        )

    def action_priority(self, action: str) -> int:
        """Resolve explicit priority weight for a fault action."""
        return self.priority_order.get(action, 0)

    def evaluate_station(
        self,
        station_id: str,
        rules: list[FaultRuleRecord],
        query_ts: int,
    ) -> StationFaultVerdict:
        """Arbitrate all rules for one station at query_ts under half-open [start, end) bounds."""
        station_rules = [r for r in rules if r.station_id == station_id]
        hard_block_rules = [r for r in station_rules if r.action in self.hard_block_actions]
        merged_windows = merge_outage_intervals(hard_block_rules)
        merged_seconds = sum(w.duration_seconds for w in merged_windows)

        # Half-open boundary evaluation: start_ts <= query_ts < end_ts
        active = [r for r in station_rules if r.start_ts <= query_ts < r.end_ts]
        if not active:
            return StationFaultVerdict(
                station_id=station_id,
                blocked=False,
                winning_action="HEALTHY",
                winning_rule_id="",
                winning_priority=0,
                effective_derate_ratio=1.0,
                active_rule_ids=(),
                merged_outage_windows=merged_windows,
                merged_outage_seconds=merged_seconds,
                reason="no_active_fault_rules",
            )

        # Explicit deterministic precedence key:
        # action priority DESC -> explicit severity DESC -> updated_at DESC -> rule_id ASC
        ranked = sorted(
            active,
            key=lambda r: (
                -self.action_priority(r.action),
                -r.severity,
                -r.updated_at,
                r.rule_id,
            ),
        )
        winner = ranked[0]
        win_prio = self.action_priority(winner.action)
        is_blocked = winner.action in self.hard_block_actions

        derate_ratio = 1.0
        if is_blocked:
            derate_ratio = 0.0
        else:
            derate_candidates = [
                r.derate_ratio
                for r in active
                if r.action == "PARTIAL_POWER_DERATE"
            ]
            if derate_candidates:
                derate_ratio = min(derate_candidates)

        return StationFaultVerdict(
            station_id=station_id,
            blocked=is_blocked,
            winning_action=winner.action,
            winning_rule_id=winner.rule_id,
            winning_priority=win_prio,
            effective_derate_ratio=derate_ratio,
            active_rule_ids=tuple(r.rule_id for r in ranked),
            merged_outage_windows=merged_windows,
            merged_outage_seconds=merged_seconds,
            reason=winner.reason or winner.action,
        )
