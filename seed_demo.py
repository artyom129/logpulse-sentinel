"""Fills the database with a believable day of incidents for the dashboard."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from app.config import load_settings
from app.database import acknowledge_incident, clear_all, init_db, list_incidents
from app.engine import IncidentEngine

random.seed(7)

settings = load_settings()
init_db(settings.database_path)
clear_all(settings.database_path)
engine = IncidentEngine(settings)

now = datetime.now(timezone.utc).replace(microsecond=0)
api_log = str(settings.base_dir / "sample_logs" / "application.log")
worker_log = str(settings.base_dir / "sample_logs" / "worker.log")


def at(hours_ago: float) -> str:
    return (now - timedelta(hours=hours_ago)).isoformat()


def burst(source: str, start_hours_ago: float, minutes: int, lines: int, template: str) -> None:
    offsets = sorted(random.uniform(0, minutes) / 60 for _ in range(lines))
    for index, offset in enumerate(offsets):
        line = template.format(n=index, ms=random.randint(900, 4000))
        engine.ingest_line(source, line, created_at=at(start_hours_ago - offset))


# Night: the database pool runs dry for 50 minutes, then recovers.
burst(api_log, 19.5, 50, 46, "ERROR postgres connection timeout after {ms}ms pool=api retry={n}")
engine.ingest_line(api_log, "INFO postgres connection recovered, pool healthy", created_at=at(18.6))

# Morning: the payment gateway flaps twice.
burst(api_log, 9.2, 25, 18, "ERROR payment gateway timeout for order 81{n:02d} after {ms}ms")
engine.ingest_line(api_log, "INFO payment gateway recovered; success rate normal", created_at=at(8.7))
burst(api_log, 6.4, 12, 9, "ERROR checkout payment declined by gateway code=5{n}")
engine.ingest_line(api_log, "INFO payment gateway success rate normal", created_at=at(6.1))

# All day: failed logins, someone is looking at it.
for hour in (14, 11, 7, 5, 2.5, 1.2):
    burst(api_log, hour, 20, random.randint(2, 5), "WARN auth login failed for user{n}@example.com ip=192.168.1.{n}")

# Afternoon: disk fills up and is still not fixed.
burst(worker_log, 3.1, 90, 7, "WARN filesystem usage reached 9{n}% on /var/data")

# Last hour: workers crash on memory, still open and critical.
burst(worker_log, 0.9, 50, 14, "CRITICAL worker queue crashed: out of memory job_id=88{n:03d}")

for row in list_incidents(settings.database_path):
    if row["rule_id"] == "auth_failure":
        acknowledge_incident(settings.database_path, row["id"])

print("Demo day created.")
print(f"Database: {settings.database_path}")
print("Start the dashboard: python run.py")
