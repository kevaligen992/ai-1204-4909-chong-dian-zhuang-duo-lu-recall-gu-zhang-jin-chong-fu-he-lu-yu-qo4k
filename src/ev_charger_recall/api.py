"""Pure-stdlib ThreadingHTTPServer API and socket-free dispatch() for EV charger recall."""

from __future__ import annotations

import json
import os
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ev_charger_recall.cli import EvChargerRecallRuntime
from ev_charger_recall.core.grid_state_db import load_json_file
from ev_charger_recall.grid_load_throttler.concurrency import StaleThrottlePlanError

ROUTE_MANIFEST: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness, SQLite WAL status, and active state epochs"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "POST", "path": "/api/recall", "summary": "Execute 7-module EV station recall and ETA ranking"},
    {"method": "POST", "path": "/api/recall/order", "summary": "Retry-safe recall order; same query_id writes one ledger row"},
    {"method": "POST", "path": "/api/degraded", "summary": "Run degraded scale-distortion, OOD, and zero-hit suite"},
    {"method": "GET", "path": "/api/faults", "summary": "List persisted pile fault barrier rules"},
    {"method": "POST", "path": "/api/faults", "summary": "Upsert pile fault rules and advance fault_epoch"},
    {"method": "POST", "path": "/api/telemetry/ingest", "summary": "Ingest late weak-network telemetry with newer-emergency ordering guard"},
    {"method": "GET", "path": "/api/throttles", "summary": "List persisted grid load throttling schedules"},
    {"method": "POST", "path": "/api/throttles", "summary": "Upsert grid load schedules and invalidate caches"},
    {"method": "POST", "path": "/api/throttles/cas", "summary": "CAS-guarded concurrent throttle plan write; stale older plan rejected"},
    {"method": "POST", "path": "/api/reinstatement/cases", "summary": "Adjudicate manual clearance + late warning and return 复服口径 receipt"},
    {"method": "POST", "path": "/api/reinstatement/scenario", "summary": "Run full reinstatement scenario incl. telemetry/CAS/ledger retry checks"},
    {"method": "GET", "path": "/api/ledger/latest", "summary": "Query recent candidate conservation ledgers"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Atomically export conservation ledgers to JSON"},
)

_DEFAULT_RUNTIME: EvChargerRecallRuntime | None = None


