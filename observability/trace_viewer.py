"""Generate and open a self-contained local Trace Viewer snapshot."""
from __future__ import annotations

import hashlib
import json
import tempfile
import webbrowser
from pathlib import Path

from .trace_reader import TraceDocument, TraceReadError, load_trace


_DATA_MARKER = "__MINI_TRACE_DATA__"


def build_trace_viewer(
    path: str | Path,
    output_path: str | Path | None = None,
) -> Path:
    """Render a trace as standalone HTML without changing the source file."""
    document = load_trace(path)
    destination = (
        Path(output_path).expanduser().resolve()
        if output_path is not None
        else _default_output_path(document)
    )
    destination.parent.mkdir(parents=True, exist_ok=True)

    template_path = Path(__file__).with_name("trace_viewer_template.html")
    template = template_path.read_text(encoding="utf-8")
    if template.count(_DATA_MARKER) != 1:
        raise TraceReadError("Trace Viewer template has an invalid data marker")
    # Escaping HTML-significant characters keeps a malicious attribute value
    # from terminating the JSON script block. The browser JSON parser restores
    # the original characters before the UI renders them as textContent.
    encoded = json.dumps(
        document.to_view_data(),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    encoded = (
        encoded.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    destination.write_text(template.replace(_DATA_MARKER, encoded), encoding="utf-8")
    return destination


def open_trace_viewer(path: str | Path) -> Path:
    """Build a local snapshot and ask the operating system to open it."""
    output = build_trace_viewer(path)
    # webbrowser.open() may return False even when a platform handler accepts
    # the request. The generated path is therefore always the source of truth.
    try:
        webbrowser.open(output.as_uri(), new=2)
    except (OSError, webbrowser.Error):
        pass
    return output


def _default_output_path(document: TraceDocument) -> Path:
    source_key = hashlib.sha256(str(document.source_path).encode("utf-8")).hexdigest()[:10]
    safe_stem = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in document.source_path.stem
    )
    return Path(
        tempfile.gettempdir(),
        "mini_claude_code_trace_viewer",
        f"{safe_stem}-{source_key}.html",
    )


__all__ = [
    "TraceReadError",
    "build_trace_viewer",
    "load_trace",
    "open_trace_viewer",
]
