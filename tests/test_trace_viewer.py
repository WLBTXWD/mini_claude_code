import json
import tempfile
import unittest
import webbrowser
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import main as main_module
from cli.commands import _resolve_trace_target, handle_command
from core.runtime import RuntimeCommandError
from observability import TraceReadError, build_trace_viewer, load_trace


def trace_event(
    sequence: int,
    event: str,
    kind: str,
    span_id: str,
    *,
    trace_id: str = "trace-a",
    parent_span_id: str | None = None,
    milliseconds: int | None = None,
    attributes: dict | None = None,
    duration_ms: float | None = None,
    status: str | None = None,
) -> dict:
    offset = sequence if milliseconds is None else milliseconds
    row = {
        "timestamp": f"2026-07-16T09:00:00.{offset:06d}+00:00",
        "sequence": sequence,
        "level": "error" if status == "error" else "info",
        "event": event,
        "kind": kind,
        "session_id": "session-1",
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "attributes": attributes or {},
    }
    if duration_ms is not None:
        row["duration_ms"] = duration_ms
    if status is not None:
        row["status"] = status
    return row


def write_jsonl(path: Path, rows: list[dict | str]) -> None:
    path.write_text(
        "\n".join(
            row if isinstance(row, str) else json.dumps(row, ensure_ascii=False)
            for row in rows
        ) + "\n",
        encoding="utf-8",
    )


def complete_trace_rows(trace_id: str = "trace-a") -> list[dict]:
    return [
        trace_event(1, "query", "span_start", "query-1", trace_id=trace_id),
        trace_event(
            2,
            "model.request",
            "span_start",
            "model-1",
            trace_id=trace_id,
            parent_span_id="query-1",
        ),
        trace_event(
            3,
            "model.request",
            "span_end",
            "model-1",
            trace_id=trace_id,
            parent_span_id="query-1",
            duration_ms=2.0,
            status="ok",
            attributes={"input_tokens": 5},
        ),
        trace_event(
            4,
            "query",
            "span_end",
            "query-1",
            trace_id=trace_id,
            duration_ms=4.0,
            status="ok",
        ),
    ]


class TraceReaderTests(unittest.TestCase):
    def test_pairs_spans_and_builds_query_summary(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "trace.jsonl")
            write_jsonl(path, complete_trace_rows())

            data = load_trace(path).to_view_data()

            self.assertEqual(len(data["runs"]), 1)
            run = data["runs"][0]
            self.assertEqual(run["stats"]["query_count"], 1)
            self.assertEqual(run["stats"]["model_count"], 1)
            self.assertEqual(run["stats"]["issue_count"], 0)
            self.assertEqual(run["queries"][0]["spans"][0]["duration_ms"], 2.0)

    def test_groups_sequence_restarts_by_trace_id(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "trace.jsonl")
            write_jsonl(path, complete_trace_rows("trace-a") + complete_trace_rows("trace-b"))

            document = load_trace(path)

            self.assertEqual([run.trace_id for run in document.runs], ["trace-a", "trace-b"])
            self.assertTrue(all(len(run.spans) == 2 for run in document.runs))

    def test_skips_bad_rows_and_preserves_incomplete_spans(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "trace.jsonl")
            rows: list[dict | str] = [
                "{not-json}",
                {"event": "missing kind"},
                trace_event(1, "query", "span_start", "query-1"),
                trace_event(
                    2,
                    "tool",
                    "span_start",
                    "tool-open",
                    parent_span_id="query-1",
                ),
                trace_event(
                    3,
                    "tool",
                    "span_end",
                    "tool-end-only",
                    parent_span_id="query-1",
                    duration_ms=1,
                    status="ok",
                ),
                trace_event(4, "query", "span_end", "query-1", duration_ms=4, status="ok"),
            ]
            rows[3]["timestamp"] = "invalid"  # type: ignore[index]
            write_jsonl(path, rows)

            document = load_trace(path)
            tool_spans = [span for span in document.runs[0].spans if span.event == "tool"]

            self.assertEqual(document.malformed_lines, [1])
            self.assertEqual(document.invalid_event_lines, [2])
            self.assertEqual(document.invalid_timestamp_lines, [4])
            self.assertEqual(len(tool_spans), 2)
            self.assertTrue(all(span.incomplete for span in tool_spans))

    def test_rejects_empty_wrong_extension_and_oversized_files(self):
        with tempfile.TemporaryDirectory() as root:
            empty = Path(root, "empty.jsonl")
            empty.write_text("", encoding="utf-8")
            wrong = Path(root, "trace.txt")
            wrong.write_text("{}", encoding="utf-8")
            large = Path(root, "large.jsonl")
            large.write_text("12345", encoding="utf-8")

            with self.assertRaisesRegex(TraceReadError, "no valid events"):
                load_trace(empty)
            with self.assertRaisesRegex(TraceReadError, ".jsonl"):
                load_trace(wrong)
            with mock.patch("observability.trace_reader.MAX_TRACE_BYTES", 4):
                with self.assertRaisesRegex(TraceReadError, "too large"):
                    load_trace(large)


