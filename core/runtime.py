"""Application runtime and active-conversation lifecycle."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, AsyncGenerator

from cli.config import AppConfig, SUPPORTED_MODELS
from history.store import HistoryStore
from llm.client import LLMClient
from state.session import SessionState
from tools.permissions import PermissionPolicy
from tools.registry import ToolRegistry, create_default_registry

from .agent import AgentLoop, AgentResult
from .prompt_manager import PromptManager


class RuntimeCommandError(ValueError):
    """Raised when an atomic runtime transition cannot be completed."""


@dataclass
class ActiveConversation:
    session: SessionState
    prompt_manager: PromptManager
    agent: AgentLoop
    messages: list[dict[str, Any]]


class AppRuntime:
    """Own config, resources, and exactly one active conversation."""

    def __init__(
        self,
        config: AppConfig,
        llm_client: Any,
        history_store: HistoryStore,
        tool_registry: ToolRegistry | None = None,
        permission_policy: PermissionPolicy | None = None,
    ) -> None:
        self.config = config
        self.llm = llm_client
        self.history = history_store
        self.tool_registry = tool_registry or create_default_registry()
        self.permission_policy = permission_policy or PermissionPolicy()
        self._closed = False
        self._conversation = self._new_conversation(
            self._new_session(model=config.model),
            messages=[],
        )

    @classmethod
    def create(
        cls,
        config: AppConfig,
        llm_client: Any | None = None,
        history_store: HistoryStore | None = None,
        tool_registry: ToolRegistry | None = None,
        permission_policy: PermissionPolicy | None = None,
    ) -> "AppRuntime":
        llm = llm_client
        if llm is None:
            llm = LLMClient(
                api_key=config.api_key,
                base_url=config.base_url,
                model=config.model,
                verify_ssl=config.verify_ssl,
            )
        history = history_store
        if history is None:
            history = HistoryStore(config.project_root)
        return cls(
            config=config,
            llm_client=llm,
            history_store=history,
            tool_registry=tool_registry,
            permission_policy=permission_policy,
        )

    @property
    def session(self) -> SessionState:
        return self._conversation.session

    @property
    def agent(self) -> AgentLoop:
        return self._conversation.agent

    @property
    def prompt_manager(self) -> PromptManager:
        return self._conversation.prompt_manager

    @property
    def messages(self) -> list[dict[str, Any]]:
        return list(self._conversation.messages)

    async def run_turn(self, user_message: str) -> AsyncGenerator[Any, None]:
        """Run one user turn while retaining conversation-owned agent state."""

        self._ensure_open()
        initial_messages = self._conversation.messages or None
        async for event in self.agent.run(
            user_message,
            initial_messages=initial_messages,
        ):
            if isinstance(event, AgentResult):
                self._reload_messages()
            yield event
        self._reload_messages()

    def clear_session(self) -> str:
        """Atomically replace the conversation and keep the selected model."""

        self._ensure_open()
        old_id = self.session.session_id
        selected_model = self.session.model
        conversation = self._new_conversation(
            self._new_session(model=selected_model),
            messages=[],
        )
        self.history.flush(old_id)
        self.history.reset_tail()
        self._conversation = conversation
        return old_id

    def resume_session(self, session_id: str) -> int:
        """Atomically switch to an existing persisted conversation."""

        self._ensure_open()
        if session_id == self.session.session_id:
            raise RuntimeCommandError("already in this session")
        entries = self.history.load_session(session_id)
        if not entries:
            raise RuntimeCommandError(f"session '{session_id}' does not exist or is empty")
        messages = self.history.get_messages_for_model(session_id)
        if not messages:
            raise RuntimeCommandError(f"session '{session_id}' has no model-visible messages")

        selected_model = self.session.model
        session = self._new_session(model=selected_model, session_id=session_id)
        session.resume_session_id = session_id
        conversation = self._new_conversation(session, messages)
        self.history.flush(self.session.session_id)
        self.history.init_tail(session_id)
        self._conversation = conversation
        return len(messages)

    def set_model(self, model: str) -> None:
        """Change model and rebuild model-dependent conversation services."""

        self._ensure_open()
        if model not in SUPPORTED_MODELS:
            supported = ", ".join(SUPPORTED_MODELS)
            raise RuntimeCommandError(
                f"unsupported model '{model}'; choose one of: {supported}"
            )
        session = replace(self.session, model=model)
        conversation = self._new_conversation(
            session,
            self._conversation.messages,
        )
        self.llm.model = model
        self._conversation = conversation

    def list_sessions(self) -> list[dict[str, Any]]:
        return self.history.list_sessions()

    def resolve_session_id(self, prefix: str) -> str:
        matches = [
            item["sessionId"]
            for item in self.list_sessions()
            if item["sessionId"].startswith(prefix)
        ]
        if not matches:
            raise RuntimeCommandError(
                f"no session found with id starting with '{prefix}'"
            )
        if len(matches) > 1:
            raise RuntimeCommandError(
                f"ambiguous session prefix '{prefix}': {', '.join(matches)}"
            )
        return matches[0]

    def flush_current_session(self) -> None:
        if not self._closed:
            self.history.flush(self.session.session_id)

    async def aclose(self) -> None:
        """Flush disk state and close network resources deterministically."""

        if self._closed:
            return
        self._closed = True
        self.history.dispose()
        close = getattr(self.llm, "aclose", None)
        if close is not None:
            await close()

    def _new_session(
        self,
        model: str,
        session_id: str | None = None,
    ) -> SessionState:
        values: dict[str, Any] = {
            "cwd": self.config.cwd,
            "project_root": self.config.project_root,
            "model": model,
            "max_turns": self.config.max_turns,
            "auto_compact_enabled": self.config.auto_compact_enabled,
            "api_key": self.config.api_key,
            "base_url": self.config.base_url,
        }
        if session_id is not None:
            values["session_id"] = session_id
        return SessionState(**values)

    def _new_conversation(
        self,
        session: SessionState,
        messages: list[dict[str, Any]],
    ) -> ActiveConversation:
        prompt_manager = PromptManager.from_session(session)
        agent = AgentLoop(
            self.llm,
            history_store=self.history,
            prompt_manager=prompt_manager,
            session=session,
            tool_registry=self.tool_registry,
            permission_policy=self.permission_policy,
        )
        return ActiveConversation(
            session=session,
            prompt_manager=prompt_manager,
            agent=agent,
            messages=list(messages),
        )

    def _reload_messages(self) -> None:
        self._conversation.messages = self.history.get_messages_for_model(
            self.session.session_id
        )

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("AppRuntime is closed")