def get_default_runtime() -> EvChargerRecallRuntime:
    """Lazily initialize and bootstrap the singleton runtime for HTTP serving."""
    global _DEFAULT_RUNTIME
    if _DEFAULT_RUNTIME is None:
        db_path = os.environ.get(
            "EV_CHARGER_DB_PATH",
            str(Path(tempfile.gettempdir()) / "ev_charger_recall_api.sqlite3"),
        )
        _DEFAULT_RUNTIME = EvChargerRecallRuntime(db_path=db_path)
        _DEFAULT_RUNTIME.bootstrap_sample_state(force_reload=False)
    return _DEFAULT_RUNTIME


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    runtime: EvChargerRecallRuntime | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure in-process HTTP router returning (status_code, json_dict) without sockets."""
    rt = runtime if runtime is not None else get_default_runtime()
    verb = method.upper().strip()
    parsed = urlparse(path)
    clean_path = parsed.path.rstrip("/") or "/"
    qs = parse_qs(parsed.query)
    body = payload if isinstance(payload, dict) else {}

    try:
        if verb == "GET" and clean_path == "/healthz":
            f_epoch, f_digest = rt.fault_barrier.current_epoch()
            t_epoch, t_digest = rt.throttler.current_epoch()
            return 200, {
                "status": "ok",
                "service": "ev-charger-recall",
                "journal_mode": rt.db.get_journal_mode(),
                "fault_epoch": f_epoch,
                "fault_digest": f_digest,
                "throttle_epoch": t_epoch,
                "throttle_digest": t_digest,
            }

        if verb == "GET" and clean_path == "/routes":
            return 200, {"routes": list(ROUTE_MANIFEST)}

        if verb == "POST" and clean_path in ("/api/recall", "/api/recall/order"):
            raw_query = body.get("query") if isinstance(body.get("query"), dict) else body
            if not raw_query or "query_id" not in raw_query:
                sample_queries = load_json_file(rt.sample_dir / "driver_queries.json").get("queries", [])
                if not sample_queries:
                    return 400, {"error": "missing_query_payload"}
                raw_query = dict(sample_queries[0])
            overrides = body.get("score_overrides") if isinstance(body.get("score_overrides"), dict) else None
            enable_ips = bool(body.get("enable_ips", True))
            # The dedicated order endpoint is always retry-safe; /api/recall opts in
            # via idempotent/retry/dedupe flags or an explicit idempotency_key.
            idempotent = clean_path == "/api/recall/order" or bool(
                body.get("idempotent") or body.get("retry") or body.get("dedupe_ledger")
            )
            idempotency_key = body.get("idempotency_key")
            return 200, rt.execute_recall_pipeline(
                raw_query=raw_query,
                score_overrides=overrides,
                enable_ips=enable_ips,
                ledger_idempotent=idempotent,
                idempotency_key=str(idempotency_key) if idempotency_key else None,
            )

        if verb == "POST" and clean_path == "/api/degraded":
            return 200, rt.run_degraded_suite()

        if verb == "GET" and clean_path == "/api/faults":
            station_id = qs.get("station_id", [None])[0]
            epoch, digest = rt.fault_barrier.current_epoch()
            rules = rt.fault_barrier.list_rules(station_id=station_id)
            return 200, {
                "fault_epoch": epoch,
                "fault_digest": digest,
                "rule_count": len(rules),
                "rules": [r.to_dict() for r in rules],
            }

        if verb == "POST" and clean_path == "/api/faults":
            rules_in = body.get("rules")
            if isinstance(rules_in, list):
                batch = rules_in
            elif "rule_id" in body:
                batch = [body]
            else:
                return 400, {"error": "expected_rules_list_or_single_rule"}
            epoch, digest = rt.fault_barrier.register_rules(batch)
            return 200, {
                "registered_count": len(batch),
                "fault_epoch": epoch,
                "fault_digest": digest,
            }

        if verb == "GET" and clean_path == "/api/throttles":
            feeder_id = qs.get("feeder_id", [None])[0]
            epoch, digest = rt.throttler.current_epoch()
            schedules = rt.throttler.list_schedules(feeder_id=feeder_id)
            return 200, {
                "throttle_epoch": epoch,
                "throttle_digest": digest,
                "schedule_count": len(schedules),
                "cache_telemetry": rt.throttler.cache_telemetry().to_dict(),
                "schedules": [s.to_dict() for s in schedules],
            }

        if verb == "POST" and clean_path == "/api/throttles":
            scheds_in = body.get("schedules")
            if isinstance(scheds_in, list):
                batch = scheds_in
            elif "schedule_id" in body:
                batch = [body]
            else:
                return 400, {"error": "expected_schedules_list_or_single_schedule"}
            epoch, digest = rt.throttler.register_schedules(batch)
            return 200, {
                "registered_count": len(batch),
                "throttle_epoch": epoch,
                "throttle_digest": digest,
                "cache_telemetry": rt.throttler.cache_telemetry().to_dict(),
            }

        if verb == "GET" and clean_path == "/api/ledger/latest":
            limit = int(qs.get("limit", ["20"])[0])
            records = rt.ledger.list_recent(limit=limit)
            return 200, {
                "record_count": len(records),
                "all_conserved": all(bool(r.get("conserved")) for r in records),
                "records": records,
            }

        if verb == "POST" and clean_path == "/api/telemetry/ingest":
            receipt = rt.fault_barrier.ingest_telemetry_record(body)
            status_code = 200 if receipt.accepted else 202
            return status_code, receipt.to_dict()

        if verb == "POST" and clean_path == "/api/throttles/cas":
            if isinstance(body.get("updates"), list):
                expected = body.get("expected_versions") if isinstance(body.get("expected_versions"), dict) else None
                results = rt.throttler.submit_schedule_updates(body["updates"], expected_versions=expected)
                return 200, {
                    "results": [r.to_dict() for r in results],
                    "all_applied": all(r.applied for r in results),
                    "any_rejected_stale": any(
                        (not r.applied and r.reason_code in {"STALE_PLAN_OLDER_THAN_CURRENT", "VERSION_CONFLICT", "UPDATED_AT_CONFLICT"})
                        for r in results
                    ),
                }
            schedule = body.get("schedule") if isinstance(body.get("schedule"), dict) else body
            if "schedule_id" not in schedule:
                return 400, {"error": "expected_schedule_or_updates"}
            result = rt.throttler.submit_schedule_update(
                schedule,
                expected_version=body.get("expected_version"),
                expected_updated_at=body.get("expected_updated_at"),
                raise_on_conflict=bool(body.get("raise_on_conflict", False)),
            )
            return 200, result.to_dict()

        if verb == "POST" and clean_path == "/api/reinstatement/cases":
            case = body.get("case") if isinstance(body.get("case"), dict) else body
            if "station_id" not in case or (
                "warning" not in case and "warning_id" not in case
            ):
                return 400, {"error": "expected_reinstatement_case_with_station_and_warning"}
            receipt = rt.reinstatement.adjudicate_case(case)
            return 200, receipt.to_dict()

        if verb == "POST" and clean_path == "/api/reinstatement/scenario":
            scenario = body.get("scenario") if isinstance(body.get("scenario"), dict) else body
            if not isinstance(scenario, dict) or "case" not in scenario:
                return 400, {"error": "expected_reinstatement_scenario"}
            return 200, rt.run_reinstatement_scenario(scenario)

        if verb == "POST" and clean_path == "/api/ledger/export":
            target = body.get("export_path") or str(rt.db_path.parent / "conservation_ledger_export.json")
            limit = int(body.get("limit", 50))
            receipt = rt.ledger.export_atomic_json(target, limit=limit)
            return 200, receipt.to_dict()

        return 404, {"error": "route_not_found", "method": verb, "path": clean_path}
    except StaleThrottlePlanError as exc:
        return 409, {
            "error": "StaleThrottlePlanError",
            "message": str(exc),
            "decision": exc.decision.to_dict(),
        }
    except (ValueError, KeyError, TypeError) as exc:
        return 400, {"error": type(exc).__name__, "message": str(exc)}


def make_handler(runtime: EvChargerRecallRuntime) -> type[BaseHTTPRequestHandler]:
    """Bind a ThreadingHTTPServer request handler to a specific EvChargerRecallRuntime."""

    class EvChargerRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = (json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status, body = dispatch("GET", self.path, None, runtime=runtime)
            self._send_json(status, body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": "invalid_json", "message": str(exc)})
                return
            status, body = dispatch("POST", self.path, payload, runtime=runtime)
            self._send_json(status, body)

    return EvChargerRequestHandler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    runtime: EvChargerRecallRuntime | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer instance."""
    rt = runtime if runtime is not None else get_default_runtime()
    return ThreadingHTTPServer((host, port), make_handler(rt))


def main() -> int:
    host = os.environ.get("EV_CHARGER_HOST", "0.0.0.0")
    port = int(os.environ.get("EV_CHARGER_PORT", "8000"))
    server = create_server(host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
