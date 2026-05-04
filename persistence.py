from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

_DB_PATH = Path.home() / ".hermes" / "ama_state.db"

_CREATE_TABLES = """
CREATE TABLE IF NOT EXISTS ama_performance (
    task_type TEXT NOT NULL,
    mode TEXT NOT NULL,
    trials INTEGER NOT NULL DEFAULT 0,
    successes INTEGER NOT NULL DEFAULT 0,
    avg_tokens REAL NOT NULL DEFAULT 0,
    avg_time REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (task_type, mode)
);

CREATE TABLE IF NOT EXISTS ama_executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    task TEXT,
    task_type TEXT,
    complexity_score REAL,
    mode_used TEXT,
    original_mode TEXT,
    success INTEGER,
    token_usage INTEGER,
    time_taken REAL,
    switched_modes INTEGER,
    switch_reason TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

_MIGRATE_SQL = [
    "ALTER TABLE ama_executions ADD COLUMN trace_id TEXT",
    "ALTER TABLE ama_executions ADD COLUMN status TEXT",
    "ALTER TABLE ama_executions ADD COLUMN error_category TEXT",
    "ALTER TABLE ama_executions ADD COLUMN retries_attempted INTEGER DEFAULT 0",
    "ALTER TABLE ama_executions ADD COLUMN timeout_seconds INTEGER",
]


@dataclass
class ExecutionRecord:
    session_id: Optional[str]
    task: str
    task_type: str
    complexity_score: float
    mode_used: str
    original_mode: Optional[str]
    success: bool
    token_usage: int
    time_taken: float
    switched_modes: bool
    switch_reason: Optional[str] = None
    trace_id: Optional[str] = None
    status: Optional[str] = None
    error_category: Optional[str] = None
    retries_attempted: int = 0
    timeout_seconds: Optional[int] = None


_conn: Optional[sqlite3.Connection] = None
_conn_lock = threading.Lock()


def _get_conn() -> sqlite3.Connection:
    global _conn
    with _conn_lock:
        if _conn is None:
            _conn = sqlite3.connect(str(_DB_PATH), check_same_thread=False)
            _conn.row_factory = sqlite3.Row
            _conn.executescript(_CREATE_TABLES)
            for sql in _MIGRATE_SQL:
                try:
                    _conn.execute(sql)
                except sqlite3.OperationalError:
                    pass
        return _conn


def load_performance() -> Dict[str, Dict[str, Dict]]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT task_type, mode, trials, successes, avg_tokens, avg_time FROM ama_performance"
    ).fetchall()
    result: Dict[str, Dict[str, Dict]] = {}
    for row in rows:
        result.setdefault(row["task_type"], {})[row["mode"]] = {
            "trials": row["trials"],
            "successes": row["successes"],
            "avg_tokens": row["avg_tokens"],
            "avg_time": row["avg_time"],
        }
    return result


def save_performance(task_type: str, mode: str, stats: Dict) -> None:
    conn = _get_conn()
    conn.execute(
        """INSERT INTO ama_performance (task_type, mode, trials, successes, avg_tokens, avg_time)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(task_type, mode) DO UPDATE SET
             trials=excluded.trials, successes=excluded.successes,
             avg_tokens=excluded.avg_tokens, avg_time=excluded.avg_time""",
        (
            task_type,
            mode,
            stats["trials"],
            stats["successes"],
            stats["avg_tokens"],
            stats["avg_time"],
        ),
    )
    conn.commit()


def record_execution(
    record: Optional[ExecutionRecord] = None,
    *,
    session_id: Optional[str] = None,
    task: str = "",
    task_type: str = "",
    complexity_score: float = 0.0,
    mode_used: str = "",
    original_mode: Optional[str] = None,
    success: bool = False,
    token_usage: int = 0,
    time_taken: float = 0.0,
    switched_modes: bool = False,
    switch_reason: Optional[str] = None,
    trace_id: Optional[str] = None,
    status: Optional[str] = None,
    error_category: Optional[str] = None,
    retries_attempted: int = 0,
    timeout_seconds: Optional[int] = None,
) -> None:
    if record is not None:
        session_id = record.session_id
        task = record.task
        task_type = record.task_type
        complexity_score = record.complexity_score
        mode_used = record.mode_used
        original_mode = record.original_mode
        success = record.success
        token_usage = record.token_usage
        time_taken = record.time_taken
        switched_modes = record.switched_modes
        switch_reason = record.switch_reason
        trace_id = record.trace_id
        status = record.status
        error_category = record.error_category
        retries_attempted = record.retries_attempted
        timeout_seconds = record.timeout_seconds

    conn = _get_conn()
    conn.execute(
        """INSERT INTO ama_executions
           (session_id, task, task_type, complexity_score, mode_used, original_mode,
            success, token_usage, time_taken, switched_modes, switch_reason,
            trace_id, status, error_category, retries_attempted, timeout_seconds)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            session_id, task, task_type, complexity_score, mode_used, original_mode,
            int(success), token_usage, time_taken, int(switched_modes), switch_reason,
            trace_id, status, error_category, retries_attempted, timeout_seconds,
        ),
    )
    conn.commit()


def get_execution_by_trace_id(trace_id: str) -> Optional[Dict[str, Any]]:
    conn = _get_conn()
    row = conn.execute(
        "SELECT * FROM ama_executions WHERE trace_id = ?", (trace_id,)
    ).fetchone()
    if row:
        return dict(row)
    return None


def get_stats(detail: bool = False) -> Dict[str, Any]:
    conn = _get_conn()
    total = conn.execute("SELECT COUNT(*) as c FROM ama_executions").fetchone()["c"]
    if total == 0:
        return {"total_executions": 0}

    mode_usage = {}
    for row in conn.execute(
        "SELECT mode_used, COUNT(*) as cnt FROM ama_executions GROUP BY mode_used"
    ).fetchall():
        mode_usage[row["mode_used"]] = row["cnt"]

    success_rates = {}
    for row in conn.execute(
        "SELECT mode_used, SUM(success) as s, COUNT(*) as t FROM ama_executions GROUP BY mode_used"
    ).fetchall():
        success_rates[row["mode_used"]] = {
            "rate": row["s"] / row["t"],
            "count": row["t"],
        }

    result = {
        "total_executions": total,
        "mode_usage": mode_usage,
        "success_rates": success_rates,
    }

    if detail:
        perf = {}
        for row in conn.execute("SELECT * FROM ama_performance").fetchall():
            perf.setdefault(row["task_type"], {})[row["mode"]] = {
                "trials": row["trials"],
                "successes": row["successes"],
                "avg_tokens": row["avg_tokens"],
                "avg_time": row["avg_time"],
            }
        result["historical_performance"] = perf

    return result
