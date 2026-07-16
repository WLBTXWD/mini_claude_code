# Plan Mode 实现方案

> 基于 Claude Code 源码分析，为 Mini Claude Code 实现 Plan Mode 功能。

---

## 1. 目标

让 Mini Claude Code 支持 Plan Mode —— 用户可以在让 AI 写代码之前，先让 AI 探索代码库、设计方案、获取批准。

### 核心用户体验

1. AI 判断任务复杂时，调用 `EnterPlanMode` 进入规划模式
2. 在规划模式中，AI 只能探索代码、设计方案、写入 plan file
3. AI 完成后调用 `ExitPlanMode` 提交 plan
4. 用户审批 plan 后，AI 退出规划模式开始编码
5. 用户也可以通过 `/plan` 命令手动触发

---

## 2. 架构设计

### 整体架构

```
┌─────────────────────────────┐
│  state/session.py            │  ← 新增 permission_mode 字段
│  mode: "default" | "plan"   │     pre_plan_mode 字段
│  plan_slug: str              │
└──────────┬──────────────────┘
           │
┌──────────▼──────────────────┐
│  core/plan_manager.py  [NEW] │  ← Plan 文件 CRUD
│  - get_plan_file_path()      │
│  - get_plan()                │
│  - write_plan()              │
└──────────┬──────────────────┘
           │
┌──────────▼──────────────────┐
│  core/prompt_manager.py      │  ← 上下文注入层
│  + plan_mode_context 属性     │   plan mode 时自动注入指令
│  + prepend_plan_mode_ctx()   │
└──────────┬──────────────────┘
           │
┌──────────▼──────────────────┐
│  tools/plan_mode_tools.py[NEW]│ ← 两个核心工具
│  - EnterPlanModeTool         │
│  - ExitPlanModeTool          │
└──────────┬──────────────────┘
           │
┌──────────▼──────────────────┐
│  cli/commands.py             │  ← 新增 /plan 命令
│  do_plan()                   │
└──────────────────────────────┘
```

### 模块职责

| 模块 | 文件 | 职责 | 变化类型 |
|------|------|------|---------|
| 状态层 | `state/session.py` | 增加 `permission_mode`, `pre_plan_mode`, `plan_slug` | 修改 |
| 计划文件管理 | `core/plan_manager.py` | Plan 文件创建/读取/路径管理 | **新建** |
| 上下文注入 | `core/prompt_manager.py` | Plan mode 时注入工作流指令 | 修改 |
| 核心工具 | `tools/plan_mode_tools.py` | EnterPlanMode + ExitPlanMode 工具 | **新建** |
| 工具注册 | `tools/registry.py` | 注册新工具 | 修改 |
| CLI 命令 | `cli/commands.py` | `/plan` 命令 | 修改 |
| Agent 循环 | `core/agent.py` | 每轮注入 plan mode 上下文 | 修改 |

---

## 3. 详细设计

### 3.1 SessionState 扩展 (`state/session.py`)

```python
@dataclass
class SessionState:
    # ... 现有字段 ...

    # Plan Mode 状态
    permission_mode: str = "default"  # "default" | "plan"
    pre_plan_mode: str = "default"    # 进入 plan 前的模式，退出时恢复
    plan_slug: str = ""               # plan 文件名标识
```

### 3.2 PlanManager (`core/plan_manager.py`) — 新建

负责 plan 文件的存储和读取。

**存储位置**: `.mini_claude_code/plans/{session_id[:8]}.md`

**核心 API**:

```python
class PlanManager:
    def get_plan_file_path(self) -> str
        """返回 plan 文件完整路径"""

    def get_plan(self) -> str | None
        """读取 plan 内容，不存在返回 None"""

    def write_plan(self, content: str) -> None
        """写入 plan 内容到文件"""

    def plan_exists(self) -> bool
        """检查 plan 文件是否存在"""

    @staticmethod
    def get_plans_directory() -> str
        """获取/创建 plans 目录"""
```

**简化策略**:
- 不实现 word slug 随机命名（Claude Code 的做法），直接用 session_id 前缀
- 不实现 plan 恢复机制
- 不实现 `/clear` 时的 slug 重置

### 3.3 EnterPlanModeTool (`tools/plan_mode_tools.py`)

