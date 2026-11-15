from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import views
from .config import SEVERITIES, STATUSES, Settings, load_settings
from .database import (
    acknowledge_incident,
    connect,
    dashboard_stats,
    events_by_hour,
    get_incident,
    init_db,
    list_incidents,
    recent_events,
    resolve_incident,
)
from .engine import IncidentEngine, InvalidTimestamp
from .exporter import incidents_to_csv, incidents_to_xlsx
from .monitor import LogMonitor
from .telegram import TelegramClient

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent

Status = Literal["open", "acknowledged", "recovered", "resolved"]
Severity = Literal["critical", "high", "medium", "low"]


class IngestRequest(BaseModel):
    source: str = Field(min_length=1, max_length=500)
    line: str = Field(min_length=1, max_length=20000)
    created_at: str | None = Field(default=None, description="ISO 8601; a time without a zone is UTC")


def _choice(value: str | None, allowed: tuple[str, ...]) -> str | None:
    # The HTML filters send "" for "all"; anything unknown is treated the same way.
    return value if value in allowed else None


def create_app(
    config_path: str | Path | None = None,
    *,
    settings_override: Settings | None = None,
) -> FastAPI:
    settings = settings_override or load_settings(config_path)
    init_db(settings.database_path)

    telegram = TelegramClient(settings, stats_provider=lambda: dashboard_stats(settings.database_path))
    engine = IncidentEngine(settings, notifier=telegram.send)
    monitor = LogMonitor(engine)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = asyncio.Event()

        async def every(seconds: float, job) -> None:
            while not stop.is_set():
                try:
                    await asyncio.to_thread(job)
                except Exception:
                    # Before, one exception ended the task and monitoring stopped
                    # silently for good. Now it is logged and the loop carries on.
                    log.exception("Background job failed")
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=seconds)

        tasks = [asyncio.create_task(every(settings.scan_interval_seconds, monitor.tick))]
        if telegram.enabled and settings.telegram_poll_commands:
            tasks.append(asyncio.create_task(every(settings.telegram_poll_interval_seconds, telegram.poll_once)))

        yield
        stop.set()
        for task in tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(
        title=settings.app_name,
        description="Watches log files, groups repeated errors into incidents and tracks recovery.",
        version="1.1.0",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.monitor = monitor
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=BASE_DIR / "templates")
    templates.env.filters.update(when=views.when, ago=views.ago)
    templates.env.globals.update(duration=views.duration)

    def page(request: Request, name: str, **context) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name=name,
            context={"app_name": settings.app_name, "monitor": monitor.status, **context},
        )

    @app.exception_handler(StarletteHTTPException)
    async def html_errors(request: Request, error: StarletteHTTPException):
        # The API keeps JSON errors; people in the browser get a page they can navigate from.
        wants_html = not request.url.path.startswith(("/api/", "/exports/", "/health", "/docs", "/openapi"))
        if wants_html and error.status_code == 404:
            return templates.TemplateResponse(
                request=request,
                name="not_found.html",
                context={"app_name": settings.app_name, "monitor": monitor.status},
                status_code=404,
            )
        return JSONResponse({"detail": error.detail}, status_code=error.status_code, headers=getattr(error, "headers", None))

    def require_incident(incident_id: int) -> dict:
        row = get_incident(settings.database_path, incident_id)
        if not row:
            raise HTTPException(status_code=404, detail="Incident not found")
        return row

    # Plain `def` handlers: FastAPI runs them in a thread pool. They used to be
    # `async def` while doing blocking SQLite and Telegram calls, which froze
    # the whole server for up to 8 seconds per alert.

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        rows = list_incidents(settings.database_path, limit=settings.max_incidents_on_dashboard)
        hourly = events_by_hour(settings.database_path, 24)
        return page(
            request,
            "dashboard.html",
            rows=rows,
            stats=dashboard_stats(settings.database_path),
            events=recent_events(settings.database_path, 12),
            hourly=hourly,
            hourly_peak=max([bucket["incidents"] + bucket["recoveries"] for bucket in hourly] + [1]),
            lines_24h=sum(bucket["incidents"] + bucket["recoveries"] for bucket in hourly),
        )

    @app.get("/incidents", response_class=HTMLResponse)
    def incidents_page(
        request: Request,
        status: str | None = Query(default=None),
        severity: str | None = Query(default=None),
        q: str | None = Query(default=None, max_length=200),
    ):
        status = _choice(status, STATUSES)
        severity = _choice(severity, SEVERITIES)
        rows = list_incidents(settings.database_path, status=status, severity=severity, query=q or None, limit=500)
        return page(
            request,
            "incidents.html",
            rows=rows,
            status=status or "",
            severity=severity or "",
            q=q or "",
            statuses=STATUSES,
            severities=SEVERITIES,
        )

    @app.get("/incidents/{incident_id}", response_class=HTMLResponse)
    def incident_detail(request: Request, incident_id: int):
        row = require_incident(incident_id)
        strip = views.occurrence_strip(row["events"], row["first_seen"], row["last_seen"])
        return page(request, "detail.html", row=row, strip=strip, strip_peak=max(strip + [1]))

    @app.post("/incidents/{incident_id}/acknowledge")
    def acknowledge_from_ui(incident_id: int):
        require_incident(incident_id)
        acknowledge_incident(settings.database_path, incident_id)
        return RedirectResponse(f"/incidents/{incident_id}", status_code=303)

    @app.post("/incidents/{incident_id}/resolve")
    def resolve_from_ui(incident_id: int):
        require_incident(incident_id)
        resolve_incident(settings.database_path, incident_id)
        return RedirectResponse(f"/incidents/{incident_id}", status_code=303)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        return page(request, "settings.html", settings=settings, telegram_ready=telegram.enabled)

    @app.post("/api/ingest")
    def api_ingest(payload: IngestRequest):
        try:
            result = engine.ingest_line(payload.source, payload.line, created_at=payload.created_at)
        except InvalidTimestamp as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        return {"matched": result is not None, "result": result}

    @app.get("/api/incidents")
    def api_incidents(
        status: Status | None = None,
        severity: Severity | None = None,
        q: str | None = Query(default=None, max_length=200),
        limit: int = Query(default=200, ge=1, le=10000),
    ):
        return {
            "items": list_incidents(settings.database_path, status=status, severity=severity, query=q, limit=limit),
            "stats": dashboard_stats(settings.database_path),
        }

    @app.get("/api/incidents/{incident_id}")
    def api_incident(incident_id: int):
        return require_incident(incident_id)

    @app.post("/api/incidents/{incident_id}/acknowledge")
    def api_acknowledge(incident_id: int):
        require_incident(incident_id)
        return {"changed": acknowledge_incident(settings.database_path, incident_id)}

    @app.post("/api/incidents/{incident_id}/resolve")
    def api_resolve(incident_id: int):
        require_incident(incident_id)
        return {"changed": resolve_incident(settings.database_path, incident_id)}

    @app.get("/api/stats")
    def api_stats():
        return {**dashboard_stats(settings.database_path), "hourly": events_by_hour(settings.database_path, 24)}

    @app.get("/exports/incidents.csv")
    def export_csv():
        rows = list_incidents(settings.database_path, limit=10000)
        return Response(
            incidents_to_csv(rows),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=logpulse_incidents.csv"},
        )

    @app.get("/exports/incidents.xlsx")
    def export_xlsx():
        rows = list_incidents(settings.database_path, limit=10000)
        return Response(
            incidents_to_xlsx(rows),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=logpulse_incidents.xlsx"},
        )

    @app.get("/health")
    def health():
        # Used to answer "ok" no matter what. Now it checks the database and
        # reports what the file monitor last saw.
        try:
            with connect(settings.database_path) as conn:
                conn.execute("SELECT 1")
            database = "ok"
        except Exception:
            log.exception("Health check: database unavailable")
            database = "unavailable"
        body = {
            "status": "ok" if database == "ok" and not monitor.status.last_error else "degraded",
            "database": database,
            "monitored_files": len(settings.monitored_files),
            "files": monitor.status.files,
            "last_scan_at": monitor.status.last_scan_at,
            "last_error": monitor.status.last_error,
            "telegram_enabled": telegram.enabled,
        }
        return JSONResponse(body, status_code=200 if database == "ok" else 503)

    return app


app = create_app()
