import json
import logging
import math
import os
import tempfile
import threading
import uuid
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

logger = logging.getLogger(__name__)

TELEMETRY_SCHEMA_VERSION = "1.0"
MAX_REASON_CHARS = 140


def _sanitize_metric_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return round(float(value), 6)
    if isinstance(value, float):
        return round(value, 6) if math.isfinite(value) else None
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, str):
        cleaned = " ".join(value.split())
        return cleaned[:200]
    if isinstance(value, (list, tuple)):
        return [_sanitize_metric_value(v) for v in value[:10]]
    if isinstance(value, dict):
        return {
            str(k)[:64]: _sanitize_metric_value(v)
            for k, v in list(value.items())[:16]
        }
    return str(value)[:120]


def _format_ts_utc(ts_utc: Optional[datetime]) -> str:
    ref = ts_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    return ref.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _sanitize_reason(reason: str) -> str:
    cleaned = " ".join(str(reason or "").split())
    if len(cleaned) <= MAX_REASON_CHARS:
        return cleaned
    return cleaned[: MAX_REASON_CHARS - 3].rstrip() + "..."


class TelemetryEventBus:
    """
    Non-blocking, fail-safe, ring-buffered JSONL telemetry emitter for BOLT v2.1.
    Appends single-line schema-versioned (`1.0`) JSON events to `events_path` while
    enforcing a hard upper bound of `max_events` (default 500) in memory and on disk.
    Never raises into trading loops.
    """

    def __init__(
        self,
        events_path: str | Path = "data/telemetry_events.jsonl",
        max_events: int = 500,
    ) -> None:
        self._path = Path(events_path) if events_path else None
        self._max_events = max(1, int(max_events))
        self._lock = threading.Lock()
        self._buffer: Deque[str] = deque(maxlen=self._max_events)
        self._file_line_count: int = 0
        self._load_existing_fail_safe()

    @property
    def events_path(self) -> Optional[Path]:
        return self._path

    @property
    def max_events(self) -> int:
        return self._max_events

    def _load_existing_fail_safe(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            with self._path.open("r", encoding="utf-8") as fh:
                lines = [ln.strip() for ln in fh if ln.strip()]
            self._file_line_count = len(lines)
            for ln in lines[-self._max_events :]:
                self._buffer.append(ln)
        except Exception as exc:
            logger.debug("[DEBUG] TelemetryEventBus seed load skipped: %s", exc)

    def _compact_file_locked(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = "\n".join(self._buffer) + ("\n" if self._buffer else "")
        tmp_path: Optional[Path] = None
        try:
            fd, raw_tmp = tempfile.mkstemp(
                prefix=".telemetry_",
                suffix=".tmp",
                dir=str(self._path.parent),
            )
            tmp_path = Path(raw_tmp)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
            os.replace(str(tmp_path), str(self._path))
            tmp_path = None
        except Exception:
            # Fallback if a concurrent Windows reader briefly locks rename target
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
            with self._path.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
        self._file_line_count = len(self._buffer)

    def emit(
        self,
        *,
        venue: str,
        symbol: str,
        strategy: str,
        stage: str,
        outcome: str,
        direction: str = "NONE",
        reason: str = "",
        metrics: Optional[Dict[str, Any]] = None,
        ts_utc: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            event: Dict[str, Any] = {
                "schema_version": TELEMETRY_SCHEMA_VERSION,
                "event_id": f"evt-{uuid.uuid4().hex[:12]}",
                "ts_utc": _format_ts_utc(ts_utc),
                "venue": str(venue.value if isinstance(venue, Enum) else venue).upper(),
                "symbol": str(symbol or "UNKNOWN")[:64],
                "strategy": str(
                    strategy.value if isinstance(strategy, Enum) else strategy
                ).upper(),
                "stage": str(stage).upper(),
                "outcome": str(outcome).upper(),
                "direction": str(
                    direction.value if isinstance(direction, Enum) else (direction or "NONE")
                ).upper(),
                "reason": _sanitize_reason(reason),
                "metrics": (
                    {
                        str(k)[:64]: _sanitize_metric_value(v)
                        for k, v in list(metrics.items())[:20]
                    }
                    if metrics
                    else {}
                ),
            }
            line = json.dumps(event, separators=(",", ":"), ensure_ascii=True)
            with self._lock:
                self._buffer.append(line)
                if self._path is not None:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    if self._file_line_count >= self._max_events or not self._path.exists():
                        self._compact_file_locked()
                    else:
                        with self._path.open("a", encoding="utf-8", newline="\n") as fh:
                            fh.write(line + "\n")
                        self._file_line_count += 1
            return event
        except Exception as exc:
            logger.debug("[DEBUG] TelemetryEventBus emit swallowed error: %s", exc)
            return None

    def read_recent(self, limit: int = 60) -> List[Dict[str, Any]]:
        try:
            with self._lock:
                slice_lines = list(self._buffer)[-max(1, int(limit)) :]
            parsed: List[Dict[str, Any]] = []
            for ln in slice_lines:
                try:
                    parsed.append(json.loads(ln))
                except Exception:
                    continue
            return parsed
        except Exception as exc:
            logger.debug("[DEBUG] TelemetryEventBus read_recent error: %s", exc)
            return []
