"""SQLite WAL state database for fault rules, grid throttle epochs, and recall ledgers."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


def compute_stable_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over JSON-serializable state."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_json_file(path: str | Path) -> dict[str, Any]:
    """Load a UTF-8 JSON object from disk."""
    target = Path(path)
    with target.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object at {target}, got {type(data).__name__}")
    return data


def load_policy_config(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load charger recall policy JSON from explicit path, env var, or repo default."""
    if policy_path is None:
        env_path = os.environ.get("EV_CHARGER_POLICY_PATH")
        if env_path:
            policy_path = Path(env_path)
        else:
            policy_path = Path(__file__).resolve().parents[3] / "configs" / "charger_recall_policy.json"
    return load_json_file(policy_path)


def atomic_write_json(target_path: str | Path, payload: dict[str, Any]) -> Path:
    """Atomically write JSON to disk using temp file + fsync + os.replace."""
    dest = Path(target_path).resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".ledger_tmp_", suffix=".json", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


class GridStateDatabase:
    """Thread-safe SQLite WAL store managing fault barriers, grid throttles, epochs, and ledgers."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS fault_rules (
                    rule_id TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    severity INTEGER NOT NULL,
                    derate_ratio REAL NOT NULL DEFAULT 1.0,
                    start_ts INTEGER NOT NULL,
                    end_ts INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_fault_rules_station ON fault_rules(station_id);

                CREATE TABLE IF NOT EXISTS grid_throttles (
                    schedule_id TEXT PRIMARY KEY,
                    feeder_id TEXT NOT NULL,
                    start_ts INTEGER NOT NULL,
                    end_ts INTEGER NOT NULL,
                    feeder_cap_kw REAL NOT NULL,
                    current_load_kw REAL NOT NULL,
                    max_concurrent_stalls INTEGER NOT NULL,
                    active_stalls INTEGER NOT NULL,
                    tariff_band TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_grid_throttles_feeder ON grid_throttles(feeder_id);

                CREATE TABLE IF NOT EXISTS state_epochs (
                    domain_key TEXT PRIMARY KEY,
                    epoch_version INTEGER NOT NULL,
                    state_digest TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recall_ledgers (
                    ledger_id TEXT PRIMARY KEY,
                    query_id TEXT NOT NULL,
                    driver_id TEXT NOT NULL,
                    query_ts INTEGER NOT NULL,
                    fault_epoch INTEGER NOT NULL,
                    throttle_epoch INTEGER NOT NULL,
                    fault_digest TEXT NOT NULL,
                    throttle_digest TEXT NOT NULL,
                    recalled_count INTEGER NOT NULL,
                    playable_count INTEGER NOT NULL,
                    rejected_count INTEGER NOT NULL,
                    conserved INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recall_ledgers_created ON recall_ledgers(created_at DESC);

                CREATE TABLE IF NOT EXISTS clearance_credentials (
                    credential_id TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    operator_id TEXT NOT NULL,
                    issued_at INTEGER NOT NULL,
                    valid_until INTEGER NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 1,
                    evidence_ref TEXT NOT NULL DEFAULT '',
                    cleared_rule_ids_json TEXT NOT NULL DEFAULT '[]',
                    note TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_clearance_credentials_station
                    ON clearance_credentials(station_id, issued_at DESC);

                CREATE TABLE IF NOT EXISTS supplementary_warnings (
                    warning_id TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    warning_code TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'MEDIUM',
                    severity_level INTEGER NOT NULL DEFAULT 50,
                    observed_at INTEGER NOT NULL,
                    received_at INTEGER NOT NULL,
                    source TEXT NOT NULL DEFAULT 'PILE_TELEMETRY',
                    network TEXT NOT NULL DEFAULT 'WEAK_NETWORK_STORE_FORWARD',
                    thermal_correlated INTEGER,
                    disposition TEXT NOT NULL DEFAULT 'RECEIVED',
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_supplementary_warnings_station
                    ON supplementary_warnings(station_id, observed_at DESC);

                CREATE TABLE IF NOT EXISTS station_telemetry_events (
                    event_id TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    observed_at INTEGER NOT NULL,
                    received_at INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT '',
                    disposition TEXT NOT NULL,
                    reason_code TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_station_telemetry_station
                    ON station_telemetry_events(station_id, observed_at DESC);

                CREATE TABLE IF NOT EXISTS reinspection_tickets (
                    ticket_id TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    credential_id TEXT NOT NULL DEFAULT '',
                    warning_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    reason TEXT NOT NULL DEFAULT '',
                    due_at INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_reinspection_tickets_station
                    ON reinspection_tickets(station_id, status);

                CREATE TABLE IF NOT EXISTS review_alerts (
                    alert_id TEXT PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    warning_id TEXT NOT NULL DEFAULT '',
                    credential_id TEXT NOT NULL DEFAULT '',
                    severity TEXT NOT NULL DEFAULT 'REVIEW',
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    message TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS review_alerts_station
                    ON review_alerts(station_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS reinstatement_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL UNIQUE,
                    station_id TEXT NOT NULL,
                    ruling TEXT NOT NULL,
                    restoration_basis_code TEXT NOT NULL,
                    restored INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS reinstatement_receipts_station
                    ON reinstatement_receipts(station_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS recall_order_registry (
                    query_id TEXT PRIMARY KEY,
                    ledger_id TEXT NOT NULL,
                    driver_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    first_recorded_at INTEGER NOT NULL,
                    last_retry_at INTEGER NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                );
                """
            )
            # Lightweight forward migrations for databases created by earlier snapshots.
            throttle_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(grid_throttles)").fetchall()
            }
            if "version" not in throttle_cols:
                conn.execute(
                    "ALTER TABLE grid_throttles ADD COLUMN version INTEGER NOT NULL DEFAULT 1"
                )
            now_ts = int(time.time())
            for domain_key in ("fault_barrier", "grid_throttler"):
                row = conn.execute(
                    "SELECT domain_key FROM state_epochs WHERE domain_key = ?",
                    (domain_key,),
                ).fetchone()
                if row is None:
                    empty_digest = compute_stable_digest({"domain": domain_key, "items": []})
                    conn.execute(
                        "INSERT INTO state_epochs (domain_key, epoch_version, state_digest, updated_at) "
                        "VALUES (?, 1, ?, ?)",
                        (domain_key, empty_digest, now_ts),
                    )

    def get_journal_mode(self) -> str:
        """Return active SQLite journal mode (expected: wal)."""
        with self._lock, self._connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def get_epoch(self, domain_key: str) -> tuple[int, str]:
        """Return (epoch_version, state_digest) for a state domain."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT epoch_version, state_digest FROM state_epochs WHERE domain_key = ?",
                (domain_key,),
            ).fetchone()
            if row is None:
                return 0, compute_stable_digest({"domain": domain_key, "items": []})
            return int(row["epoch_version"]), str(row["state_digest"])

    def _bump_epoch_locked(self, conn: sqlite3.Connection, domain_key: str, snapshot_items: list[dict[str, Any]]) -> tuple[int, str]:
        row = conn.execute(
            "SELECT epoch_version FROM state_epochs WHERE domain_key = ?",
            (domain_key,),
        ).fetchone()
        next_epoch = int(row["epoch_version"]) + 1 if row else 1
        digest = compute_stable_digest({"domain": domain_key, "epoch": next_epoch, "items": snapshot_items})
        now_ts = int(time.time())
        conn.execute(
            """
            INSERT INTO state_epochs (domain_key, epoch_version, state_digest, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(domain_key) DO UPDATE SET
                epoch_version = excluded.epoch_version,
                state_digest = excluded.state_digest,
                updated_at = excluded.updated_at
            """,
            (domain_key, next_epoch, digest, now_ts),
        )
        return next_epoch, digest

    def upsert_fault_rules(self, rules: list[dict[str, Any]]) -> tuple[int, str]:
        """Persist fault rules and atomically advance fault_barrier epoch."""
        with self._lock, self._connect() as conn:
            for item in rules:
                conn.execute(
                    """
                    INSERT INTO fault_rules (
                        rule_id, station_id, action, severity, derate_ratio,
                        start_ts, end_ts, updated_at, reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rule_id) DO UPDATE SET
                        station_id = excluded.station_id,
                        action = excluded.action,
                        severity = excluded.severity,
                        derate_ratio = excluded.derate_ratio,
                        start_ts = excluded.start_ts,
                        end_ts = excluded.end_ts,
                        updated_at = excluded.updated_at,
                        reason = excluded.reason
                    """,
                    (
                        str(item["rule_id"]),
                        str(item["station_id"]),
                        str(item["action"]),
                        int(item["severity"]),
                        float(item.get("derate_ratio", 1.0)),
                        int(item["start_ts"]),
                        int(item["end_ts"]),
                        int(item["updated_at"]),
                        str(item["reason"]),
                    ),
                )
            rows = conn.execute("SELECT * FROM fault_rules ORDER BY rule_id ASC").fetchall()
            snapshot = [dict(r) for r in rows]
            return self._bump_epoch_locked(conn, "fault_barrier", snapshot)

    def delete_fault_rule(self, rule_id: str) -> tuple[bool, int, str]:
        """Remove a fault rule by ID and advance fault_barrier epoch when removed."""
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM fault_rules WHERE rule_id = ?", (rule_id,))
            rows = conn.execute("SELECT * FROM fault_rules ORDER BY rule_id ASC").fetchall()
            snapshot = [dict(r) for r in rows]
            if cur.rowcount > 0:
                epoch, digest = self._bump_epoch_locked(conn, "fault_barrier", snapshot)
                return True, epoch, digest
            epoch, digest = self.get_epoch("fault_barrier")
            return False, epoch, digest

    def list_fault_rules(self, station_id: str | None = None) -> list[dict[str, Any]]:
        """Query persisted fault barrier rules, optionally filtered by station_id."""
        with self._lock, self._connect() as conn:
            if station_id:
                rows = conn.execute(
                    "SELECT * FROM fault_rules WHERE station_id = ? ORDER BY rule_id ASC",
                    (station_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM fault_rules ORDER BY station_id ASC, rule_id ASC").fetchall()
            return [dict(r) for r in rows]

    def upsert_grid_throttles(self, schedules: list[dict[str, Any]]) -> tuple[int, str]:
        """Persist grid throttling schedules and atomically advance grid_throttler epoch."""
        now_ts = int(time.time())
        with self._lock, self._connect() as conn:
            for item in schedules:
                conn.execute(
                    """
                    INSERT INTO grid_throttles (
                        schedule_id, feeder_id, start_ts, end_ts, feeder_cap_kw,
                        current_load_kw, max_concurrent_stalls, active_stalls,
                        tariff_band, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(schedule_id) DO UPDATE SET
                        feeder_id = excluded.feeder_id,
                        start_ts = excluded.start_ts,
                        end_ts = excluded.end_ts,
                        feeder_cap_kw = excluded.feeder_cap_kw,
                        current_load_kw = excluded.current_load_kw,
                        max_concurrent_stalls = excluded.max_concurrent_stalls,
                        active_stalls = excluded.active_stalls,
                        tariff_band = excluded.tariff_band,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(item["schedule_id"]),
                        str(item["feeder_id"]),
                        int(item["start_ts"]),
                        int(item["end_ts"]),
                        float(item["feeder_cap_kw"]),
                        float(item["current_load_kw"]),
                        int(item["max_concurrent_stalls"]),
                        int(item["active_stalls"]),
                        str(item.get("tariff_band", "PEAK_SHEDDING")),
                        int(item.get("updated_at", now_ts)),
                    ),
                )
            rows = conn.execute("SELECT * FROM grid_throttles ORDER BY schedule_id ASC").fetchall()
            snapshot = [dict(r) for r in rows]
            return self._bump_epoch_locked(conn, "grid_throttler", snapshot)

    def list_grid_throttles(self, feeder_id: str | None = None) -> list[dict[str, Any]]:
        """Query persisted grid throttling schedules."""
        with self._lock, self._connect() as conn:
            if feeder_id:
                rows = conn.execute(
                    "SELECT * FROM grid_throttles WHERE feeder_id = ? ORDER BY start_ts ASC, schedule_id ASC",
                    (feeder_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM grid_throttles ORDER BY feeder_id ASC, start_ts ASC, schedule_id ASC"
                ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _insert_ledger_row_locked(conn: sqlite3.Connection, record: dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT OR REPLACE INTO recall_ledgers (
                ledger_id, query_id, driver_id, query_ts,
                fault_epoch, throttle_epoch, fault_digest, throttle_digest,
                recalled_count, playable_count, rejected_count, conserved,
                payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(record["ledger_id"]),
                str(record["query_id"]),
                str(record["driver_id"]),
                int(record["query_ts"]),
                int(record["fault_epoch"]),
                int(record["throttle_epoch"]),
                str(record["fault_digest"]),
                str(record["throttle_digest"]),
                int(record["recalled_count"]),
                int(record["playable_count"]),
                int(record["rejected_count"]),
                1 if record["conserved"] else 0,
                json.dumps(record, ensure_ascii=False, sort_keys=True),
                int(record["created_at"]),
            ),
        )

    def insert_ledger_record(self, record: dict[str, Any]) -> None:
        """Persist a recall conservation ledger entry."""
        with self._lock, self._connect() as conn:
            self._insert_ledger_row_locked(conn, record)

    def persist_ledger_record_once(
        self,
        record: dict[str, Any],
        idempotency_key: str = "",
        retry_at: int | None = None,
    ) -> tuple[dict[str, Any], bool, int]:
        """Persist a ledger entry exactly once per recall order (query_id).

        Retries of the same 寻桩单 return the originally stored record and bump the
        registry retry counter instead of inserting a duplicate ledger row. The
        ledger row and the order registry row are committed in one SQLite transaction.
        Returns ``(stored_record_payload, created, retry_count)``.
        """
        now_ts = int(time.time())
        retry_ts = int(retry_at) if retry_at is not None else now_ts
        query_id = str(record["query_id"])
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM recall_order_registry WHERE query_id = ?",
                (query_id,),
            ).fetchone()
            if existing is not None:
                retry_count = int(existing["retry_count"]) + 1
                conn.execute(
                    """
                    UPDATE recall_order_registry
                       SET last_retry_at = ?,
                           retry_count = ?,
                           idempotency_key = CASE WHEN ? = '' THEN idempotency_key ELSE ? END
                     WHERE query_id = ?
                    """,
                    (retry_ts, retry_count, str(idempotency_key or ""), str(idempotency_key or ""), query_id),
                )
                stored = json.loads(str(existing["payload_json"]))
                return stored, False, retry_count

            self._insert_ledger_row_locked(conn, record)
            conn.execute(
                """
                INSERT INTO recall_order_registry (
                    query_id, ledger_id, driver_id, idempotency_key,
                    first_recorded_at, last_retry_at, retry_count, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    query_id,
                    str(record["ledger_id"]),
                    str(record["driver_id"]),
                    str(idempotency_key or ""),
                    int(record.get("created_at", now_ts)),
                    retry_ts,
                    json.dumps(record, ensure_ascii=False, sort_keys=True),
                ),
            )
            return record, True, 0

    def get_recall_order_registry(self, query_id: str) -> dict[str, Any] | None:
        """Fetch the idempotency registry row for a recall order (query_id)."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM recall_order_registry WHERE query_id = ?",
                (str(query_id),),
            ).fetchone()
            return dict(row) if row else None

    def count_ledger_records_for_query(self, query_id: str) -> int:
        """Count physical ledger rows sharing a query_id."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM recall_ledgers WHERE query_id = ?",
                (str(query_id),),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_ledger_records(self, limit: int = 20) -> list[dict[str, Any]]:
        """Fetch most recent recall ledger entries."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM recall_ledgers ORDER BY created_at DESC, ledger_id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [json.loads(str(r["payload_json"])) for r in rows]

    def get_ledger_record(self, ledger_id: str) -> dict[str, Any] | None:
        """Fetch a single ledger entry by ledger_id."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM recall_ledgers WHERE ledger_id = ?",
                (ledger_id,),
            ).fetchone()
            return json.loads(str(row["payload_json"])) if row else None

    def cas_upsert_grid_throttle(
        self,
        item: dict[str, Any],
        expected_version: int | None = None,
        expected_updated_at: int | None = None,
    ) -> dict[str, Any]:
        """Compare-and-set write for one throttle plan under concurrent modification.

        Two guards prevent an earlier-issued stale plan from overwriting a newer
        limit result:

        - optimistic version CAS: ``expected_version`` must equal the stored
          ``version`` (0/None semantics: a missing row expects version 0);
        - monotonic plan freshness: an incoming plan whose issuance timestamp
          (``updated_at``) is older than the stored result's ``updated_at`` is
          rejected as ``STALE_PLAN_OLDER_THAN_CURRENT``.

        The write and the ``grid_throttler`` epoch bump happen in one WAL
        transaction under the process lock. Returns a structured result dict.
        """
        schedule_id = str(item["schedule_id"])
        incoming_updated = int(item.get("updated_at", item.get("start_ts", 0)))
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM grid_throttles WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            current = dict(row) if row is not None else None
            current_version = int(current["version"]) if current is not None else 0
            current_updated = int(current["updated_at"]) if current is not None else 0

            def _reject(reason_code: str) -> dict[str, Any]:
                epoch, digest = self.get_epoch("grid_throttler")
                return {
                    "schedule_id": schedule_id,
                    "applied": False,
                    "reason_code": reason_code,
                    "version": current_version,
                    "epoch": epoch,
                    "digest": digest,
                    "current": current,
                }

            if expected_version is not None and int(expected_version) != current_version:
                return _reject("VERSION_CONFLICT")
            if expected_updated_at is not None and int(expected_updated_at) != current_updated:
                return _reject("UPDATED_AT_CONFLICT")
            if current is not None and incoming_updated < current_updated:
                return _reject("STALE_PLAN_OLDER_THAN_CURRENT")

            new_version = current_version + 1 if current is not None else 1
            now_ts = int(time.time())
            conn.execute(
                """
                INSERT INTO grid_throttles (
                    schedule_id, feeder_id, start_ts, end_ts, feeder_cap_kw,
                    current_load_kw, max_concurrent_stalls, active_stalls,
                    tariff_band, updated_at, version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(schedule_id) DO UPDATE SET
                    feeder_id = excluded.feeder_id,
                    start_ts = excluded.start_ts,
                    end_ts = excluded.end_ts,
                    feeder_cap_kw = excluded.feeder_cap_kw,
                    current_load_kw = excluded.current_load_kw,
                    max_concurrent_stalls = excluded.max_concurrent_stalls,
                    active_stalls = excluded.active_stalls,
                    tariff_band = excluded.tariff_band,
                    updated_at = excluded.updated_at,
                    version = excluded.version
                """,
                (
                    schedule_id,
                    str(item["feeder_id"]),
                    int(item["start_ts"]),
                    int(item["end_ts"]),
                    float(item["feeder_cap_kw"]),
                    float(item["current_load_kw"]),
                    int(item["max_concurrent_stalls"]),
                    int(item["active_stalls"]),
                    str(item.get("tariff_band", "PEAK_SHEDDING")),
                    incoming_updated if incoming_updated else now_ts,
                    new_version,
                ),
            )
            rows = conn.execute("SELECT * FROM grid_throttles ORDER BY schedule_id ASC").fetchall()
            snapshot = [dict(r) for r in rows]
            epoch, digest = self._bump_epoch_locked(conn, "grid_throttler", snapshot)
            updated_row = conn.execute(
                "SELECT * FROM grid_throttles WHERE schedule_id = ?",
                (schedule_id,),
            ).fetchone()
            return {
                "schedule_id": schedule_id,
                "applied": True,
                "reason_code": "APPLIED",
                "version": new_version,
                "epoch": epoch,
                "digest": digest,
                "current": dict(updated_row) if updated_row is not None else None,
            }

    # ------------------------------------------------------------------
    # Reinstatement adjudication domain stores (manual clearance, late
    # warnings, telemetry ordering audit, tickets, alerts, receipts).
    # ------------------------------------------------------------------

    def insert_clearance_credential(self, record: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO clearance_credentials (
                    credential_id, station_id, operator_id, issued_at, valid_until,
                    verified, evidence_ref, cleared_rule_ids_json, note,
                    payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["credential_id"]),
                    str(record["station_id"]),
                    str(record["operator_id"]),
                    int(record["issued_at"]),
                    int(record["valid_until"]),
                    1 if record.get("verified", True) else 0,
                    str(record.get("evidence_ref", "")),
                    json.dumps(list(record.get("cleared_rule_ids", ())), ensure_ascii=False),
                    str(record.get("note", "")),
                    json.dumps(record, ensure_ascii=False, sort_keys=True),
                    int(record.get("created_at", int(time.time()))),
                ),
            )

    def list_clearance_credentials(self, station_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if station_id:
                rows = conn.execute(
                    "SELECT payload_json FROM clearance_credentials WHERE station_id = ? "
                    "ORDER BY issued_at DESC, credential_id ASC",
                    (station_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM clearance_credentials "
                    "ORDER BY issued_at DESC, credential_id ASC"
                ).fetchall()
            return [json.loads(str(r["payload_json"])) for r in rows]

    def insert_supplementary_warning(self, record: dict[str, Any]) -> None:
        thermal = record.get("thermal_correlated")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO supplementary_warnings (
                    warning_id, station_id, warning_code, severity, severity_level,
                    observed_at, received_at, source, network, thermal_correlated,
                    disposition, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["warning_id"]),
                    str(record["station_id"]),
                    str(record["warning_code"]),
                    str(record.get("severity", "MEDIUM")),
                    int(record.get("severity_level", 50)),
                    int(record["observed_at"]),
                    int(record["received_at"]),
                    str(record.get("source", "PILE_TELEMETRY")),
                    str(record.get("network", "WEAK_NETWORK_STORE_FORWARD")),
                    None if thermal is None else (1 if thermal else 0),
                    str(record.get("disposition", "RECEIVED")),
                    json.dumps(record, ensure_ascii=False, sort_keys=True),
                    int(record.get("created_at", int(time.time()))),
                ),
            )

    def update_warning_disposition(self, warning_id: str, disposition: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE supplementary_warnings SET disposition = ? WHERE warning_id = ?",
                (str(disposition), str(warning_id)),
            )

    def list_supplementary_warnings(self, station_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if station_id:
                rows = conn.execute(
                    "SELECT payload_json FROM supplementary_warnings WHERE station_id = ? "
                    "ORDER BY observed_at DESC, warning_id ASC",
                    (station_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM supplementary_warnings "
                    "ORDER BY observed_at DESC, warning_id ASC"
                ).fetchall()
            return [json.loads(str(r["payload_json"])) for r in rows]

    def insert_telemetry_event(self, record: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO station_telemetry_events (
                    event_id, station_id, observed_at, received_at, state,
                    disposition, reason_code, reason, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["event_id"]),
                    str(record["station_id"]),
                    int(record["observed_at"]),
                    int(record.get("received_at", record["observed_at"])),
                    str(record.get("state", "")),
                    str(record.get("disposition", "ACCEPTED")),
                    str(record.get("reason_code", "")),
                    str(record.get("reason", "")),
                    json.dumps(record, ensure_ascii=False, sort_keys=True),
                    int(record.get("created_at", int(time.time()))),
                ),
            )

    def latest_telemetry_observed_at(self, station_id: str) -> int | None:
        """Highest observed_at among accepted telemetry events for a station."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(observed_at) AS max_obs FROM station_telemetry_events "
                "WHERE station_id = ? AND disposition = 'ACCEPTED'",
                (str(station_id),),
            ).fetchone()
            return int(row["max_obs"]) if row is not None and row["max_obs"] is not None else None

    def insert_reinspection_ticket(self, record: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO reinspection_tickets (
                    ticket_id, station_id, credential_id, warning_id, status,
                    reason, due_at, payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["ticket_id"]),
                    str(record["station_id"]),
                    str(record.get("credential_id", "")),
                    str(record.get("warning_id", "")),
                    str(record.get("status", "OPEN")),
                    str(record.get("reason", "")),
                    int(record.get("due_at", 0)),
                    json.dumps(record, ensure_ascii=False, sort_keys=True),
                    int(record.get("created_at", int(time.time()))),
                    int(record.get("updated_at", record.get("created_at", int(time.time())))),
                ),
            )

    def list_reinspection_tickets(self, station_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if station_id:
                rows = conn.execute(
                    "SELECT payload_json FROM reinspection_tickets WHERE station_id = ? "
                    "ORDER BY created_at DESC, ticket_id ASC",
                    (station_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM reinspection_tickets "
                    "ORDER BY created_at DESC, ticket_id ASC"
                ).fetchall()
            return [json.loads(str(r["payload_json"])) for r in rows]

    def insert_review_alert(self, record: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO review_alerts (
                    alert_id, station_id, warning_id, credential_id, severity,
                    status, message, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["alert_id"]),
                    str(record["station_id"]),
                    str(record.get("warning_id", "")),
                    str(record.get("credential_id", "")),
                    str(record.get("severity", "REVIEW")),
                    str(record.get("status", "OPEN")),
                    str(record.get("message", "")),
                    json.dumps(record, ensure_ascii=False, sort_keys=True),
                    int(record.get("created_at", int(time.time()))),
                ),
            )

    def list_review_alerts(self, station_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if station_id:
                rows = conn.execute(
                    "SELECT payload_json FROM review_alerts WHERE station_id = ? "
                    "ORDER BY created_at DESC, alert_id ASC",
                    (station_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload_json FROM review_alerts ORDER BY created_at DESC, alert_id ASC"
                ).fetchall()
            return [json.loads(str(r["payload_json"])) for r in rows]

    def insert_reinstatement_receipt(self, record: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO reinstatement_receipts (
                    receipt_id, case_id, station_id, ruling,
                    restoration_basis_code, restored, created_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(record["receipt_id"]),
                    str(record["case_id"]),
                    str(record["station_id"]),
                    str(record["ruling"]),
                    str(record["restoration_basis"]["code"]),
                    1 if record.get("restored") else 0,
                    int(record.get("created_at", int(time.time()))),
                    json.dumps(record, ensure_ascii=False, sort_keys=True),
                ),
            )

    def get_reinstatement_receipt_by_case(self, case_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM reinstatement_receipts WHERE case_id = ?",
                (str(case_id),),
            ).fetchone()
            return json.loads(str(row["payload_json"])) if row else None

    def list_reinstatement_receipts(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM reinstatement_receipts "
                "ORDER BY created_at DESC, receipt_id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [json.loads(str(r["payload_json"])) for r in rows]
