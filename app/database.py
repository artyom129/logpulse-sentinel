from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    title TEXT NOT NULL,
    severity TEXT NOT NULL,
    service TEXT NOT NULL,
    source TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'open',
    sample_message TEXT NOT NULL,
    recovered_at TEXT,
    acknowledged_at TEXT,
    resolved_manually INTEGER NOT NULL DEFAULT 0,
    last_alert_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status);
CREATE INDEX IF NOT EXISTS idx_incidents_fingerprint ON incidents(fingerprint);
CREATE INDEX IF NOT EXISTS idx_incidents_last_seen ON incidents(last_seen DESC);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER,
    rule_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    service TEXT NOT NULL,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(incident_id) REFERENCES incidents(id)
);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_incident ON events(incident_id, created_at DESC);

-- Where the monitor stopped reading each file, so a restart does not replay the log.
CREATE TABLE IF NOT EXISTS file_offsets (
    path TEXT PRIMARY KEY,
    device INTEGER,
    inode INTEGER,
    offset INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# Columns added after the first release. init_db adds them to older databases.
LATE_COLUMNS = {"incidents": {"last_alert_at": "TEXT"}}

OPEN_STATUSES = ("open", "acknowledged")


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    # sqlite3's own context manager commits but never closes; on Windows the
    # open handles kept the database file locked.
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(db_path: str | Path) -> None:
    with connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        for table, columns in LATE_COLUMNS.items():
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, kind in columns.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")


def get_open_incident(db_path: str | Path, fingerprint: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM incidents
            WHERE fingerprint = ? AND status IN ('open', 'acknowledged')
            ORDER BY id DESC LIMIT 1
            """,
            (fingerprint,),
        ).fetchone()
    return dict(row) if row else None


def create_incident(
    db_path: str | Path,
    *,
    fingerprint: str,
    rule_id: str,
    title: str,
    severity: str,
    service: str,
    source: str,
    message: str,
    created_at: str,
) -> int:
    with connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO incidents (
                fingerprint, rule_id, title, severity, service, source,
                first_seen, last_seen, count, status, sample_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'open', ?)
            """,
            (fingerprint, rule_id, title, severity, service, source, created_at, created_at, message),
        )
        return int(cursor.lastrowid)


def increment_incident(db_path: str | Path, incident_id: int, *, created_at: str) -> int:
    with connect(db_path) as conn:
        # Lines can arrive out of order (a backfill, a webhook retry), so the
        # window only ever widens: first_seen takes the earliest, last_seen the latest.
        conn.execute(
            """
            UPDATE incidents
            SET count = count + 1, first_seen = min(first_seen, ?), last_seen = max(last_seen, ?)
            WHERE id = ?
            """,
            (created_at, created_at, incident_id),
        )
        row = conn.execute("SELECT count FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    return int(row["count"])


def mark_alerted(db_path: str | Path, incident_id: int, *, alerted_at: str) -> None:
    with connect(db_path) as conn:
        conn.execute("UPDATE incidents SET last_alert_at = ? WHERE id = ?", (alerted_at, incident_id))


def insert_event(
    db_path: str | Path,
    *,
    incident_id: int | None,
    rule_id: str,
    kind: str,
    severity: str,
    service: str,
    source: str,
    message: str,
    created_at: str,
) -> int:
    with connect(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO events (
                incident_id, rule_id, kind, severity, service, source, message, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (incident_id, rule_id, kind, severity, service, source, message, created_at),
        )
        return int(cursor.lastrowid)


def recover_incidents(
    db_path: str | Path,
    *,
    rule_id: str,
    source: str,
    recovered_at: str,
) -> list[int]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id FROM incidents
            WHERE rule_id = ? AND source = ? AND status IN ('open', 'acknowledged')
            """,
            (rule_id, source),
        ).fetchall()
        ids = [int(row["id"]) for row in rows]
        conn.executemany(
            """
            UPDATE incidents
            SET status = 'recovered', recovered_at = ?, last_seen = max(last_seen, ?)
            WHERE id = ?
            """,
            [(recovered_at, recovered_at, item) for item in ids],
        )
    return ids


def list_incidents(
    db_path: str | Path,
    *,
    status: str | None = None,
    severity: str | None = None,
    query: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if severity:
        clauses.append("severity = ?")
        params.append(severity)
    if query:
        clauses.append(
            "(title LIKE ? ESCAPE '\\' OR service LIKE ? ESCAPE '\\' "
            "OR source LIKE ? ESCAPE '\\' OR sample_message LIKE ? ESCAPE '\\')"
        )
        # % and _ typed by the user are literal characters, not wildcards.
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.extend([f"%{escaped}%"] * 4)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM incidents {where} ORDER BY last_seen DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def get_incident(db_path: str | Path, incident_id: int) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        if not row:
            return None
        incident = dict(row)
        events = conn.execute(
            "SELECT * FROM events WHERE incident_id = ? ORDER BY created_at DESC, id DESC LIMIT 250",
            (incident_id,),
        ).fetchall()
    incident["events"] = [dict(item) for item in events]
    return incident


def acknowledge_incident(db_path: str | Path, incident_id: int) -> bool:
    with connect(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE incidents
            SET status = 'acknowledged', acknowledged_at = ?
            WHERE id = ? AND status = 'open'
            """,
            (utc_now(), incident_id),
        )
    return cursor.rowcount > 0


def resolve_incident(db_path: str | Path, incident_id: int) -> bool:
    now = utc_now()
    with connect(db_path) as conn:
        cursor = conn.execute(
            """
            UPDATE incidents
            SET status = 'resolved', recovered_at = ?, last_seen = max(last_seen, ?), resolved_manually = 1
            WHERE id = ? AND status IN ('open', 'acknowledged')
            """,
            (now, now, incident_id),
        )
    return cursor.rowcount > 0


def dashboard_stats(db_path: str | Path) -> dict[str, Any]:
    today = datetime.now(timezone.utc).date().isoformat()
    with connect(db_path) as conn:
        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(status IN ('open', 'acknowledged')) AS open,
                SUM(severity = 'critical' AND status IN ('open', 'acknowledged')) AS critical
            FROM incidents
            """
        ).fetchone()
        events_today = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE substr(created_at, 1, 10) = ?",
            (today,),
        ).fetchone()["n"]
        matched_lines = conn.execute("SELECT COUNT(*) AS n FROM events WHERE kind = 'incident'").fetchone()["n"]
        # MTTR counts incidents that recovered on their own; a manual "resolve"
        # says when someone clicked a button, not when the service came back.
        rows = conn.execute(
            """
            SELECT first_seen, recovered_at FROM incidents
            WHERE recovered_at IS NOT NULL AND resolved_manually = 0
            """
        ).fetchall()

    durations: list[float] = []
    for row in rows:
        try:
            start = datetime.fromisoformat(row["first_seen"])
            end = datetime.fromisoformat(row["recovered_at"])
            durations.append(max((end - start).total_seconds(), 0))
        except (TypeError, ValueError):
            continue
    mttr_minutes = round(sum(durations) / len(durations) / 60, 1) if durations else 0.0
    return {
        "total": int(counts["total"] or 0),
        "open": int(counts["open"] or 0),
        "critical": int(counts["critical"] or 0),
        "events_today": int(events_today),
        "matched_lines": int(matched_lines),
        "mttr_minutes": mttr_minutes,
        "recovered_samples": len(durations),
    }


def events_by_hour(db_path: str | Path, hours: int = 24, now: datetime | None = None) -> list[dict[str, Any]]:
    """Matched lines per hour for the last `hours` hours, empty hours included."""
    end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=hours - 1)
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT substr(created_at, 1, 13) AS hour,
                   SUM(kind = 'incident') AS incidents,
                   SUM(kind = 'recovery') AS recoveries
            FROM events
            WHERE created_at >= ?
            GROUP BY hour
            """,
            (start.isoformat(),),
        ).fetchall()
    by_hour = {row["hour"]: row for row in rows}
    buckets = []
    for step in range(hours):
        moment = start + timedelta(hours=step)
        key = moment.isoformat()[:13]
        row = by_hour.get(key)
        buckets.append(
            {
                "hour": moment.isoformat(),
                "incidents": int(row["incidents"] or 0) if row else 0,
                "recoveries": int(row["recoveries"] or 0) if row else 0,
            }
        )
    return buckets


def recent_events(db_path: str | Path, limit: int = 20) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM events ORDER BY created_at DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def load_offset(db_path: str | Path, path: str) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM file_offsets WHERE path = ?", (path,)).fetchone()
    return dict(row) if row else None


def save_offset(db_path: str | Path, path: str, *, device: int | None, inode: int | None, offset: int) -> None:
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO file_offsets (path, device, inode, offset, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                device = excluded.device, inode = excluded.inode,
                offset = excluded.offset, updated_at = excluded.updated_at
            """,
            (path, device, inode, offset, utc_now()),
        )


def clear_all(db_path: str | Path) -> None:
    with connect(db_path) as conn:
        conn.execute("DELETE FROM events")
        conn.execute("DELETE FROM incidents")
        conn.execute("DELETE FROM file_offsets")
        conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('events', 'incidents')")
