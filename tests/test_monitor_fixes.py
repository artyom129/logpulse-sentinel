from dataclasses import replace

from app.database import get_incident, list_incidents
from app.engine import IncidentEngine
from app.monitor import LogMonitor


def test_half_written_line_waits_for_its_newline(settings):
    log = settings.monitored_files[0]
    log.write_bytes(b"ERROR database connec")
    monitor = LogMonitor(IncidentEngine(settings))

    assert monitor.tick() == 0  # nothing complete yet
    with log.open("ab") as handle:
        handle.write(b"tion timeout retry=1\n")
    assert monitor.tick() == 1

    rows = list_incidents(settings.database_path)
    assert len(rows) == 1
    assert rows[0]["sample_message"] == "ERROR database connection timeout retry=1"


def test_restart_does_not_replay_the_log(settings):
    log = settings.monitored_files[0]
    log.write_text("ERROR database connection timeout retry=1\nERROR database connection timeout retry=2\n", encoding="utf-8")

    assert LogMonitor(IncidentEngine(settings)).tick() == 2
    # A fresh monitor is what the service gets after a restart.
    assert LogMonitor(IncidentEngine(settings)).tick() == 0

    incident = list_incidents(settings.database_path)[0]
    assert get_incident(settings.database_path, incident["id"])["count"] == 2


def test_start_at_end_skips_existing_lines_of_a_new_file(settings):
    log = settings.monitored_files[0]
    log.write_text("ERROR database connection timeout retry=1\n", encoding="utf-8")
    monitor = LogMonitor(IncidentEngine(replace(settings, start_at_end=True)))
    assert monitor.tick() == 0
    with log.open("a", encoding="utf-8") as handle:
        handle.write("ERROR payment gateway timeout\n")
    assert monitor.tick() == 1


def test_one_broken_file_does_not_stop_the_others(settings, tmp_path):
    good = tmp_path / "good.log"
    bad = tmp_path / "bad.log"
    good.write_text("ERROR payment gateway timeout\n", encoding="utf-8")
    bad.write_text("ERROR database connection timeout\n", encoding="utf-8")
    engine = IncidentEngine(replace(settings, monitored_files=(bad, good)))
    original = engine.ingest_line

    def flaky(source, line, **kwargs):
        if source.endswith("bad.log"):
            raise OSError("disk read error")
        return original(source, line, **kwargs)

    engine.ingest_line = flaky
    monitor = LogMonitor(engine)
    assert monitor.tick() == 1
    assert monitor.status.files[str(bad)] == "error"
    assert "bad.log" in monitor.status.last_error
    assert monitor.status.files[str(good)] == "ok"


def test_missing_file_is_reported_not_raised(settings, tmp_path):
    monitor = LogMonitor(IncidentEngine(replace(settings, monitored_files=(tmp_path / "nope.log",))))
    assert monitor.tick() == 0
    assert monitor.status.files[str(tmp_path / "nope.log")] == "missing"
