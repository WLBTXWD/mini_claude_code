"""Small, runtime-owned JSONL tracer with explicit span handles."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, TextIO

from .redaction import redact_value


TRACE_LEVELS = ("debug", "info", "warning", "error")
_LEVEL_ORDER = {name: index for index, name in enumerate(TRACE_LEVELS)}


class LocalTracer:
    """Own one session trace file and the active span context.

    The tracer belongs to AppRuntime, not a module singleton. ContextVar keeps
    parentage correct when asyncio tasks inherit a query span and then execute
    tools concurrently.
    """

    def __init__(
        self,
        project_root: str,
        session_id: str,
        *,
        enabled: bool = True,
        min_level: str = "info",
    ) -> None:
        if min_level not in TRACE_LEVELS:
            raise ValueError(f"invalid trace level: {min_level}")
        safe_session_id = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)
        self.session_id = session_id
        self.enabled = enabled
        self.min_level = min_level
        self.trace_id = uuid.uuid4().hex
        self.path = Path(project_root, ".traces", f"{safe_session_id}.jsonl")
        self._active_span: ContextVar[TraceSpan | None] = ContextVar(
            f"mini_trace_span_{self.trace_id}", default=None
        )
        self._sequence = 0
        self._handle: TextIO | None = None
        self._closed = False
        self._lock = threading.Lock()
        self._event_counts: dict[str, int] = {}
        self._error_count = 0
        self._last_error_event: str | None = None
        self._write_error: str | None = None

    def span(
        self,
        name: str,
        attributes: dict[str, Any] | None = None,
        *,
        level: str = "info",
    ) -> "TraceSpan":
        """Create an explicit span whose end can never target a sibling span."""
        parent = self._active_span.get()
        return TraceSpan(
            tracer=self,
            name=name,
            parent_span_id=parent.span_id if parent else None,
            attributes=dict(attributes or {}),
            level=level,
        )

    def emit(
        self,
        event: str,
        attributes: dict[str, Any] | None = None,
        *,
        level: str = "info",
    ) -> None:
        current = self._active_span.get()
        self._record(
            event=event,
            kind="event",
            level=level,
            span_id=current.span_id if current else None,
            parent_span_id=current.parent_span_id if current else None,
            attributes=attributes or {},
        )

    def diagnostic_summary(self) -> dict[str, Any]:
        """Return a compact in-memory summary without rereading the trace file."""
        return {
            "trace_path": str(self.path),
            "event_counts": dict(self._event_counts),
            "error_count": self._error_count,
            "last_error_event": self._last_error_event,
            "write_error": self._write_error,
        }

    def flush(self) -> None:
        if self._handle is not None:
            try:
                self._handle.flush()
            except OSError as exc:
                self._write_error = str(exc)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._handle is not None:
            try:
                self._handle.flush()
                self._handle.close()
            except OSError as exc:
                self._write_error = str(exc)
            finally:
                self._handle = None

    def _record(
        self,
        *,
        event: str,
        kind: str,
        level: str,
        span_id: str | None,
        parent_span_id: str | None,
        attributes: dict[str, Any],
        duration_ms: float | None = None,
        status: str | None = None,
    ) -> None:
        if level not in TRACE_LEVELS:
            raise ValueError(f"invalid trace level: {level}")
        if not self.enabled or self._closed or _LEVEL_ORDER[level] < _LEVEL_ORDER[self.min_level]:
            return

        # The lock keeps sequence and JSONL writes atomic if a future tool uses
        # a worker thread; asyncio tasks already execute this section serially.
        with self._lock:
            self._sequence += 1
            payload: dict[str, Any] = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "sequence": self._sequence,
                "level": level,
                "event": event,
                "kind": kind,
                "session_id": self.session_id,
                "trace_id": self.trace_id,
                "span_id": span_id,
                "parent_span_id": parent_span_id,
                "attributes": redact_value(attributes),
            }
            if duration_ms is not None:
                payload["duration_ms"] = round(duration_ms, 3)
            if status is not None:
                payload["status"] = status

            self._event_counts[event] = self._event_counts.get(event, 0) + 1
            if status == "error" or level == "error":
                self._error_count += 1
                self._last_error_event = event
            self._write(payload)

    def _write(self, payload: dict[str, Any]) -> None:
        try:
            if self._handle is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._handle = self.path.open("a", encoding="utf-8")
            self._handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
            # Flush each event so an abrupt model/tool failure remains diagnosable.
            self._handle.flush()
        except OSError as exc:
            self._write_error = str(exc)
            self.enabled = False


class TraceSpan:
    """Context-managed operation span with explicit status and attributes."""

    def __init__(
        self,
        *,
        tracer: LocalTracer,
        name: str,
        parent_span_id: str | None,
        attributes: dict[str, Any],
        level: str,
    ) -> None:
        self.tracer = tracer
        self.name = name
        self.parent_span_id = parent_span_id
        self.attributes = attributes
        self.level = level
        self.span_id = uuid.uuid4().hex[:16]
        self.status = "ok"
        self._started_at = 0.0
        self._token: Token[TraceSpan | None] | None = None
        self._closed = False

    def __enter__(self) -> "TraceSpan":
        self._started_at = time.perf_counter()
        self._token = self.tracer._active_span.set(self)
        self.tracer._record(
            event=self.name,
            kind="span_start",
            level=self.level,
            span_id=self.span_id,
            parent_span_id=self.parent_span_id,
            attributes=self.attributes,
        )
        return self

    def add_attributes(self, **attributes: Any) -> None:
        self.attributes.update(attributes)

    def fail(self, error: BaseException | str) -> None:
        self.status = "error"
        self.attributes["error_type"] = type(error).__name__ if isinstance(error, BaseException) else "Error"
        self.attributes["error_message"] = str(error)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        del exc_type, traceback
        if exc is not None:
            self.fail(exc)
        self.close()
        return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        duration_ms = (time.perf_counter() - self._started_at) * 1000
        self.tracer._record(
            event=self.name,
            kind="span_end",
            level="error" if self.status == "error" else self.level,
            span_id=self.span_id,
            parent_span_id=self.parent_span_id,
            attributes=self.attributes,
            duration_ms=duration_ms,
            status=self.status,
        )
        # Reset using the exact token created at enter time. This matters when
        # concurrent tasks inherit the same parent but open different children.
        if self._token is not None:
            self.tracer._active_span.reset(self._token)
            self._token = None
