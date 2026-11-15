from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from .database import load_offset, save_offset, utc_now
from .engine import IncidentEngine

log = logging.getLogger(__name__)

# A line longer than this without a newline is processed anyway, so one
# runaway write cannot stall the file forever.
MAX_PENDING_BYTES = 1_000_000


@dataclass
class FileState:
    offset: int
    identity: tuple[int, int] | None


@dataclass
class MonitorStatus:
    last_scan_at: str | None = None
    last_error: str | None = None
    lines_processed: int = 0
    files: dict[str, str] = field(default_factory=dict)


class LogMonitor:
    def __init__(self, engine: IncidentEngine):
        self.engine = engine
        self.settings = engine.settings
        self.db_path = engine.db_path
        self.states: dict[Path, FileState] = {}
        self.status = MonitorStatus()

    @staticmethod
    def _identity(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
            return int(stat.st_dev), int(stat.st_ino)
        except OSError:
            return None

    def _starting_state(self, path: Path, identity: tuple[int, int] | None, size: int) -> FileState:
        # Resume where the previous run stopped, if it is still the same file.
        saved = load_offset(self.db_path, str(path))
        if saved and identity and (saved["device"], saved["inode"]) == identity and saved["offset"] <= size:
            return FileState(int(saved["offset"]), identity)
        return FileState(size if self.settings.start_at_end else 0, identity)

    def tick_file(self, path: Path) -> int:
        if not path.is_file():
            self.status.files[str(path)] = "missing"
            return 0

        identity = self._identity(path)
        size = path.stat().st_size
        state = self.states.get(path)

        if state is None:
            state = self._starting_state(path, identity, size)
            self.states[path] = state
        elif state.identity != identity or size < state.offset:
            # Rotated or truncated: start the new file from the top.
            state.offset = 0
            state.identity = identity

        if size == state.offset:
            self.status.files[str(path)] = "ok"
            return 0

        with path.open("rb") as handle:
            handle.seek(state.offset)
            chunk = handle.read(size - state.offset)

        # Only complete lines are processed. A line the writer is still in the
        # middle of stays for the next tick instead of being split in two.
        end = chunk.rfind(b"\n") + 1
        if end == 0 and len(chunk) >= MAX_PENDING_BYTES:
            end = len(chunk)
        complete = chunk[:end]

        processed = 0
        for raw in complete.splitlines():
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                self.engine.ingest_line(str(path), line)
                processed += 1

        state.offset += len(complete)
        save_offset(
            self.db_path,
            str(path),
            device=identity[0] if identity else None,
            inode=identity[1] if identity else None,
            offset=state.offset,
        )
        self.status.files[str(path)] = "ok"
        return processed

    def tick(self) -> int:
        total = 0
        errors: list[str] = []
        for path in self.settings.monitored_files:
            try:
                total += self.tick_file(path)
            except Exception as error:  # one bad file must not stop the others
                log.exception("Failed to read %s", path)
                self.status.files[str(path)] = "error"
                errors.append(f"{path.name}: {error}")
        self.status.last_scan_at = utc_now()
        self.status.last_error = "; ".join(errors) or None
        self.status.lines_processed += total
        return total
