"""Bounded, opt-in JSONL flight recorder; disk I/O runs outside the HA loop."""

from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from threading import Lock
from uuid import uuid4

from .version import VERSION

_LOGGER = logging.getLogger(__name__)
ATTRIBUTES = (
    "unit_of_measurement", "temperature", "current_temperature", "hvac_action",
    "hvac_modes", "min_temp", "max_temp", "target_temp_step", "percentage", "percentage_step",
    "brightness", "supported_features", "supported_color_modes", "humidity",
)


def state_snapshot(state):
    """Only collect control-related attributes, never arbitrary device metadata."""
    if state is None:
        return None
    return {
        "state": state.state,
        "attributes": {k: state.attributes[k] for k in ATTRIBUTES if k in state.attributes},
        "last_updated": str(state.last_updated),
        "last_reported": str(state.last_reported),
    }


def _snapshot(value):
    """Detach HA containers and mutable telemetry before crossing threads."""
    if type(value) in (str, int, float, bool, type(None)):
        if isinstance(value, str) and len(value) >= DebugRecorder.MAX_RECORD_BYTES:
            raise ValueError("oversized string")
        return value
    if isinstance(value, Mapping):
        return {k: _snapshot(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return tuple(_snapshot(item) for item in value)
    return str(value)


class DebugRecorder:
    MAX_PENDING = 256
    MAX_RECORD_BYTES = 65536

    def __init__(self, hass, entry_id, config):
        self.hass = hass
        self.io_lock = Lock()
        self.enabled = config["debug_enabled"]
        self.max_bytes = int(config["debug_max_file_mb"]) * 1024 * 1024
        self.backups = int(config["debug_backup_count"])
        self.path = (Path(hass.config.path("apartment_comfort_debug")) / f"{entry_id}.jsonl"
                     if self.enabled else None)
        self.session = uuid4().hex
        self.sequence = 0
        self.pending = deque()
        self.task = None
        self.closed = False
        self.failed = False
        self.dropped = 0
        self.written = 0

    @property
    def status(self):
        return {"enabled": self.enabled, "failed": self.failed, "closed": self.closed,
                "written": self.written, "dropped": self.dropped,
                "pending": len(self.pending)}

    def record(self, kind, *, detached_cycle=False, **data):
        if not self.enabled or self.closed or self.failed:
            return
        self.sequence += 1
        if len(self.pending) >= self.MAX_PENDING:
            self.dropped += 1
            return
        try:
            if detached_cycle:
                # The coordinator already owns fresh snapshots of all cycle
                # fields except nested HA state attributes.
                data["devices"] = _snapshot(data["devices"])
            else:
                data = _snapshot(data)
            self.pending.append({
                "schema_version": 1, "version": VERSION, "session": self.session,
                "sequence": self.sequence, "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": kind, "dropped_total": self.dropped, "data": data,
            })
        except (TypeError, ValueError, RecursionError):
            self.dropped += 1
            return
        if self.task is None or self.task.done():
            self.task = self.hass.async_create_task(self._drain())

    async def _drain(self):
        try:
            while self.pending:
                batch = [self.pending.popleft() for _ in range(min(32, len(self.pending)))]
                written = await self.hass.async_add_executor_job(self._write, batch)
                self.written += written
                self.dropped += len(batch) - written
        except Exception:  # Recording failures must never interrupt appliance control.
            self.failed = True
            self.dropped += len(batch) + len(self.pending)
            self.pending.clear()
            _LOGGER.exception("Debug recording stopped after a write error; toggle debug to retry")

    @staticmethod
    def _encode(record):
        return (json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")

    def _write(self, batch):
        lines = []
        for record in batch:
            try:
                line = self._encode(record)
            except (TypeError, ValueError, RecursionError):
                continue
            if len(line) <= self.MAX_RECORD_BYTES:
                lines.append(line)
        if lines:
            with self.io_lock:
                self._write_locked(lines)
        return len(lines)

    def _write_locked(self, batch):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        size = self.path.stat().st_size if self.path.exists() else 0
        group = []
        for line in batch:
            if size + len(line) > self.max_bytes:
                if group:
                    with self.path.open("ab") as stream:
                        stream.writelines(group)
                    group.clear()
                for index in range(self.backups, 0, -1):
                    source = self.path if index == 1 else Path(f"{self.path}.{index - 1}")
                    if source.exists():
                        source.replace(Path(f"{self.path}.{index}"))
                size = 0
            group.append(line)
            size += len(line)
        if group:
            with self.path.open("ab") as stream:
                stream.writelines(group)

    async def async_close(self):
        self.closed = True
        if self.task is not None:
            await self.task
