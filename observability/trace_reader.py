"""Read LocalTracer JSONL files into a viewer-friendly, tolerant model."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MAX_TRACE_BYTES = 50 * 1024 * 1024
VALID_KINDS = {"event", "span_start", "span_end"}


class TraceReadError(ValueError):
    """Raised when a trace cannot be opened as a useful document."""


@dataclass(frozen=True)
class TraceEventRecord:
    """One valid JSONL row plus the source information needed for diagnosis."""

    line_number: int
    timestamp: str
    timestamp_ms: float | None
    sequence: int | None
    level: str
    event: str
    kind: str
    session_id: str
    trace_id: str
    span_id: str | None
    parent_span_id: str | None
    attributes: dict[str, Any]
    duration_ms: float | None
    status: str | None

    def to_view_data(self, query_id: str | None) -> dict[str, Any]:
        return {
            "line_number": self.line_number,
            "timestamp": self.timestamp,
            "timestamp_ms": self.timestamp_ms,
            "sequence": self.sequence,
            "level": self.level,
            "event": self.event,
            "kind": self.kind,
            "session_id": self.session_id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "attributes": self.attributes,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "query_id": query_id,
        }


@dataclass(frozen=True)
class TraceSpanRecord:
    """A paired duration span, or an explicitly marked incomplete pair."""

    span_id: str
    parent_span_id: str | None
    event: str
    level: str
    status: str
    start_ms: float | None
    end_ms: float | None
    duration_ms: float
    start_sequence: int | None
    end_sequence: int | None
    start_line: int | None
    end_line: int | None
    attributes: dict[str, Any]
    incomplete: bool

    def to_view_data(self, *, query_start_ms: float, query_id: str) -> dict[str, Any]:
        start_ms = self.start_ms if self.start_ms is not None else query_start_ms
        return {
            "key": f"{query_id}:{self.span_id}",
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "event": self.event,
            "level": self.level,
            "status": self.status,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "start_offset_ms": max(0.0, start_ms - query_start_ms),
            "duration_ms": max(0.0, self.duration_ms),
            "start_sequence": self.start_sequence,
            "end_sequence": self.end_sequence,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "attributes": self.attributes,
            "incomplete": self.incomplete,
        }


@dataclass
class TraceRun:
    """All events belonging to one trace_id within a session file."""

    trace_id: str
    session_id: str
    events: list[TraceEventRecord]
    spans: list[TraceSpanRecord] = field(default_factory=list)

    def to_view_data(self) -> dict[str, Any]:
        span_by_id = {span.span_id: span for span in self.spans}
        query_spans = [span for span in self.spans if span.event == "query"]
        query_spans.sort(key=_span_sort_key)

        query_for_span: dict[str, str | None] = {}
        query_ids = {span.span_id for span in query_spans}
        for span in self.spans:
            query_for_span[span.span_id] = _find_query_id(
                span.span_id,
                span_by_id,
                query_ids,
            )

        queries: list[dict[str, Any]] = []
        for index, query in enumerate(query_spans, start=1):
            start_ms = query.start_ms
            if start_ms is None:
                start_ms = query.end_ms or _first_valid_timestamp(self.events) or 0.0
            children = [
                span for span in self.spans
                if span.span_id != query.span_id
                and query_for_span.get(span.span_id) == query.span_id
            ]
            children.sort(key=_span_sort_key)
            queries.append({
                "id": query.span_id,
                "label": f"Query {index}",
                "timestamp": _timestamp_for_span(query, self.events),
                "duration_ms": max(query.duration_ms, 0.001),
                "status": query.status,
                "incomplete": query.incomplete,
                "attributes": query.attributes,
                "spans": [
                    span.to_view_data(
                        query_start_ms=start_ms,
                        query_id=query.span_id,
                    )
                    for span in children
                ],
            })

        # A valid trace can contain lifecycle events outside a query. Preserve
        # them in the table, but avoid inventing a fake timeline unless the run
        # has no query at all.
        if not queries and self.events:
            valid_times = [
                event.timestamp_ms for event in self.events
                if event.timestamp_ms is not None
            ]
            start_ms = min(valid_times) if valid_times else 0.0
            end_ms = max(valid_times) if valid_times else start_ms
            queries.append({
                "id": "__ungrouped__",
                "label": "Ungrouped events",
                "timestamp": self.events[0].timestamp,
                "duration_ms": max(end_ms - start_ms, 0.001),
                "status": "unknown",
                "incomplete": True,
                "attributes": {},
                "spans": [
                    span.to_view_data(
                        query_start_ms=start_ms,
                        query_id="__ungrouped__",
                    )
                    for span in sorted(self.spans, key=_span_sort_key)
                ],
            })

        event_query_ids = {
            event.span_id: query_for_span.get(event.span_id)
            for event in self.events
            if event.span_id
        }
        for query_id in query_ids:
            event_query_ids[query_id] = query_id

        model_spans = [span for span in self.spans if span.event == "model.request"]
        tool_spans = [span for span in self.spans if span.event == "tool"]
        issues = [
            span for span in self.spans
            if span.status == "error" or span.incomplete
        ]
        first_time = _first_valid_timestamp(self.events)
        return {
            "trace_id": self.trace_id,
            "session_id": self.session_id,
            "started_at": _format_timestamp_ms(first_time),
            "stats": {
                "query_count": len(query_spans),
                "model_count": len(model_spans),
                "tool_count": len(tool_spans),
                "issue_count": len(issues),
                "model_duration_ms": round(sum(span.duration_ms for span in model_spans), 3),
            },
            "queries": queries,
            "events": [
                event.to_view_data(event_query_ids.get(event.span_id))
                for event in self.events
            ],
        }


@dataclass
class TraceDocument:
    """Parsed trace file with runs and non-fatal input diagnostics."""

    source_path: Path
    runs: list[TraceRun]
    malformed_lines: list[int] = field(default_factory=list)
    invalid_event_lines: list[int] = field(default_factory=list)
    invalid_timestamp_lines: list[int] = field(default_factory=list)

    def to_view_data(self) -> dict[str, Any]:
        return {
            "source_path": str(self.source_path),
            "source_name": self.source_path.name,
            "diagnostics": {
                "malformed_lines": self.malformed_lines,
                "invalid_event_lines": self.invalid_event_lines,
                "invalid_timestamp_lines": self.invalid_timestamp_lines,
            },
            "runs": [run.to_view_data() for run in self.runs],
        }


def load_trace(path: str | Path) -> TraceDocument:
    """Parse a trace without letting one damaged JSONL row hide later events."""
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise TraceReadError(f"trace file does not exist: {source}")
    if source.suffix.lower() != ".jsonl":
        raise TraceReadError("trace file must use the .jsonl extension")
    size = source.stat().st_size
    if size > MAX_TRACE_BYTES:
        raise TraceReadError(
            f"trace file is too large ({size} bytes); maximum is {MAX_TRACE_BYTES} bytes"
        )

    malformed_lines: list[int] = []
    invalid_event_lines: list[int] = []
    invalid_timestamp_lines: list[int] = []
    events: list[TraceEventRecord] = []
    with source.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                malformed_lines.append(line_number)
                continue
            if not isinstance(raw, dict) or not _is_valid_event(raw):
                invalid_event_lines.append(line_number)
                continue
            event = _event_from_raw(raw, line_number)
            if event.timestamp_ms is None:
                invalid_timestamp_lines.append(line_number)
            events.append(event)

    if not events:
        raise TraceReadError("trace file contains no valid events")

    grouped: dict[str, list[TraceEventRecord]] = {}
    for event in events:
        grouped.setdefault(event.trace_id, []).append(event)

    runs: list[TraceRun] = []
    for trace_id, run_events in grouped.items():
        runs.append(TraceRun(
            trace_id=trace_id,
            session_id=next(
                (event.session_id for event in run_events if event.session_id),
                "unknown",
            ),
            events=run_events,
            spans=_pair_spans(run_events),
        ))
    runs.sort(key=lambda run: (
        _first_valid_timestamp(run.events) is None,
        _first_valid_timestamp(run.events) or float("inf"),
        run.events[0].line_number,
    ))
    return TraceDocument(
        source_path=source,
        runs=runs,
        malformed_lines=malformed_lines,
        invalid_event_lines=invalid_event_lines,
        invalid_timestamp_lines=invalid_timestamp_lines,
    )


def _is_valid_event(raw: dict[str, Any]) -> bool:
    return (
        isinstance(raw.get("event"), str)
        and bool(raw["event"])
        and raw.get("kind") in VALID_KINDS
    )


def _event_from_raw(raw: dict[str, Any], line_number: int) -> TraceEventRecord:
    timestamp = str(raw.get("timestamp", ""))
    attributes = raw.get("attributes", {})
    return TraceEventRecord(
        line_number=line_number,
        timestamp=timestamp,
        timestamp_ms=_parse_timestamp_ms(timestamp),
        sequence=_optional_int(raw.get("sequence")),
        level=str(raw.get("level", "info")),
        event=str(raw["event"]),
        kind=str(raw["kind"]),
        session_id=str(raw.get("session_id", "unknown")),
        trace_id=str(raw.get("trace_id", "unknown")),
        span_id=_optional_string(raw.get("span_id")),
        parent_span_id=_optional_string(raw.get("parent_span_id")),
        attributes=attributes if isinstance(attributes, dict) else {"value": attributes},
        duration_ms=_optional_float(raw.get("duration_ms")),
        status=_optional_string(raw.get("status")),
    )


def _pair_spans(events: list[TraceEventRecord]) -> list[TraceSpanRecord]:
    starts: dict[str, TraceEventRecord] = {}
    ends: dict[str, TraceEventRecord] = {}
    for event in events:
        if not event.span_id:
            continue
        if event.kind == "span_start" and event.span_id not in starts:
            starts[event.span_id] = event
        elif event.kind == "span_end" and event.span_id not in ends:
            ends[event.span_id] = event

    last_time = max(
        (event.timestamp_ms for event in events if event.timestamp_ms is not None),
        default=None,
    )
    spans: list[TraceSpanRecord] = []
    for span_id in dict.fromkeys([*starts, *ends]):
        start = starts.get(span_id)
        end = ends.get(span_id)
        start_ms = start.timestamp_ms if start else None
        end_ms = end.timestamp_ms if end else last_time
        recorded_duration = end.duration_ms if end else None
        if recorded_duration is not None:
            duration_ms = recorded_duration
        elif start_ms is not None and end_ms is not None:
            duration_ms = max(0.0, end_ms - start_ms)
        else:
            duration_ms = 0.0
        attributes: dict[str, Any] = {}
        if start:
            attributes.update(start.attributes)
        if end:
            attributes.update(end.attributes)
        source = start or end
        assert source is not None
        status = end.status if end and end.status else (
            "error" if source.level == "error" else "unknown" if not end else "ok"
        )
        spans.append(TraceSpanRecord(
            span_id=span_id,
            parent_span_id=(start.parent_span_id if start else end.parent_span_id if end else None),
            event=source.event,
            level=(end.level if end else source.level),
            status=status,
            start_ms=start_ms,
            end_ms=end_ms,
            duration_ms=duration_ms,
            start_sequence=start.sequence if start else None,
            end_sequence=end.sequence if end else None,
            start_line=start.line_number if start else None,
            end_line=end.line_number if end else None,
            attributes=attributes,
            incomplete=start is None or end is None,
        ))
    spans.sort(key=_span_sort_key)
    return spans


def _find_query_id(
    span_id: str,
    spans: dict[str, TraceSpanRecord],
    query_ids: set[str],
) -> str | None:
    current_id: str | None = span_id
    visited: set[str] = set()
    while current_id and current_id not in visited:
        if current_id in query_ids:
            return current_id
        visited.add(current_id)
        current = spans.get(current_id)
        current_id = current.parent_span_id if current else None
    return None


def _span_sort_key(span: TraceSpanRecord) -> tuple[bool, float, int]:
    return (
        span.start_ms is None,
        span.start_ms if span.start_ms is not None else float("inf"),
        span.start_line or span.end_line or 0,
    )


def _timestamp_for_span(
    span: TraceSpanRecord,
    events: list[TraceEventRecord],
) -> str:
    line_number = span.start_line or span.end_line
    if line_number is not None:
        for event in events:
            if event.line_number == line_number:
                return event.timestamp
    return ""


def _first_valid_timestamp(events: list[TraceEventRecord]) -> float | None:
    return min(
        (event.timestamp_ms for event in events if event.timestamp_ms is not None),
        default=None,
    )


def _parse_timestamp_ms(value: str) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp() * 1000


def _format_timestamp_ms(value: float | None) -> str:
    if value is None:
        return ""
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()


def _optional_string(value: Any) -> str | None:
    return str(value) if value is not None else None


def _optional_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _optional_float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