class TraceViewerTests(unittest.TestCase):
    def test_builds_offline_html_and_escapes_embedded_data(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "trace.jsonl")
            rows = complete_trace_rows()
            rows[2]["attributes"] = {"message": "</script><script>alert(1)</script>"}
            write_jsonl(path, rows)
            output = Path(root, "viewer.html")

            generated = build_trace_viewer(path, output)
            html = generated.read_text(encoding="utf-8")

            self.assertEqual(generated, output.resolve())
            self.assertIn("Mini Claude Code Trace Viewer", html)
            self.assertIn("timeline-panel", html)
            self.assertIn("events-panel", html)
            self.assertNotIn("</script><script>alert(1)</script>", html)
            self.assertIn("\\u003c/script\\u003e", html)
            self.assertNotIn("https://", html)
            self.assertNotIn("http://", html)

    def test_default_output_is_outside_project_and_browser_receives_file_uri(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "trace.jsonl")
            write_jsonl(path, complete_trace_rows())
            with mock.patch("observability.trace_viewer.webbrowser.open") as browser_open:
                from observability.trace_viewer import open_trace_viewer

                output = open_trace_viewer(path)

            self.assertTrue(output.is_file())
            self.assertNotEqual(output.parent, path.parent)
            browser_open.assert_called_once()
            self.assertTrue(browser_open.call_args.args[0].startswith("file:"))

    def test_browser_failure_keeps_generated_snapshot(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "trace.jsonl")
            write_jsonl(path, complete_trace_rows())
            with mock.patch(
                "observability.trace_viewer.webbrowser.open",
                side_effect=webbrowser.Error("no browser registered"),
            ):
                from observability.trace_viewer import open_trace_viewer

                output = open_trace_viewer(path)

            self.assertTrue(output.is_file())


class TraceCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_slash_trace_flushes_current_file_and_opens_viewer(self):
        with tempfile.TemporaryDirectory() as root:
            trace_path = Path(root, ".traces", "current-session.jsonl")
            tracer = SimpleNamespace(
                path=trace_path,
                flush=mock.Mock(),
            )
            runtime = SimpleNamespace(
                tracer=tracer,
                session=SimpleNamespace(project_root=root, cwd=root),
            )
            output = Path(root, "viewer.html")

            with mock.patch("cli.commands.open_trace_viewer", return_value=output) as opener:
                result = await handle_command("/trace", runtime)

            self.assertIsNone(result)
            tracer.flush.assert_called_once_with()
            opener.assert_called_once_with(trace_path.resolve())

    async def test_trace_target_supports_prefix_and_quoted_path(self):
        with tempfile.TemporaryDirectory() as root:
            trace_dir = Path(root, ".traces")
            trace_dir.mkdir()
            first = Path(trace_dir, "abcdef-session.jsonl")
            first.touch()
            runtime = SimpleNamespace(
                tracer=SimpleNamespace(path=first),
                session=SimpleNamespace(project_root=root, cwd=root),
            )

            self.assertEqual(_resolve_trace_target("abcdef", runtime), first.resolve())
            self.assertEqual(
                _resolve_trace_target(f'"{first}"', runtime),
                first.resolve(),
            )

            Path(trace_dir, "abc-other.jsonl").touch()
            with self.assertRaisesRegex(RuntimeCommandError, "ambiguous"):
                _resolve_trace_target("abc", runtime)

    def test_main_trace_command_does_not_load_chat_config(self):
        output = Path(tempfile.gettempdir(), "viewer.html")
        with (
            mock.patch("main.open_trace_viewer", return_value=output) as opener,
            mock.patch("main.load_app_config") as config_loader,
        ):
            result = main_module.main(["trace", "trace.jsonl"])

        self.assertEqual(result, 0)
        opener.assert_called_once_with("trace.jsonl")
        config_loader.assert_not_called()


if __name__ == "__main__":
    unittest.main()
