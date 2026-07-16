import json
import tempfile
import unittest
from pathlib import Path

from observability import LocalTracer


def load_events(tracer: LocalTracer) -> list[dict]:
    tracer.flush()
    if not tracer.path.exists():
        return []
    return [json.loads(line) for line in tracer.path.read_text(encoding="utf-8").splitlines()]


class LocalTracerTests(unittest.TestCase):
    def test_span_parentage_sequence_and_duration_are_stable(self):
        with tempfile.TemporaryDirectory() as root:
            tracer = LocalTracer(root, "session-1")
            with tracer.span("query") as query:
                with tracer.span("model.request") as model:
                    model.add_attributes(input_tokens=3)
            events = load_events(tracer)

            self.assertEqual([event["sequence"] for event in events], [1, 2, 3, 4])
            self.assertEqual(events[1]["parent_span_id"], query.span_id)
            self.assertEqual(events[1]["span_id"], model.span_id)
            self.assertEqual(events[2]["span_id"], model.span_id)
            self.assertGreaterEqual(events[2]["duration_ms"], 0)
            tracer.close()

    def test_secrets_are_redacted_recursively_and_in_free_text(self):
        with tempfile.TemporaryDirectory() as root:
            tracer = LocalTracer(root, "session-1")
            tracer.emit("safe", {
                "api_key": "sk-secretvalue123",
                "deepseek_api_key": "nested-credential",
                "nested": {"authorization": "Bearer abcdefghijklmnop"},
                "message": "request failed for sk-anothersecret999",
            })
            raw = tracer.path.read_text(encoding="utf-8")

            self.assertNotIn("secretvalue", raw)
            self.assertNotIn("abcdefghijklmnop", raw)
            self.assertNotIn("anothersecret", raw)
            self.assertNotIn("nested-credential", raw)
            self.assertIn("<REDACTED>", raw)
            tracer.close()

    def test_level_filter_and_error_summary(self):
        with tempfile.TemporaryDirectory() as root:
            tracer = LocalTracer(root, "session-1", min_level="warning")
            tracer.emit("debug.event", level="debug")
            with tracer.span("model.request") as span:
                span.fail("empty stream")

            events = load_events(tracer)
            self.assertEqual([event["kind"] for event in events], ["span_end"])
            summary = tracer.diagnostic_summary()
            self.assertEqual(summary["error_count"], 1)
            self.assertEqual(summary["last_error_event"], "model.request")
            tracer.close()

    def test_writer_failure_never_escapes_into_business_logic(self):
        with tempfile.TemporaryDirectory() as root:
            tracer = LocalTracer(root, "session-1")
            tracer.path = Path(root)  # Opening a directory as a file must fail.

            tracer.emit("query")

            self.assertIsNotNone(tracer.diagnostic_summary()["write_error"])
            self.assertFalse(tracer.enabled)
