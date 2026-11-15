from dataclasses import replace

import pytest

from app.database import dashboard_stats, get_incident, list_incidents, resolve_incident
from app.engine import IncidentEngine, InvalidTimestamp, normalize_message, parse_timestamp


def test_numbers_glued_to_units_still_group(settings):
    # "\b\d+\b" used to miss "1500ms", so every line opened a new incident.
    engine = IncidentEngine(settings)
    first = engine.ingest_line("api.log", "ERROR postgres connection timeout after 1500ms retry3")
    second = engine.ingest_line("api.log", "ERROR postgres connection timeout after 1832ms retry4")
    assert first["incident_id"] == second["incident_id"]
    assert len(list_incidents(settings.database_path)) == 1


def test_uuids_and_hex_ids_are_ignored_when_grouping():
    a = normalize_message("worker crashed job=550e8400-e29b-41d4-a716-446655440000 trace=9f86d081884c7d65")
    b = normalize_message("worker crashed job=123e4567-e89b-12d3-a456-426614174000 trace=deadbeef00112233")
    assert a == b


def test_late_lines_widen_the_incident_window(settings):
    engine = IncidentEngine(settings)
    engine.ingest_line("api.log", "ERROR database connection timeout", created_at="2026-11-15T10:00:00+00:00")
    result = engine.ingest_line("api.log", "ERROR database connection timeout", created_at="2026-11-15T09:30:00+00:00")
    row = get_incident(settings.database_path, result["incident_id"])
    assert row["first_seen"] == "2026-11-15T09:30:00+00:00"
    assert row["last_seen"] == "2026-11-15T10:00:00+00:00"


def test_timestamps_without_zone_are_utc_and_bad_ones_are_rejected():
    assert parse_timestamp("2026-11-15T10:00:00") == "2026-11-15T10:00:00+00:00"
    assert parse_timestamp("2026-11-15T10:00:00Z") == "2026-11-15T10:00:00+00:00"
    assert parse_timestamp("2026-11-15T15:00:00+05:00") == "2026-11-15T10:00:00+00:00"
    with pytest.raises(InvalidTimestamp):
        parse_timestamp("yesterday")


def test_repeat_alerts_respect_the_dedupe_window(settings):
    sent: list[str] = []
    configured = replace(settings, repeat_alert_every=2, dedupe_window_seconds=600)
    engine = IncidentEngine(configured, notifier=sent.append)
    line = "ERROR payment gateway timeout"

    engine.ingest_line("api.log", line, created_at="2026-11-15T10:00:00Z")  # new: alert
    engine.ingest_line("api.log", line, created_at="2026-11-15T10:01:00Z")  # count 2, but 1 min later: quiet
    engine.ingest_line("api.log", line, created_at="2026-11-15T10:02:00Z")
    engine.ingest_line("api.log", line, created_at="2026-11-15T10:12:00Z")  # count 4, 12 min later: alert

    assert len(sent) == 2
    assert sent[0].startswith("🚨 NEW INCIDENT")
    assert sent[1].startswith("⚠️ STILL HAPPENING")


def test_acknowledged_incidents_stop_repeat_alerts(settings):
    from app.database import acknowledge_incident

    sent: list[str] = []
    engine = IncidentEngine(replace(settings, repeat_alert_every=1, dedupe_window_seconds=1), notifier=sent.append)
    first = engine.ingest_line("api.log", "ERROR payment gateway timeout", created_at="2026-11-15T10:00:00Z")
    acknowledge_incident(settings.database_path, first["incident_id"])
    engine.ingest_line("api.log", "ERROR payment gateway timeout", created_at="2026-11-15T11:00:00Z")
    assert len(sent) == 1


def test_a_failing_notifier_does_not_lose_the_line(settings):
    def broken(_: str) -> None:
        raise RuntimeError("telegram is down")

    engine = IncidentEngine(settings, notifier=broken)
    result = engine.ingest_line("api.log", "ERROR payment gateway timeout")
    assert get_incident(settings.database_path, result["incident_id"])["count"] == 1


def test_recovery_is_recorded_on_every_closed_incident(settings):
    engine = IncidentEngine(settings)
    one = engine.ingest_line("api.log", "ERROR payment gateway timeout")
    two = engine.ingest_line("api.log", "ERROR checkout payment declined")
    engine.ingest_line("api.log", "INFO payment gateway recovered")
    for result in (one, two):
        kinds = [event["kind"] for event in get_incident(settings.database_path, result["incident_id"])["events"]]
        assert "recovery" in kinds


def test_mttr_ignores_manual_resolves(settings):
    engine = IncidentEngine(settings)
    engine.ingest_line("api.log", "ERROR database connection timeout", created_at="2026-11-15T10:00:00Z")
    engine.ingest_line("api.log", "INFO database connection recovered", created_at="2026-11-15T10:30:00Z")
    manual = engine.ingest_line("worker.log", "CRITICAL worker crashed: out of memory", created_at="2026-11-01T10:00:00Z")
    resolve_incident(settings.database_path, manual["incident_id"])

    stats = dashboard_stats(settings.database_path)
    assert stats["mttr_minutes"] == 30.0
    assert stats["recovered_samples"] == 1


def test_search_treats_percent_as_text(settings):
    engine = IncidentEngine(settings)
    engine.ingest_line("worker.log", "WARN filesystem usage reached 94% on /var/data")
    engine.ingest_line("api.log", "ERROR payment gateway timeout")
    found = list_incidents(settings.database_path, query="94%")
    assert [row["rule_id"] for row in found] == ["disk_pressure"]
    assert list_incidents(settings.database_path, query="%") == list_incidents(settings.database_path, query="94%")
