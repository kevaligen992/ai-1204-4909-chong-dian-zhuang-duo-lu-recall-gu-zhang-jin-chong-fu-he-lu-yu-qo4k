"""CLI entry point and 7-module pipeline runtime for EV charger multi-channel recall."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from ev_charger_recall.charger_recall_ledger.service import ChargerRecallLedgerService
from ev_charger_recall.charging_eta_scorer.service import ChargingEtaScorerService
from ev_charger_recall.connector_compat_gate.service import ConnectorCompatGateService
from ev_charger_recall.core.grid_state_db import (
    GridStateDatabase,
    load_json_file,
    load_policy_config,
)
from ev_charger_recall.grid_load_throttler.service import GridLoadThrottlerService
from ev_charger_recall.pile_fault_barrier.service import PileFaultBarrierService
from ev_charger_recall.reinstatement_adjudication.service import ReinstatementAdjudicationService
from ev_charger_recall.route_grid_retriever.contracts import (
    DriverRecallQuery,
    StationCatalogEntry,
)
from ev_charger_recall.route_grid_retriever.service import RouteGridRetrieverService
from ev_charger_recall.station_channel_merger.service import StationChannelMergerService


def default_sample_dir() -> Path:
    """Resolve sample_data directory from env var or repository root."""
    env_dir = os.environ.get("EV_CHARGER_SAMPLE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parents[2] / "sample_data"


class EvChargerRecallRuntime:
    """Coordinates all seven domain services over a shared SQLite WAL state database."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.sample_dir = Path(sample_dir) if sample_dir is not None else default_sample_dir()
        self.policy = load_policy_config(policy_path)
        self.db = GridStateDatabase(self.db_path)

        self.retriever = RouteGridRetrieverService(self.policy)
        self.merger = StationChannelMergerService(self.policy)
        self.fault_barrier = PileFaultBarrierService(self.db, self.policy)
        self.throttler = GridLoadThrottlerService(self.db, self.policy)
        self.compat_gate = ConnectorCompatGateService(self.policy)
        self.eta_scorer = ChargingEtaScorerService(self.policy)
        self.ledger = ChargerRecallLedgerService(self.db)
        self.reinstatement = ReinstatementAdjudicationService(
            db=self.db,
            fault_barrier=self.fault_barrier,
            policy=self.policy,
        )
        self._catalog: list[StationCatalogEntry] = []

    def bootstrap_sample_state(self, force_reload: bool = False) -> dict[str, Any]:
        """Load sample station catalog, fault rules, and grid schedules into SQLite WAL."""
        cat_raw = load_json_file(self.sample_dir / "station_catalog.json")
        self._catalog = self.retriever.build_catalog(cat_raw.get("stations", []))

        fault_epoch, fault_digest = self.fault_barrier.current_epoch()
        if force_reload or not self.fault_barrier.list_rules():
            faults_raw = load_json_file(self.sample_dir / "fault_barrier_rules.json")
            fault_epoch, fault_digest = self.fault_barrier.register_rules(faults_raw.get("rules", []))

        throttle_epoch, throttle_digest = self.throttler.current_epoch()
        if force_reload or not self.throttler.list_schedules():
            throttles_raw = load_json_file(self.sample_dir / "grid_throttle_schedules.json")
            throttle_epoch, throttle_digest = self.throttler.register_schedules(
                throttles_raw.get("schedules", [])
            )

        return {
            "catalog_size": len(self._catalog),
            "journal_mode": self.db.get_journal_mode(),
            "fault_epoch": fault_epoch,
            "fault_digest": fault_digest,
            "throttle_epoch": throttle_epoch,
            "throttle_digest": throttle_digest,
        }

    def get_catalog(self) -> list[StationCatalogEntry]:
        if not self._catalog:
            cat_raw = load_json_file(self.sample_dir / "station_catalog.json")
            self._catalog = self.retriever.build_catalog(cat_raw.get("stations", []))
        return self._catalog

    def execute_recall_pipeline(
        self,
        raw_query: dict[str, Any],
        score_overrides: dict[str, dict[str, float]] | None = None,
        enable_ips: bool = True,
        ledger_idempotent: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Run M1 -> M2 -> M3 & M4 -> M5 -> M6 -> M7 end-to-end and persist conservation ledger.

        With ``ledger_idempotent=True`` the ledger write is keyed by the recall
        order id (``query_id``); retries of the same 寻桩单 reuse the original
        ledger record instead of appending a duplicate.
        """
        catalog = self.get_catalog()
        query = DriverRecallQuery.from_dict(raw_query)

        # M1: Three-channel corridor / power / history recall ( safe metrics)
        recall_bundle = self.retriever.recall(
            query=query,
            catalog=catalog,
            score_overrides=score_overrides,
        )

        # M2: Welford Z-score / quantile calibration + RRF + clipped IPS debiasing
        fusion_report = self.merger.merge(recall_bundle, enable_ips=enable_ips)
        recalled_ids = tuple(c.station_id for c in fusion_report.candidates)

        # M3: Pile fault priority arbitration & half-open window union
        fault_snapshot = self.fault_barrier.evaluate_stations(
            station_ids=recalled_ids,
            query_ts=query.query_ts,
        )

        # M4: Grid peak-load half-open throttling & epoch-fingerprinted cache
        station_feeder_map = {
            sid: recall_bundle.station_index[sid].feeder_id
            for sid in recalled_ids
            if sid in recall_bundle.station_index
        }
        throttle_snapshot = self.throttler.evaluate_stations(
            station_feeder_map=station_feeder_map,
            query_ts=query.query_ts,
            required_charge_kw=query.required_charge_kw,
        )

        # M5: Vehicle protocol/voltage matching & temperature-calibrated OOD gating
        compat_batch = self.compat_gate.filter_candidates(
            query=query,
            candidate_station_ids=recalled_ids,
            station_index=recall_bundle.station_index,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
        )

        # M6: Queue/derate ETA scoring with automatic upstream digest cache invalidation
        eta_batch = self.eta_scorer.rank_playable_stations(
            query=query,
            station_index=recall_bundle.station_index,
            fusion_report=fusion_report,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            compat_batch=compat_batch,
        )

        # M7: Cross-module candidate conservation ledger (recalled == playable + rejected)
        ledger_record = self.ledger.record_pipeline_run(
            query=query,
            recall_bundle=recall_bundle,
            fault_snapshot=fault_snapshot,
            throttle_snapshot=throttle_snapshot,
            compat_batch=compat_batch,
            eta_batch=eta_batch,
            idempotent=ledger_idempotent,
            idempotency_key=idempotency_key,
        )
        ledger_idempotency: dict[str, Any] | None = None
        if ledger_idempotent:
            registry = self.ledger.get_recall_order(query.query_id) or {}
            retry_count = int(registry.get("retry_count", 0))
            ledger_idempotency = {
                "query_id": query.query_id,
                "ledger_id": ledger_record.ledger_id,
                "created": retry_count == 0,
                "duplicate": retry_count > 0,
                "retry_count": retry_count,
                "physical_ledger_rows_for_query": self.ledger.count_order_ledger_rows(query.query_id),
            }

        return {
            "query_id": query.query_id,
            "driver_id": query.driver_id,
            "query_ts": query.query_ts,
            "recall_metrics": recall_bundle.metrics.to_dict(),
            "fusion": fusion_report.to_dict(),
            "fault_barrier": {
                "fault_epoch": fault_snapshot.fault_epoch,
                "fault_digest": fault_snapshot.fault_digest,
                "blocked_station_ids": list(fault_snapshot.blocked_station_ids()),
            },
            "grid_throttler": {
                "throttle_epoch": throttle_snapshot.throttle_epoch,
                "throttle_digest": throttle_snapshot.throttle_digest,
                "throttled_station_ids": list(throttle_snapshot.throttled_station_ids()),
                "cache_telemetry": throttle_snapshot.cache_telemetry.to_dict(),
            },
            "connector_gate": {
                "eligible_station_ids": list(compat_batch.eligible_station_ids),
                "compat_rejected_ids": list(compat_batch.compat_rejected_ids),
                "ood_rejected_ids": list(compat_batch.ood_rejected_ids),
            },
            "playable_chargers": [rec.to_dict() for rec in eta_batch.recommendations],
            "eta_cache_stats": eta_batch.cache_stats.to_dict(),
            "ledger": ledger_record.to_dict(),
            "ledger_idempotency": ledger_idempotency,
        }

    def execute_recall_order(
        self,
        raw_query: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        score_overrides: dict[str, dict[str, float]] | None = None,
        enable_ips: bool = True,
    ) -> dict[str, Any]:
        """Recall entry for a 寻桩单 with retry-safe (single-write) ledger persistence."""
        return self.execute_recall_pipeline(
            raw_query=raw_query,
            score_overrides=score_overrides,
            enable_ips=enable_ips,
            ledger_idempotent=True,
            idempotency_key=idempotency_key,
        )

    def run_reinstatement_scenario(self, scenario: dict[str, Any]) -> dict[str, Any]:
        """Execute the full 人工撤障 + 弱网补传预警 adjudication scenario.

        Applies optional seed fault rules / throttle plans, exercises the
        stale-telemetry ordering guard and the concurrent-plan CAS guard, runs
        the adjudication receipt, and replays the attached recall order twice to
        prove ledger retry idempotency.
        """
        self.bootstrap_sample_state(force_reload=False)

        seed_rules = scenario.get("seed_rules", [])
        if seed_rules:
            seed_epoch, seed_digest = self.fault_barrier.register_rules(seed_rules)
        else:
            seed_epoch, seed_digest = self.fault_barrier.current_epoch()

        seed_schedules = scenario.get("seed_schedules", [])
        if seed_schedules:
            self.throttler.register_schedules(seed_schedules)

        report: dict[str, Any] = {
            "scenario_id": scenario.get("scenario_id"),
            "title": scenario.get("title", ""),
            "description": scenario.get("description", ""),
            "seed_fault_epoch": seed_epoch,
            "seed_fault_digest": seed_digest,
        }

        # 1) Late old telemetry vs newer emergency shutdown ordering guard.
        stale = scenario.get("stale_telemetry")
        if isinstance(stale, dict):
            report["stale_telemetry_guard"] = self.reinstatement.ingest_telemetry(stale)

        # 2) Concurrent load-limit modification: older issued plan must not win.
        cas_spec = scenario.get("throttle_cas")
        if isinstance(cas_spec, dict):
            newer_plan = dict(cas_spec["newer_plan"])
            older_plan = dict(cas_spec["older_plan"])
            newer_result = self.throttler.submit_schedule_update(
                newer_plan,
                expected_version=cas_spec.get("newer_expected_version"),
            )
            older_result = self.throttler.submit_schedule_update(
                older_plan,
                expected_version=cas_spec.get("older_expected_version"),
            )
            final_schedule = self.throttler.list_schedules(feeder_id=older_plan["feeder_id"])
            final_row = next(
                (s.to_dict() for s in final_schedule if s.schedule_id == older_plan["schedule_id"]),
                None,
            )
            report["throttle_cas"] = {
                "newer_plan_result": newer_result.to_dict(),
                "older_plan_result": older_result.to_dict(),
                "older_plan_rejected": not older_result.applied,
                "older_reason_code": older_result.reason_code,
                "final_schedule": final_row,
                "newer_values_preserved": bool(
                    final_row
                    and int(final_row["updated_at"]) == int(newer_plan["updated_at"])
                    and float(final_row["current_load_kw"]) == float(newer_plan["current_load_kw"])
                ),
            }

        # 3) The core adjudication: clearance credential + delayed warning receipt.
        case_payload = scenario.get("case") or scenario
        receipt = self.reinstatement.adjudicate_case(case_payload)
        report["adjudication_receipt"] = receipt.to_dict()

        # 4) Same recall order retried twice -> exactly one ledger row.
        recall_query = scenario.get("recall_query")
        if isinstance(recall_query, dict):
            first = self.execute_recall_order(recall_query)
            second = self.execute_recall_order(recall_query)
            qid = recall_query["query_id"]
            report["ledger_retry"] = {
                "query_id": qid,
                "first_ledger_id": first["ledger"]["ledger_id"],
                "second_ledger_id": second["ledger"]["ledger_id"],
                "same_ledger_id": first["ledger"]["ledger_id"] == second["ledger"]["ledger_id"],
                "first_idempotency": first.get("ledger_idempotency"),
                "second_idempotency": second.get("ledger_idempotency"),
                "physical_ledger_rows_for_query": self.ledger.count_order_ledger_rows(qid),
                "registry": self.ledger.get_recall_order(qid),
            }
            registry = report["ledger_retry"]["registry"]
            if registry is not None:
                report["ledger_retry"]["retry_count"] = int(registry.get("retry_count", 0))

        return report

    def run_demo_suite(self) -> dict[str, Any]:
        """Run all normal driver queries from sample_data and summarize results."""
        boot = self.bootstrap_sample_state(force_reload=False)
        queries_raw = load_json_file(self.sample_dir / "driver_queries.json").get("queries", [])
        results = [self.execute_recall_pipeline(q) for q in queries_raw]
        return {
            "mode": "demo",
            "bootstrap": boot,
            "query_count": len(results),
            "all_conserved": all(r["ledger"]["conserved"] for r in results),
            "results": results,
        }

    def run_degraded_suite(self) -> dict[str, Any]:
        """Run all degraded edge-case scenarios from sample_data."""
        boot = self.bootstrap_sample_state(force_reload=False)
        scenarios = load_json_file(self.sample_dir / "degraded_scenarios.json").get("scenarios", [])
        outcomes = []
        for sc in scenarios:
            res = self.execute_recall_pipeline(
                raw_query=sc["query"],
                score_overrides=sc.get("score_overrides"),
            )
            outcomes.append(
                {
                    "scenario_id": sc["scenario_id"],
                    "description": sc["description"],
                    "recalled_count": res["ledger"]["recalled_count"],
                    "playable_count": res["ledger"]["playable_count"],
                    "rejected_count": res["ledger"]["rejected_count"],
                    "conserved": res["ledger"]["conserved"],
                    "empty_hit_flag": res["recall_metrics"]["empty_hit_flag"],
                    "ood_rejected_ids": res["connector_gate"]["ood_rejected_ids"],
                    "rejection_breakdown": res["ledger"]["rejection_breakdown"],
                    "channel_stats": res["fusion"]["channel_stats"],
                    "playable_station_ids": [p["station_id"] for p in res["playable_chargers"]],
                }
            )
        return {
            "mode": "degraded",
            "bootstrap": boot,
            "scenario_count": len(outcomes),
            "all_conserved": all(o["conserved"] for o in outcomes),
            "scenarios": outcomes,
        }


def _resolve_db_path(explicit_path: str | None) -> Path:
    if explicit_path:
        return Path(explicit_path)
    env_db = os.environ.get("EV_CHARGER_DB_PATH")
    if env_db:
        return Path(env_db)
    return Path(tempfile.gettempdir()) / "ev_charger_recall_4909.sqlite3"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ev-charger-recall",
        description="EV charger multi-channel recall coupled with fault barriers and grid throttling",
    )
    parser.add_argument("--db-path", default=None, help="Path to SQLite WAL state database")
    parser.add_argument("--policy-path", default=None, help="Path to charger_recall_policy.json")
    parser.add_argument("--sample-dir", default=None, help="Path to sample_data directory")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run standard sample driver recall scenarios")
    sub.add_parser("degraded", help="Run degraded resilience scenarios (scale distortion, OOD, zero-hit)")

    fault_p = sub.add_parser("fault", help="Inspect or mutate pile fault barrier rules")
    fault_p.add_argument("--station", default=None, help="Filter rules by station_id")
    fault_p.add_argument("--add-json", default=None, help="JSON string of a fault rule or list of rules")
    fault_p.add_argument("--remove-id", default=None, help="Remove fault rule by rule_id")
    fault_p.add_argument("--merged", action="store_true", help="Inspect merged non-overlapping outage windows")

    recall_p = sub.add_parser("recall", help="Execute recall pipeline for one driver query")
    recall_p.add_argument("--query-json", default=None, help="Inline JSON string for driver query")
    recall_p.add_argument("--query-file", default=None, help="Path to JSON file containing a driver query")
    recall_p.add_argument("--protocol", default=None, help="Override vehicle connector_protocol")
    recall_p.add_argument("--voltage", type=int, default=None, help="Override vehicle_voltage_v")
    recall_p.add_argument("--query-ts", type=int, default=None, help="Override query_ts epoch seconds")
    recall_p.add_argument("--export-ledger", default=None, help="Atomically export ledger JSON to path")

    ledger_p = sub.add_parser("ledger", help="Inspect or atomically export recall conservation ledgers")
    ledger_p.add_argument("--limit", type=int, default=20, help="Number of recent ledger records")
    ledger_p.add_argument("--export", default=None, help="Atomically export ledgers to JSON file")

    adj_p = sub.add_parser(
        "adjudicate",
        help="Adjudicate manual-clearance + weak-network late-warning reinstatement scenario",
    )
    adj_p.add_argument(
        "--scenario-file",
        default=None,
        help="Path to reinstatement scenario JSON (default: sample_data/reinstatement_scenario.json)",
    )
    adj_p.add_argument("--receipt-out", default=None, help="Optional path to write the adjudication report JSON")
    return parser


def run_cli(argv: list[str] | None = None) -> dict[str, Any]:
    parser = build_parser()
    args = parser.parse_args(argv)
    runtime = EvChargerRecallRuntime(
        db_path=_resolve_db_path(args.db_path),
        policy_path=args.policy_path,
        sample_dir=args.sample_dir,
    )

    if args.command == "demo":
        return runtime.run_demo_suite()

    if args.command == "degraded":
        return runtime.run_degraded_suite()

    if args.command == "fault":
        runtime.bootstrap_sample_state(force_reload=False)
        if args.add_json:
            parsed = json.loads(args.add_json)
            batch = parsed if isinstance(parsed, list) else [parsed]
            epoch, digest = runtime.fault_barrier.register_rules(batch)
            return {
                "action": "fault_registered",
                "registered_count": len(batch),
                "fault_epoch": epoch,
                "fault_digest": digest,
            }
        if args.remove_id:
            removed, epoch, digest = runtime.fault_barrier.remove_rule(args.remove_id)
            return {
                "action": "fault_removed",
                "rule_id": args.remove_id,
                "removed": removed,
                "fault_epoch": epoch,
                "fault_digest": digest,
            }
        if args.merged and args.station:
            return runtime.fault_barrier.inspect_merged_outage(args.station)
        epoch, digest = runtime.fault_barrier.current_epoch()
        rules = runtime.fault_barrier.list_rules(station_id=args.station)
        return {
            "fault_epoch": epoch,
            "fault_digest": digest,
            "rule_count": len(rules),
            "rules": [r.to_dict() for r in rules],
        }

    if args.command == "recall":
        runtime.bootstrap_sample_state(force_reload=False)
        if args.query_json:
            raw_query = json.loads(args.query_json)
        elif args.query_file:
            raw_query = load_json_file(args.query_file)
        else:
            raw_query = load_json_file(runtime.sample_dir / "driver_queries.json")["queries"][0]
        if args.protocol:
            raw_query["connector_protocol"] = args.protocol
        if args.voltage is not None:
            raw_query["vehicle_voltage_v"] = args.voltage
        if args.query_ts is not None:
            raw_query["query_ts"] = args.query_ts
        result = runtime.execute_recall_pipeline(raw_query)
        if args.export_ledger:
            receipt = runtime.ledger.export_atomic_json(args.export_ledger)
            result["export_receipt"] = receipt.to_dict()
        return result

    if args.command == "ledger":
        runtime.bootstrap_sample_state(force_reload=False)
        records = runtime.ledger.list_recent(limit=args.limit)
        out: dict[str, Any] = {
            "record_count": len(records),
            "all_conserved": all(bool(r.get("conserved")) for r in records),
            "records": records,
        }
        if args.export:
            receipt = runtime.ledger.export_atomic_json(args.export, limit=args.limit)
            out["export_receipt"] = receipt.to_dict()
        return out

    if args.command == "adjudicate":
        scenario_path = (
            Path(args.scenario_file)
            if args.scenario_file
            else runtime.sample_dir / "reinstatement_scenario.json"
        )
        scenario = load_json_file(scenario_path)
        report = runtime.run_reinstatement_scenario(scenario)
        if args.receipt_out:
            from ev_charger_recall.core.grid_state_db import atomic_write_json

            atomic_write_json(args.receipt_out, report)
            report["receipt_export_path"] = str(Path(args.receipt_out).resolve())
        return report

    raise ValueError(f"Unsupported command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    try:
        payload = run_cli(argv)
    except Exception as exc:
        err = {"error": type(exc).__name__, "message": str(exc)}
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
