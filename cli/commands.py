"""Slash commands expressed as atomic AppRuntime transitions."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional

from core.runtime import AppRuntime, RuntimeCommandError
from observability import TraceReadError, open_trace_viewer


async def handle_command(cmd: str, runtime: AppRuntime) -> Optional[str]:
    """Handle one slash command and return a REPL control signal when needed."""

    parts = cmd.split()
    command = parts[0].lower()

    if command in ("/exit", "/quit"):
        runtime.flush_current_session()
        print("Goodbye!")
        return "exit"

    if command == "/help":
        print("""
Available commands:
  /help          - Show this help
  /clear         - Start a new conversation
  /resume [id]   - Resume a previous conversation
  /compact       - Show compaction status
  /memory        - Show memory and saved conversations
  /model <name>  - Switch between supported DeepSeek models
  /cost          - Show token usage
  /trace [id]    - Open the local Trace Viewer
  /exit          - Exit
""")
        return None

    if command == "/clear":
        old_id = runtime.clear_session()
        print(f"Session cleared. Previous session saved as {old_id[:8]}...")
        return "clear"

    if command == "/resume":
        return _handle_resume(parts, runtime)

    if command == "/compact":
        print("Context will be compacted automatically when needed.")
        return None

    if command == "/memory":
        from memory.system import MemorySystem

        session = runtime.session
        memory = MemorySystem(session.project_root or session.cwd)
        memory.ensure_memory_dir()
        print(f"Memory directory: {memory.memory_dir}")
        memories = memory.scan_memories()
        if memories:
            print(f"\n{len(memories)} memories:")
            print(memory.format_memory_manifest(memories))
        else:
            print("No memories found.")
        sessions = runtime.list_sessions()
        if sessions:
            print(f"\n--- Saved Sessions ({len(sessions)} total) ---")
            for item in sessions[:5]:
                print(
                    f"  {item['sessionId'][:8]}...  {item['messageCount']} msgs"
                    f"  |  {item['lastMessage'][:80]}"
                )
        return None

    if command == "/cost":
        session = runtime.session
        print(f"Input tokens:  {session.total_input_tokens:,}")
        print(f"Output tokens: {session.total_output_tokens:,}")
        print(f"Total turns:   {session.total_turns}")
        print(f"Model:         {session.model}")
        return None

    if command == "/trace":
        await _handle_trace(cmd, runtime)
        return None

    if command == "/model":
        if len(parts) != 2:
            print("Usage: /model <deepseek-v4-flash|deepseek-v4-pro>")
            return None
        try:
            runtime.set_model(parts[1])
        except RuntimeCommandError as exc:
            print(f"Cannot switch model: {exc}")
            return None
        print(f"Model set to: {runtime.session.model}")
        return "model"

    print(f"Unknown command: {command}")
    return None


def _handle_resume(parts: list[str], runtime: AppRuntime) -> Optional[str]:
    sessions = runtime.list_sessions()
    if not sessions:
        print("No saved sessions found.")
        return None

    target_id: str | None = None
    if len(parts) > 1:
        try:
            target_id = runtime.resolve_session_id(parts[1])
        except RuntimeCommandError as exc:
            print(f"Cannot resume: {exc}")
            return None
    else:
        print(f"{'#':>3}  {'Session ID':<38} {'Msgs':>5}  Preview")
        print("-" * 85)
        for index, item in enumerate(sessions[:20]):
            marker = (
                " <-- current"
                if item["sessionId"] == runtime.session.session_id
                else ""
            )
            print(
                f"{index + 1:>3}  {item['sessionId'][:36]:<38} "
                f"{item['messageCount']:>5}  {item['lastMessage'][:50]}{marker}"
            )
        try:
            choice = input("\nEnter session number (or Enter to cancel): ").strip()
        except (KeyboardInterrupt, EOFError):
            return None
        if not choice:
            return None
        if not choice.isdigit() or not 1 <= int(choice) <= min(len(sessions), 20):
            print(f"Invalid number. Choose 1-{min(len(sessions), 20)}.")
            return None
        target_id = sessions[int(choice) - 1]["sessionId"]

    old_id = runtime.session.session_id
    try:
        message_count = runtime.resume_session(target_id)
    except RuntimeCommandError as exc:
        print(f"Cannot resume: {exc}")
        return None
    print(f"Switched from {old_id[:8]}... to {target_id[:8]}...")
    print(f"({message_count} model-visible messages loaded)")
    return "resume"


async def _handle_trace(cmd: str, runtime: AppRuntime) -> None:
    raw_target = cmd[len(cmd.split(maxsplit=1)[0]):].strip()
    try:
        trace_path = _resolve_trace_target(raw_target, runtime)
        # The current writer flushes every event, but an explicit flush keeps
        # this command correct if buffering changes later.
        if trace_path == runtime.tracer.path.resolve():
            runtime.tracer.flush()
        output_path = await asyncio.to_thread(open_trace_viewer, trace_path)
    except (TraceReadError, OSError, RuntimeCommandError) as exc:
        print(f"Cannot open trace: {exc}")
        return
    print(f"Trace viewer generated: {output_path}")


def _resolve_trace_target(raw_target: str, runtime: AppRuntime) -> Path:
    project_root = Path(runtime.session.project_root or runtime.session.cwd).resolve()
    target = raw_target.strip()
    if len(target) >= 2 and target[0] == target[-1] and target[0] in {'"', "'"}:
        target = target[1:-1]
    if not target:
        return runtime.tracer.path.resolve()

    candidate = Path(target).expanduser()
    looks_like_path = (
        candidate.is_absolute()
        or candidate.suffix.lower() == ".jsonl"
        or "/" in target
        or "\\" in target
    )
    if looks_like_path:
        return (candidate if candidate.is_absolute() else project_root / candidate).resolve()

    trace_dir = project_root / ".traces"
    matches = sorted(
        path.resolve()
        for path in trace_dir.glob("*.jsonl")
        if path.stem.startswith(target)
    ) if trace_dir.is_dir() else []
    if not matches:
        raise RuntimeCommandError(f"no trace found with id starting with '{target}'")
    if len(matches) > 1:
        names = ", ".join(path.stem for path in matches)
        raise RuntimeCommandError(f"ambiguous trace prefix '{target}': {names}")
    return matches[0]
