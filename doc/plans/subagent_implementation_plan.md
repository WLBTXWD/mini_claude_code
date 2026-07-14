# Sub-agent Implementation Plan

## 设计原则

- 不追求对齐 Claude Code 所有细节，但**必须体现核心设计思想**
- 精简：砍掉 bridge、swarm、fork、worktree、MCP、SendMessage
- 最大化复用现有代码：`AgentLoop`、`ToolOrchestrator`、`LLMClient`

## 核心设计思想（从 Claude Code 提炼）

### 1. Agent 定义驱动
每个 agent 类型是一个声明式定义：system_prompt + tool 列表 + when_to_use。

### 2. 上下文隔离
子 agent 不共享主 agent 的 `read_file_state`。对应 `createSubagentContext()`。

### 3. 工具过滤
子 agent 只能使用其定义中声明的工具。对应 `assembleToolPool()` + `filterToolsForAgent()`。

### 4. Background + 通知
`run_in_background=True` 时异步执行，完成后以 `<task-notification>` 格式注入。

### 5. 复用 AgentLoop
子 agent 内部直接复用 `core/agent.py` 的 while True + 流式 + tool orchestration 循环。

---

## 新增文件

### `agents/__init__.py`
包入口。

### `agents/types.py`
```python
@dataclass
class AgentDefinition:
    agent_type: str
    when_to_use: str
    system_prompt: str
    tools: list[str]          # ["*"] 表示全部
    disallowed_tools: list[str]
    model: str | None
    max_turns: int
    source: str               # "built-in"

@dataclass
class AgentTask:
    agent_id: str
    agent_type: str
    status: Literal["running", "completed", "failed", "killed"]
    description: str
    prompt: str
    result: Any = None
    error: str | None = None
    usage: dict = field(default_factory=dict)
```

### `agents/definitions.py`
三个内置 agent：

| agent_type | tools | max_turns | 说明 |
|------------|-------|-----------|------|
| general-purpose | `["*"]` | 200 | 通用研究/搜索/多步任务 |
| Explore | `["Read","Glob","Grep","WebFetch","WebSearch"]` | 50 | 只读代码探索 |
| Plan | `["Read","Glob","Grep","WebFetch","WebSearch"]` | 30 | 只设计方案 |

### `agents/runner.py`
`SubAgentRunner`：

```python
class SubAgentRunner:
    def __init__(self, llm_client, history_store, prompt_manager):
        ...

    async def run(agent_def, user_prompt, parent_context) -> AsyncGenerator:
        """复用 AgentLoop 的逻辑，但注入 agent 的 system_prompt + tools + max_turns"""
```

辅助函数：
- `get_agent_tools(definition)` — 根据定义过滤工具
- `create_subagent_context(parent_context)` — 克隆 read_file_state
- `run_background_agent()` — 异步后台执行 + 生成 task-notification

### `tools/task_tool.py`
Task 工具（AgentTool 的精简版）：

```python
Schema:
  description:       str    # 3-5 words
  prompt:            str    # 任务描述
  subagent_type:     str    # 默认 "general-purpose"
  model:             enum   # sonnet/opus/haiku
  run_in_background: bool  # 默认 false

call() 流程:
  1. 查找 AgentDefinition
  2. create_subagent_context(parent)
  3. get_agent_tools(definition)
  4. 构建 agent system_prompt
  5. SubAgentRunner.run(...)
  6. 收集结果 → ToolResult
  7. 如果是 background: 启动异步任务 → 返回 async_launched
```

### `tools/task_tools.py`
简化的任务管理工具：

| 工具 | 功能 |
|------|------|
| TaskCreate | 创建结构化任务（subject, description, status）|
| TaskList | 列出当前所有任务 |
| TaskUpdate | 更新任务状态 |
| TaskGet | 获取单个任务详情 |
| TaskOutput | 读取任务输出 |
| TaskStop | 停止运行中的任务 |

---

## 修改文件

### `tools/registry.py`
注册新工具：
```python
_all_tools = [
    ...existing 8 tools...,
    TaskTool(),
    TaskCreateTool(),
    TaskListTool(),
    TaskUpdateTool(),
    TaskGetTool(),
    TaskOutputTool(),
    TaskStopTool(),
]
```

### `core/prompt_manager.py` 或 `core/prompt.py`
在系统 prompt 的 tools 描述部分，添加 Task 工具的 agent 类型说明。

---

## 执行流程示例

```
用户: "帮我找出项目中所有继承 Tool 的类"
  → AgentLoop.run()
    → LLM: tool_use Task({subagent_type:"Explore", prompt:"search..."})
    → TaskTool.call():
        ├─ 查 definition: ExploreAgent
        ├─ 过滤 tools: [Read, Glob, Grep, WebFetch, WebSearch]
        ├─ 构建 system_prompt: "You are an Explore agent..."
        ├─ context: clone(parent.read_file_state)
        ├─ SubAgentRunner.run():
        │   ├─ turn 1: LLM → Glob(**/*.py) → result
        │   ├─ turn 2: LLM → Grep("class.*\\(Tool\\)") → result
        │   └─ turn 3: LLM → text reply → return
        └─ ToolResult: {status:"completed", content:"Found 8 classes..."}
    → LLM 看到结果 → 回复用户
```

---

## 不做（明确排除）

- Bridge / remote control
- Worktree 隔离
- Fork subagent
- Swarm / teammate / SendMessage
- Coordinator mode
- MCP on sub-agents
- Sidechain transcript
- Auto-background (120s 超时)
- 子 agent 之间通信

---

## 验证方案

1. `python main.py` → "用 Explore agent 搜索项目中所有继承 Tool 的类"
   - 验证：Task tool 被调用，Explore agent 用 Glob/Grep 搜索，返回结果
2. 输入 → "用 general-purpose agent 在后台跑测试"
   - 验证：async_launched，后续收到 `<task-notification>`
3. 确认 Explore agent 不能调用 Write/Edit → 工具过滤生效
4. 确认 General-purpose agent 可以使用全部工具
