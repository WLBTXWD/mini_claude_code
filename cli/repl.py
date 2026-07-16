"""Interactive terminal loop backed by one AppRuntime."""
from __future__ import annotations

from core.agent import AgentResult
from core.runtime import AppRuntime

from .commands import handle_command
from .display import display_message_history
from .renderer import TerminalRenderer


async def repl_loop(runtime: AppRuntime) -> None:
    """Run the interactive Read-Eval-Print Loop."""

    print("=" * 60)
    print("  Mini Claude Code - Python Implementation")
    print("  Inspired by Claude Code 2.1.88 architecture")
    print(f"  Model: {runtime.session.model}")
    print(f"  CWD: {runtime.session.cwd}")
    print("  Type 'exit' or 'quit' to exit, '/help' for commands")
    print("=" * 60)
    loaded_keys = runtime.prompt_manager.loaded_context_keys()
    print(f"\n[System] Loaded system context: {loaded_keys['system']}")
    print(f"[System] Loaded user context: {loaded_keys['user']}\n")

    while True:
        try:
            user_input = input("> ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nGoodbye!")
            break

        if not user_input:
            continue
        if user_input.startswith("/"):
            handled = await handle_command(user_input, runtime)
            if handled == "exit":
                break
            if handled == "resume":
                print(
                    f"\n[Switched to session {runtime.session.session_id[:8]}... "
                    f"- {len(runtime.messages)} messages]"
                )
                print("-" * 60)
                display_message_history(runtime.messages)
                print("-" * 60)
            continue
        if user_input.lower() in ("exit", "quit"):
            print("Goodbye!")
            break

        print()
        result: AgentResult | None = None
        renderer = TerminalRenderer()
        async for event in runtime.run_turn(user_input):
            if isinstance(event, dict):
                event_type = event.get("type")
                if event_type == "thinking":
                    renderer.render_thinking(event["content"])
                elif event_type == "text":
                    renderer.render_text(event["content"])
                elif event_type == "tool_execution_start":
                    for tool_call in event.get("tool_calls", []):
                        renderer.render_tool_use(
                            tool_call.get("name", "?"),
                            tool_call.get("input", {}),
                        )
                elif event_type == "tool_result":
                    message = event.get("message", {})
                    renderer.render_tool_result(str(message.get("content", "")))
                elif event_type == "compact":
                    renderer.render_compact(event["message"])
            elif isinstance(event, AgentResult):
                result = event

        renderer.close_block()
        print()
        if result:
            session = runtime.session
            print(
                f"[{result.reason}] turns: {result.turn_count}  |  "
                f"tokens: {session.total_input_tokens} in / "
                f"{session.total_output_tokens} out"
            )
        print()
