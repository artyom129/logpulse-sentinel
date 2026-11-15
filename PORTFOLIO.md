# LogPulse Sentinel

A local service that watches log files, folds repeated errors into incidents, alerts once and records when things recover.

## Problem

One outage writes the same error hundreds of times. The recovery line that matters gets buried, and small teams without a paid monitoring platform find out late.

## What I built

- File tailing that reads only complete lines, survives rotation and truncation, and resumes after a restart from offsets stored in SQLite
- Stable fingerprints (rule, file, message shape with numbers, UUIDs and hex IDs removed) that group repeats into one incident
- An incident lifecycle: open, acknowledged, recovered automatically, resolved by hand, with time to recover and MTTR
- Alerting with a real dedupe window, silence for acknowledged incidents and Telegram commands
- Privacy redaction before storage, formula-safe CSV and Excel exports, a REST ingest endpoint
- A dashboard built as a night-shift console: lines-to-incidents figure, 24-hour pulse, per-incident frequency strip, live monitor status

## Engineering highlights

Thread-safe ingestion shared by the file monitor and the API, blocking work moved off the event loop, a background loop that survives errors and reports them through `/health`, schema migrations for older databases, 34 pytest tests and CI on Python 3.11 and 3.12.

## Stack

Python, FastAPI, SQLite (WAL), Jinja2, XlsxWriter, Telegram Bot API, pytest, Docker, GitHub Actions.

## Author

Koncha Artyom. Personal project, no client data.
