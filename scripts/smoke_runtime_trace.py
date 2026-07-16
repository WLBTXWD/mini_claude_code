"""Run both supported models through AppRuntime and verify local trace safety."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cli.config import SUPPORTED_MODELS, load_app_config
from core.agent import AgentResult
from core.runtime import AppRuntime


async def smoke_model(model: str) -> None:
    prompt = "Reply with exactly: TRACE_OK"
    base_config = load_app_config(cwd=str(PROJECT_ROOT))
    with tempfile.TemporaryDirectory() as root:
        # Keep smoke-test history and traces outside the real project so the
        # connectivity check leaves no conversation artifacts behind.
        config = replace(
            base_config,
            model=model,
            cwd=root,
            project_root=root,
            trace_enabled=True,
            trace_level="info",
        )
        runtime = AppRuntime.create(config)
        trace_path = runtime.tracer.path
        try:
            events = [event async for event in runtime.run_turn(prompt)]
            result = next(event for event in events if isinstance(event, AgentResult))
            if result.reason != "completed" or not result.total_output.strip():
                raise RuntimeError(f"runtime did not complete: {result.reason}")
        finally:
            await runtime.aclose()

        raw = trace_path.read_text(encoding="utf-8")
        trace_events = [json.loads(line) for line in raw.splitlines()]
        names = {event["event"] for event in trace_events}
        if not {"query", "model.request"}.issubset(names):
            raise RuntimeError(f"missing required trace spans: {names}")
        if prompt in raw or config.api_key in raw:
            raise RuntimeError("trace contains sensitive request content")


async def run() -> int:
    for model in SUPPORTED_MODELS:
        await smoke_model(model)
        print(f"{model}: runtime trace OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
