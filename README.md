<div align="center">

# LogPulse Sentinel

**Point it at your log files. It turns a thousand repeated error lines into a handful of incidents, tells you once, and notices when things recover.**

[![tests](https://github.com/artyom129/logpulse-sentinel/actions/workflows/tests.yml/badge.svg)](https://github.com/artyom129/logpulse-sentinel/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.116-009688?logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&logoColor=white)
![pytest](https://img.shields.io/badge/pytest-34%20tests-0A9EDC?logo=pytest&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-lightgrey)

**🌐 Language:** **English** · [Русский](README.ru.md) · [Қазақша](README.kk.md)

![Overview](docs/screenshots/overview.png)

</div>

---

## 📌 Why I built it

When a database goes down, the log does not say so once. It says it four hundred times, and the line that matters, the one where the pool comes back, is buried somewhere after them. Paid monitoring platforms solve this, but a small team with one server and a log file should not need one.

LogPulse runs next to your app, reads the files you already have and keeps a short, honest list of what is broken right now.

```text
1,240 repeated log lines
            ↓
3 grouped incidents
            ↓
1 alert per incident
            ↓
recovery detected, time to recover recorded
```

## 🔄 What I changed in this version

I went back through the service with one question: would I trust this at 3 a.m.? In several places the answer was no.

| Area | What I found | What I did |
| --- | --- | --- |
| Grouping | `timeout after 1500ms` and `after 1832ms` became two incidents, because numbers glued to units slipped past the normaliser | Every digit run, UUID and hex ID is stripped before fingerprinting. On the demo day the old code opened 68 incidents from 114 lines; now it opens 6 |
| Restarts | Read positions lived in memory. After a restart the whole log was replayed and counts doubled | Offsets are stored in SQLite per file, with the file's identity, so a restart resumes where it stopped |
| Half-written lines | A line the app was still writing was read as two broken lines | Only complete lines are processed. The tail waits for its newline |
| Background loop | One exception ended the monitor task. Monitoring stopped and nothing said so | Errors are logged, the loop keeps going, and `/health` and the sidebar show the last scan and the last error |
| Alert noise | `dedupe_window_seconds` was in the config and in the docs, but no code ever read it | Repeat alerts fire at most once per window, and never for an acknowledged incident |
| Server | Every handler was `async` but did blocking SQLite and Telegram calls, freezing the server for up to 8 seconds per alert | Handlers run in the thread pool. A lock stops the file monitor and the API from creating the same incident twice |
| Timeline | Lines that arrived out of order (a backfill, a webhook retry) left `first_seen` wrong | The incident window only widens: earliest first seen, latest last seen |
| Exports | A log line starting with `=` became a live Excel formula | CSV and Excel write log text as text |
| Docker | `run.py` listened on 127.0.0.1, so the published container port led nowhere | `HOST` and `PORT` come from the environment, the image sets `0.0.0.0` and has a health check |
| Interface | A generic blue SaaS dashboard | A night-shift console, described below |

### 🎨 Design

The interface is built like a console you leave open on a second screen. Graphite surfaces, one blue accent, and red, amber and green only when they mean severity or status.

The overview leads with the product's promise in numbers: how many error lines were folded into how many incidents. Next to it is the last 24 hours as a pulse, one bar per hour, errors in red and recoveries in green. Each incident page has its own heartbeat strip and the first matched line in a terminal. The dot in the sidebar beats only while the monitor is actually reading files; when a read fails it turns red.

| Incident | All incidents |
| --- | --- |
| ![Incident](docs/screenshots/incident.png) | ![Incidents](docs/screenshots/incidents.png) |

![Overview, light theme](docs/screenshots/overview-light.png)

## ✨ What it does

| Area | Details |
| --- | --- |
| Watching | Several files at once, survives truncation and rotation, resumes after restart |
| Detection | Regex rules in `config.toml`, each with an optional recovery pattern |
| Grouping | Stable fingerprints: rule, file name and the shape of the message |
| Lifecycle | Open, acknowledged, recovered on its own, or resolved by hand |
| Numbers | Repeat count, first and last seen, time to recover, mean time to recovery |
| Alerts | Telegram on a new incident and on recovery; `/status`, `/open`, `/today` commands |
| Privacy | Emails, IPv4 addresses, tokens, passwords and bearer headers are hidden before anything is stored |
| API | `POST /api/ingest` for webhooks and other tools, plus JSON for incidents and stats |
| Reports | CSV and a formatted Excel workbook with a summary sheet |

## 🔄 How a line becomes an incident

```mermaid
flowchart LR
    F[Log file] -->|complete lines only| M[Monitor]
    W[Webhook] -->|POST /api/ingest| E
    M --> E[Engine]
    E --> R[Redact secrets]
    R --> D{Rule matched?}
    D -->|recovery pattern| C[Close open incidents<br/>for this rule and file]
    D -->|error pattern| G[Fingerprint<br/>new or repeat]
    G --> S[(SQLite)]
    C --> S
    G -->|new, or repeat outside the window| T[Telegram]
    C --> T
```

## 🚀 Quick start

Python 3.11 or newer.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python seed_demo.py      # a believable day of incidents
python run.py
```

Open http://127.0.0.1:8000 for the dashboard and http://127.0.0.1:8000/docs for the API.

To watch it react live, run `python scripts/generate_demo_log.py` in a second terminal. It appends lines to `sample_logs/application.log`.

### Docker

```bash
docker compose up --build
```

The database lives in `./data`, your rules in `./config.toml`.

### Telegram

Set `enabled = true` under `[telegram]` in `config.toml`, then export:

```bash
LOGPULSE_TELEGRAM_TOKEN=123456:ABC...
LOGPULSE_TELEGRAM_CHAT_ID=123456789
```

Commands sent while the service was down are skipped, so it never answers a burst of old `/status` messages on start.

## ⚙️ Configuration

| Setting | Meaning | Default |
| --- | --- | --- |
| `monitor.files` | Log files to watch | `sample_logs/application.log` |
| `monitor.scan_interval_seconds` | How often files are checked | `1.0` |
| `monitor.repeat_alert_every` | Repeat alert after this many lines | `25` |
| `monitor.dedupe_window_seconds` | And not more often than this | `300` |
| `monitor.start_at_end` | A new file starts at its end, skipping old lines | `true` |
| `privacy.*` | What gets hidden before storage | all on |
| `[[rules]]` | `id`, `title`, `severity` (critical, high, medium, low), `service`, `pattern`, `recovery_pattern` | five sample rules |

A typo in a severity, a duplicate rule id or a broken regex stops the service at start with a clear message, instead of failing quietly later.

## 🧪 Tests

```bash
pytest -q
```

34 tests: grouping with numbers, UUIDs and hex IDs, out-of-order lines, the alert window, acknowledged silence, a failing notifier, recovery on every incident, MTTR, search with `%`, half-written lines, restart without replay, one broken file among good ones, the API and HTML errors, health, formula-safe exports, config validation and Telegram backlog handling.

<details>
<summary>🐛 Problems found and fixed in this version</summary>

<br>

- **The same failure split into many incidents.** `\b\d+\b` did not match `1500ms` or `retry3`, so the fingerprint changed on every line. UUIDs were also broken apart before they could be recognised.
- **Restarts replayed the log.** Offsets were kept in memory only; with `start_at_end = false` every restart re-counted the whole file.
- **Half-written lines.** The monitor read up to the end of the file, so a line still being written was processed as two lines.
- **Monitoring could stop for good.** An exception inside the background loop ended the task without a trace.
- **`dedupe_window_seconds` did nothing.** It was configured and documented, but unused.
- **Blocking calls in async handlers.** SQLite queries and an 8-second Telegram timeout ran on the event loop.
- **Duplicate incidents under load.** The monitor thread and an API request could both miss the open incident and create one each.
- **Connections never closed.** `with sqlite3.connect()` commits but does not close; on Windows the open handles kept the database file locked.
- **Wrong timeline for late lines.** `first_seen` and `last_seen` took whatever line arrived first or last.
- **A recovery appeared on one incident only.** When it closed several, the others had no recovery in their timeline.
- **MTTR counted manual resolves.** A button click is not a recovery time; it now counts automatic recoveries only.
- **A bad `created_at` returned 500.** It now returns 422 with the reason. A time without a zone is read as UTC instead of the server's local time.
- **Excel formula injection.** `xlsxwriter.write()` turns a string starting with `=` into a formula.
- **`%` in search matched everything.** It is now a literal character.
- **The Docker container was unreachable**, `/health` always said ok, Telegram answered stale commands on start and ignored `/status@YourBot` in groups, and the settings page printed the chat id where it meant to say "configured".

</details>

## 📂 Project layout

```text
app/
├── main.py        # routes, background loops, health
├── engine.py      # detection → fingerprint → incident lifecycle, alert window
├── monitor.py     # file tailing: complete lines, offsets, rotation
├── database.py    # SQLite schema, migrations, queries, hourly stats
├── detector.py    # rules and redaction
├── exporter.py    # CSV and Excel, formula-safe
├── telegram.py    # alerts and commands
├── views.py       # formatting and the incident strip for templates
├── templates/  static/
config.toml        # rules, files, privacy, Telegram
seed_demo.py       # a day of demo incidents
tests/             # pytest
```

## ⚠️ Limits

- One process, one SQLite file. It is built for a server or a small team, not a cluster.
- The dashboard has no login. Keep it on localhost or behind a VPN or reverse proxy with auth.
- Rules are regular expressions. They are fast and predictable, and they only find what you describe.

---

<div align="center">

*Built and maintained by [Koncha Artyom](https://github.com/artyom129). MIT license.*

</div>
