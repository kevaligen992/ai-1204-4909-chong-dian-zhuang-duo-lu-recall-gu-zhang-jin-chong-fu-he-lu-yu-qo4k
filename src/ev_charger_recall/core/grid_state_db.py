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
                """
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

    def insert_ledger_record(self, record: dict[str, Any]) -> None:
        """Persist a recall conservation ledger entry."""
        with self._lock, self._connect() as conn:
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
