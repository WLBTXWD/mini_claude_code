"""Run a minimal streaming API smoke test for both supported DeepSeek models."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cli.config import ConfigError, SUPPORTED_MODELS, load_app_config
from llm.client import LLMClient


async def smoke_model(client: LLMClient, model: str) -> tuple[int, int]:
    client.model = model
    final_event = None
    async for event in client.chat_completion_stream(
        messages=[{
            "role": "user",
            "content": "Reply with exactly: OK",
        }],
        system_prompt="You are a connectivity test. Follow the user instruction exactly.",
        # Reasoning models may spend part of this budget before emitting text.
        max_tokens=512,
        temperature=0.0,
    ):
        if event.get("type") == "final":
            final_event = event

    if final_event is None:
        raise RuntimeError(f"{model} stream ended without a final event")
    usage = final_event.get("usage", {})
    if not str(final_event.get("content", "")).strip():
        raise RuntimeError(
            f"empty content (stop_reason={final_event.get('stop_reason')}, "
            f"thinking_chars={len(str(final_event.get('thinking', '')))}, "
            f"output_tokens={usage.get('output_tokens', 0)})"
        )
    return int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))


async def run() -> int:
    try:
        config = load_app_config(cwd=str(PROJECT_ROOT))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    client = LLMClient(
        api_key=config.api_key,
        base_url=config.base_url,
        model=config.model,
        verify_ssl=config.verify_ssl,
    )
    try:
        failures = 0
        for model in SUPPORTED_MODELS:
            try:
                input_tokens, output_tokens = await smoke_model(client, model)
            except Exception as exc:
                failures += 1
                print(f"{model}: FAILED ({type(exc).__name__}: {str(exc)[:300]})")
            else:
                print(
                    f"{model}: OK "
                    f"({input_tokens} input tokens, {output_tokens} output tokens)"
                )
    finally:
        await client.aclose()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