```python
class EnterPlanModeInput(BaseModel):
    # 无参数，空 schema
    pass

class EnterPlanModeTool(Tool):
    def __init__(self):
        super().__init__(
            name="EnterPlanMode",
            description="Requests permission to enter plan mode for complex tasks",
            input_schema=EnterPlanModeInput,
        )

    async def call(self, input_data, context) -> ToolResult:
        # 1. 保存当前 mode 为 pre_plan_mode
        session = get_session()
        session.pre_plan_mode = session.permission_mode
        session.permission_mode = "plan"

        return ToolResult(output="Entered plan mode")

    def map_tool_result_to_block(self, result, tool_use_id):
        """返回给模型的 plan mode 行为指南"""
        # 核心: 返回的不是 result.output，而是详细的行为指令
        ...
```

**关键设计**: `map_tool_result_to_block` 被覆写，不返回普通的 tool_result，而是返回包含计划模式完整行为指南的 tool_result。这是 Claude Code 模式的核心——用 `mapToolResultToToolResultBlockParam` 注入指令。

### 3.4 ExitPlanModeTool (`tools/plan_mode_tools.py`)

```python
class ExitPlanModeInput(BaseModel):
    allowed_prompts: list[dict] | None = None
    # 每个: {"tool": "Bash", "prompt": "run tests"}

class ExitPlanModeTool(Tool):
    def __init__(self):
        super().__init__(
            name="ExitPlanMode",
            description="Exit plan mode and present plan for approval",
            input_schema=ExitPlanModeInput,
        )

    def validate_input(self, parsed_input, context) -> tuple[bool, str]:
        """验证当前在 plan mode"""
        session = get_session()
        if session.permission_mode != "plan":
            return False, "You are not in plan mode..."
        return True, ""

    async def call(self, input_data, context) -> ToolResult:
        # 1. 从 PlanManager 读取 plan
        # 2. 恢复 permission_mode
        # 3. 返回 plan 内容 + 元信息
        ...

    def map_tool_result_to_block(self, result, tool_use_id):
        """返回: 'User approved the plan + plan content + 下一步指引'"""
        ...
```

### 3.5 PromptManager 扩展 (`core/prompt_manager.py`)

需要在每轮对话前注入 plan mode 指令。当前 `PromptManager` 已有 `prepend_user_context()` 方法，我们在此扩展。

```python
class PromptManager:
    # 新增属性
    plan_manager: PlanManager

    def set_plan_manager(self, plan_manager: PlanManager):
        """设置 plan manager (在 AgentLoop 初始化时调用)"""
        self._plan_manager = plan_manager

    def prepend_plan_mode_context(
        self,
        messages: list[dict],
        session: SessionState
    ) -> list[dict]:
        """如果当前在 plan mode，在消息前注入 plan mode 工作流指令"""
        if session.permission_mode != "plan":
            return messages

        plan_manager = self._plan_manager
        # 构建 plan mode 指令
        instructions = _build_plan_mode_instructions(plan_manager)
        return [{"role": "user", "content": instructions}, *messages]
```

**Plan Mode 指令内容**（简化版 5-phase 工作流）:

```
Plan mode is active. You MUST NOT make any edits (except plan file),
run any non-readonly tools, or make any changes to the system.

## Plan File
Path: {plan_path}
Status: {exists / not created yet}

## Workflow
1. Explore codebase with Glob/Grep/Read
2. Use Task(explore) for complex search if needed
3. Design implementation approach
4. Write plan to plan file (ONLY file you can edit)
5. Call ExitPlanMode when ready for approval

IMPORTANT: Do NOT write code or edit files (except plan file).
Use AskUserQuestion if you need clarification.
```

### 3.6 /plan 命令 (`cli/commands.py`)

```python
def do_plan(args: str) -> str:
    """切换 plan mode 或查看当前 plan"""
    session = get_session()
    plan_manager = PlanManager(session)

    # 不在 plan mode → 进入
    if session.permission_mode != "plan":
        session.pre_plan_mode = session.permission_mode
        session.permission_mode = "plan"
        return f"Plan mode enabled. Plan file: {plan_manager.get_plan_file_path()}"

    # 已在 plan mode
    plan = plan_manager.get_plan()
    if plan:
        return f"[Plan Mode active]\nPlan file: {plan_manager.get_plan_file_path()}\n\n{plan}"
    else:
        return "Plan mode active. No plan written yet."
```

