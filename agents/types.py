"""
Agent type definitions (对应 src/tools/AgentTool/loadAgentsDir.ts AgentDefinition)
"""
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class AgentDefinition:
    """Agent 类型定义 (声明式，驱动 sub-agent 的行为)"""
    agent_type: str                    # "general-purpose" | "Explore" | "Plan"
    when_to_use: str                   # 何时使用该 agent (注入到 Task tool prompt)
    system_prompt: str                 # 子 agent 的 system prompt
    tools: list[str] = field(default_factory=lambda: ["*"])  # 工具白名单，["*"] 表示全部
    disallowed_tools: list[str] = field(default_factory=list)  # 工具黑名单
    model: str | None = None          # None 表示从父级继承
    max_turns: int = 200
    source: str = "built-in"


@dataclass
class AgentTask:
    """跟踪一个 agent 任务的元数据 (对应 tasks/LocalAgentTask)"""
    agent_id: str
    agent_type: str
    status: Literal["running", "completed", "failed", "killed"] = "running"
    description: str = ""
    prompt: str = ""
    result: Any = None
    error: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
