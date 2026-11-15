import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.database import events_by_hour
from app.engine import IncidentEngine
from app.exporter import incidents_to_csv, incidents_to_xlsx
from app.main import create_app
from app.telegram import TelegramClient
from app.views import duration, occurrence_strip


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings_override=settings)) as test_client:
        yield test_client


def test_bad_created_at_is_a_422_not_a_500(client):
    response = client.post("/api/ingest", json={"source": "a.log", "line": "ERROR payment gateway timeout", "created_at": "soon"})
    assert response.status_code == 422
    assert "ISO 8601" in response.json()["detail"]


def test_unknown_filter_values(client):
    assert client.get("/api/incidents", params={"status": "everything"}).status_code == 422
    # The HTML page shrugs it off and shows everything.
    assert client.get("/incidents", params={"status": "everything"}).status_code == 200


def test_pages_render_with_data(client):
    created = client.post("/api/ingest", json={"source": "a.log", "line": "CRITICAL worker crashed: out of memory"}).json()
    incident_id = created["result"]["incident_id"]
    for path in ("/", "/incidents", f"/incidents/{incident_id}", "/settings"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "worker crash" in response.text.lower(), path


def test_missing_incident_is_a_page_in_the_browser_and_json_in_the_api(client):
    page = client.get("/incidents/999")
    assert page.status_code == 404
    assert "Nothing here" in page.text
    api = client.get("/api/incidents/999")
    assert api.status_code == 404
    assert api.json() == {"detail": "Incident not found"}


def test_health_checks_the_database(client):
    body = client.get("/health").json()
    assert body["database"] == "ok"
    assert "files" in body


def test_exports_do_not_turn_log_text_into_formulas():
    rows = [{"id": 1, "title": "=HYPERLINK(\"http://x\",\"click\")", "status": "open", "count": 2, "sample_message": "+cmd|' /C calc'!A0"}]

    text = incidents_to_csv(rows).decode("utf-8-sig")
    assert "'=HYPERLINK" in text
    assert "'+cmd" in text

    with zipfile.ZipFile(io.BytesIO(incidents_to_xlsx(rows))) as archive:
        sheet = archive.read("xl/worksheets/sheet1.xml").decode()
        strings = archive.read("xl/sharedStrings.xml").decode()
    assert "<f>" not in sheet
    assert "HYPERLINK" in strings


def test_events_by_hour_has_24_buckets(settings):
    from datetime import datetime, timezone

    engine = IncidentEngine(settings)
    engine.ingest_line("a.log", "ERROR payment gateway timeout", created_at="2026-11-15T09:10:00Z")
    engine.ingest_line("a.log", "INFO payment gateway recovered", created_at="2026-11-15T09:40:00Z")
    buckets = events_by_hour(settings.database_path, 24, now=datetime(2026, 11, 15, 12, 5, tzinfo=timezone.utc))
    assert len(buckets) == 24
    nine = next(bucket for bucket in buckets if bucket["hour"].startswith("2026-11-15T09"))
    assert (nine["incidents"], nine["recoveries"]) == (1, 1)


def test_views_helpers():
    assert duration("2026-11-15T10:00:00+00:00", "2026-11-15T11:25:00+00:00") == "1 h 25 min"
    events = [{"kind": "incident", "created_at": "2026-11-15T10:00:00+00:00"}, {"kind": "incident", "created_at": "2026-11-15T11:00:00+00:00"}]
    strip = occurrence_strip(events, "2026-11-15T10:00:00+00:00", "2026-11-15T11:00:00+00:00", buckets=4)
    assert strip == [1, 0, 0, 1]


def test_config_rejects_typos(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[[rules]]\nid = "x"\ntitle = "X"\nseverity = "criticall"\npattern = "boom"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="severity"):
        load_settings(config)
    config.write_text('[[rules]]\nid = "x"\ntitle = "X"\npattern = "a"\n[[rules]]\nid = "x"\ntitle = "Y"\npattern = "b"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="twice"):
        load_settings(config)


def test_telegram_skips_backlog_and_understands_group_commands(settings, monkeypatch):
    from dataclasses import replace

    configured = replace(settings, telegram_enabled=True, telegram_token="t", telegram_chat_id="42")
    client = TelegramClient(configured, stats_provider=lambda: {"open": 3, "critical": 1})
    sent: list[str] = []
    updates = [{"update_id": 10, "message": {"chat": {"id": 42}, "text": "/status"}}]

    def fake_request(method, payload):
        if method == "getUpdates":
            return {"result": updates}
        sent.append(payload["text"])
        return {}

    monkeypatch.setattr(client, "_request", fake_request)
    assert client.poll_once() == 0  # yesterday's /status is not answered
    assert sent == []

    updates[:] = [{"update_id": 11, "message": {"chat": {"id": 42}, "text": "/open@LogPulseBot"}}]
    assert client.poll_once() == 1
    assert "Open incidents: 3" in sent[0]