### 3.7 AgentLoop 集成 (`core/agent.py`)

在 `_messages_for_model()` 中集成 plan mode 上下文:

```python
def _messages_for_model(self) -> list[dict]:
    if is_subagent:
        return state.messages

    msgs = self.prompt_manager.prepend_user_context(state.messages)
    # 新增: 注入 plan mode 上下文
    msgs = self.prompt_manager.prepend_plan_mode_context(msgs, self.session)
    return msgs
```

---

## 4. 工具行为对比

### EnterPlanMode

| 维度 | Claude Code | Mini 版 |
|------|------------|---------|
| 输入参数 | 空 | 空 |
| 子代理限制 | 抛出错误 | 抛出错误 (通过 context.agentId 判断) |
| mode 切换 | handlePlanModeTransition + setAppState | 直接设置 session.permission_mode |
| 返回指令 | mapToolResultToToolResultBlockParam | map_tool_result_to_block 覆写 |
| shouldDefer | true | 设为 is_concurrent_safe=True (始终可见) |

### ExitPlanMode

| 维度 | Claude Code | Mini 版 |
|------|------------|---------|
| 输入参数 | allowedPrompts (可选) | allowedPrompts (可选) |
| validateInput | 拒绝非 plan mode | 拒绝非 plan mode |
| checkPermissions | 询问用户 (非teammate) | 不做权限检查 (简化) |
| Plan 读取 | getPlanFilePath + getPlan | PlanManager.get_plan() |
| mode 恢复 | 恢复 prePlanMode | 恢复 session.pre_plan_mode |
| 返回指令 | mapToolResultToToolResultBlockParam | map_tool_result_to_block 覆写 |

---

## 5. 实现步骤

### Step 1: 扩展 SessionState
- `state/session.py`: 添加 `permission_mode`, `pre_plan_mode`, `plan_slug`

### Step 2: 创建 PlanManager
- `core/plan_manager.py`: Plan 文件管理模块

### Step 3: 创建 Plan Mode 工具
- `tools/plan_mode_tools.py`: EnterPlanModeTool + ExitPlanModeTool

### Step 4: 扩展 PromptManager
- `core/prompt_manager.py`: 添加 `prepend_plan_mode_context()` 方法

### Step 5: 注册工具 + 更新 AgentLoop
- `tools/registry.py`: 注册两个新工具
- `core/agent.py`: 在消息构建中集成 plan mode 上下文

### Step 6: 添加 /plan 命令
- `cli/commands.py`: `do_plan()` 函数

### Step 7: 测试验证
- 运行现有测试确保无回归
- 手动测试 plan mode 流程

---

## 6. 不实现的部分（Mini 版范围外）

- Word slug 随机命名 → 用 session_id 前缀替代
- Plan 恢复 (copyPlanForResume) → 不在 scope 内
- Attachment 节流策略 (full/sparse 轮替) → 每轮都注入简化指令
- Teammate/Swarm 集成 → 不在 scope 内
- Auto mode 集成 (TRANSCRIPT_CLASSIFIER) → 不在 scope 内
- 用户审批 UI (PermissionRequest 组件) → 由 ExitPlanMode 工具自动处理
- 多种 plan mode variant (Ant/external/Interview) → 使用单一简化版工作流
- Plan 文件快照 (persistFileSnapshotIfRemote) → 不需要

---

## 7. 文件清单

| 操作 | 文件 | 说明 |
|------|------|------|
| 修改 | `state/session.py` | 添加 permission_mode 相关字段 |
| **新建** | `core/plan_manager.py` | Plan 文件管理 |
| **新建** | `tools/plan_mode_tools.py` | EnterPlanMode + ExitPlanMode 工具 |
| 修改 | `core/prompt_manager.py` | 添加 plan mode 上下文注入 |
| 修改 | `tools/registry.py` | 注册新工具 |
| 修改 | `core/agent.py` | 集成 plan mode 上下文 |
| 修改 | `cli/commands.py` | 添加 /plan 命令 |
| **新建** | `tests/test_plan_mode.py` | Plan mode 单元测试 |
