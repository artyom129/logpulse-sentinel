from __future__ import annotations

import hashlib
import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .config import Settings
from .database import (
    create_incident,
    get_open_incident,
    increment_incident,
    insert_event,
    mark_alerted,
    recover_incidents,
)
from .detector import Detection, Detector

log = logging.getLogger(__name__)

Notifier = Callable[[str], None]

UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
HEX_ID = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b", re.I)
DIGITS = re.compile(r"\d+")
SPACES = re.compile(r"\s+")


class InvalidTimestamp(ValueError):
    pass


def parse_timestamp(value: str | None) -> str:
    """ISO 8601 in, UTC ISO 8601 out. A time without a zone is taken as UTC."""
    if not value:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as error:
        raise InvalidTimestamp(f"created_at is not an ISO 8601 time: {value!r}") from error
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def normalize_message(message: str) -> str:
    """The shape of a message, with the parts that change on every line removed."""
    value = message.lower()
    value = UUID.sub("<uuid>", value)
    value = HEX_ID.sub("<hex>", value)
    # Plain \b\d+\b missed numbers glued to units ("1500ms", "retry3"), so the
    # same failure split into a new incident on every line.
    value = DIGITS.sub("#", value)
    value = SPACES.sub(" ", value).strip()
    return value[:500]


class IncidentEngine:
    def __init__(self, settings: Settings, notifier: Notifier | None = None):
        self.settings = settings
        self.db_path = settings.database_path
        self.detector = Detector(settings)
        self.notifier = notifier
        # The file monitor and the HTTP API both feed lines in. Without the lock
        # two threads could each miss the open incident and create a duplicate.
        self._lock = threading.Lock()

    def fingerprint(self, detection: Detection, source: str) -> str:
        material = "|".join([detection.rule_id, Path(source).name.lower(), normalize_message(detection.message)])
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _notify(self, text: str) -> None:
        if not self.notifier:
            return
        try:
            self.notifier(text)
        except Exception:
            log.exception("Notification failed")

    def _should_repeat_alert(self, incident: dict, count: int, now: str) -> bool:
        if incident["status"] == "acknowledged":
            return False  # someone is already on it
        if count % self.settings.repeat_alert_every != 0:
            return False
        last = incident.get("last_alert_at")
        if not last:
            return True
        elapsed = datetime.fromisoformat(now) - datetime.fromisoformat(last)
        return elapsed.total_seconds() >= self.settings.dedupe_window_seconds

    def ingest_line(self, source: str, line: str, *, created_at: str | None = None) -> dict | None:
        detection = self.detector.detect(line)
        if not detection:
            return None
        timestamp = parse_timestamp(created_at)
        with self._lock:
            if detection.kind == "recovery":
                return self._recover(detection, source, timestamp)
            return self._record(detection, source, timestamp)

    def _recover(self, detection: Detection, source: str, timestamp: str) -> dict:
        recovered_ids = recover_incidents(
            self.db_path, rule_id=detection.rule_id, source=source, recovered_at=timestamp
        )
        # One event per closed incident, so each incident's timeline shows its recovery.
        for incident_id in recovered_ids or [None]:
            insert_event(
                self.db_path,
                incident_id=incident_id,
                rule_id=detection.rule_id,
                kind="recovery",
                severity=detection.severity,
                service=detection.service,
                source=source,
                message=detection.message,
                created_at=timestamp,
            )
        if recovered_ids:
            self._notify(
                f"✅ RECOVERED\n{detection.title}\nSource: {source}\nClosed incidents: {len(recovered_ids)}"
            )
        return {"kind": "recovery", "incident_ids": recovered_ids, "rule_id": detection.rule_id}

    def _record(self, detection: Detection, source: str, timestamp: str) -> dict:
        fingerprint = self.fingerprint(detection, source)
        existing = get_open_incident(self.db_path, fingerprint)
        is_new = existing is None

        if existing:
            incident_id = int(existing["id"])
            count = increment_incident(self.db_path, incident_id, created_at=timestamp)
        else:
            incident_id = create_incident(
                self.db_path,
                fingerprint=fingerprint,
                rule_id=detection.rule_id,
                title=detection.title,
                severity=detection.severity,
                service=detection.service,
                source=source,
                message=detection.message,
                created_at=timestamp,
            )
            count = 1

        insert_event(
            self.db_path,
            incident_id=incident_id,
            rule_id=detection.rule_id,
            kind="incident",
            severity=detection.severity,
            service=detection.service,
            source=source,
            message=detection.message,
            created_at=timestamp,
        )

        alert = is_new or self._should_repeat_alert(existing, count, timestamp)
        if alert:
            prefix = "🚨 NEW INCIDENT" if is_new else "⚠️ STILL HAPPENING"
            self._notify(
                f"{prefix}\n{detection.title}\n"
                f"Severity: {detection.severity.upper()}\n"
                f"Service: {detection.service}\n"
                f"Source: {source}\n"
                f"Count: {count}\n"
                f"{detection.message[:500]}"
            )
            mark_alerted(self.db_path, incident_id, alerted_at=timestamp)

        return {
            "kind": "incident",
            "incident_id": incident_id,
            "is_new": is_new,
            "count": count,
            "rule_id": detection.rule_id,
            "alerted": alert,
        }
