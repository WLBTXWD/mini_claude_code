"""Mini Claude Code CLI entry point."""
from __future__ import annotations

import asyncio
import sys

from cli.config import ConfigError, load_app_config
from cli.repl import repl_loop
from core.runtime import AppRuntime


async def _run_app() -> None:
    config = load_app_config()
    runtime = AppRuntime.create(config)
    try:
        await repl_loop(runtime)
    finally:
        await runtime.aclose()


def main() -> int:
    try:
        asyncio.run(_run_app())
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted. Goodbye!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
