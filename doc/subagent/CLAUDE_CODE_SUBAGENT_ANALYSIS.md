# Claude Code Sub-agent 机制源码级分析

> 基于 Claude Code 2.1.88 源码（`src/` 目录下 TypeScript 源文件）

---

## 1. 整体架构

Claude Code 的 sub-agent 系统有**三层隔离机制**，从低到高：

| 机制 | 隔离级别 | 通信方式 | 用途 |
|------|---------|---------|------|
| **In-process Agent** | 同进程，隔离 ToolUseContext | 直接返回 ToolResult | 核心 sub-agent 工具（最常用）|
| **Fork Subagent** | 同进程，共享 prompt cache 前缀 | 派生消息链 | 隐式 fork 上下文继承 |
| **Bridge (Remote)** | 独立 OS 进程 | TCP/SSE via CCR 基础设施 | claude.ai web 会话、多机协作 |

本分析聚焦 **In-process Agent**（即 `AgentTool`），它是整个 sub-agent 系统的核心，也是 mini 版最有参考价值的部分。

---

## 2. Agent 定义系统

### 2.1 AgentDefinition 接口

每个 sub-agent 类型是一个声明式定义（`src/tools/AgentTool/loadAgentsDir.ts`）：

```typescript
// 简化后的核心字段
interface AgentDefinition {
  agentType: string;           // 唯一标识，如 "general-purpose"
  whenToUse: string;           // 给 LLM 看的"何时使用"说明
  tools: string[];             // 工具白名单，["*"] 表示全部
  disallowedTools: string[];   // 工具黑名单
  model?: string;              // 模型覆盖
  maxTurns?: number;           // 默认 200
  source: 'built-in' | 'user'; // 来源
  getSystemPrompt(): string;   // 动态生成 system prompt
}
```

**关键设计点**：Agent 定义是依赖注入的——system prompt 是函数而非字符串，可以运行时注入环境信息（cwd、platform 等）。

### 2.2 内置 Agent 类型

**General-Purpose Agent**（`src/tools/AgentTool/built-in/generalPurposeAgent.ts`）：

```
特点：
- tools: ["*"]  — 拥有全部工具
- 定位：通用研究 + 搜索 + 多步任务
- 强调：不创建文件除非必要、不创建文档
- When to use: 搜索关键字/文件不自信一次找到时；需要探索复杂问题时
```

核心 system prompt 结构（精简）：
```
You are an agent for Claude Code. Given the user's message, use the tools
available to complete the task. Don't gold-plate, but don't leave it half-done.

Your strengths:
- Searching across large codebases
- Analyzing multiple files for system architecture
- Investigating complex questions requiring many files
- Multi-step research tasks

Guidelines:
- Search broadly when unsure where something lives
- Start broad, narrow down
- Be thorough: check multiple locations, naming conventions, related files
- NEVER create files unless absolutely necessary
- NEVER proactively create documentation files
```

**Explore Agent** — 只读探索，不允许写操作。

**Plan Agent** — 只设计方案，不写代码。

### 2.3 Agent 发现 & 加载

`loadAgentsDir.ts` 负责：

1. **内置 agent** — 硬编码在 `built-in/` 目录
2. **用户自定义 agent** — 从 `~/.claude/agents/` 目录加载（Markdown frontmatter 格式）
3. **MCP agent** — 通过 MCP 服务器注册
4. **Plugin agent** — 通过插件系统注册

最终汇总为 `activeAgents` Map，注入到 AgentTool 的 prompt 中。

---

## 3. AgentTool — Task 工具

### 3.1 Schema 定义

文件：`src/tools/AgentTool/AgentTool.tsx:82-125`

```typescript
const baseInputSchema = z.object({
  description:       z.string(),       // 3-5 词任务描述
  prompt:            z.string(),       // 任务 prompt
  subagent_type:     z.string().optional(),  // agent 类型
  model:             z.enum(['sonnet','opus','haiku']).optional(),
  run_in_background: z.boolean().optional(),  // 后台运行
  // 扩展参数（feature-gated）：
  name:       z.string().optional(),   // 可寻址名称（供 SendMessage 使用）
  team_name:  z.string().optional(),   // 团队名
  mode:       permissionModeSchema().optional(),  // 权限模式
  isolation:  z.enum(['worktree']).optional(),   // git worktree 隔离
  cwd:        z.string().optional(),   // 工作目录覆盖
})
```

### 3.2 ToolResult 返回格式

```typescript
// 同步路径（agent 前台执行完成）：
{
  status: 'completed',
  agentId: string,
  content: string,           // agent 最终文本回复
  totalToolUseCount: number,
  totalDurationMs: number,
  totalTokens: number,
  usage: { input_tokens, output_tokens }
}

// 异步路径（后台执行）：
{
  status: 'async_launched',
  agentId: string,
  description: string,
  prompt: string,
  outputFile: string,        // 可通过 Read 读取进度
}

// 失败：
{
  status: 'failed',
  agentId: string,
  error: string,
}
```

### 3.3 call() 执行流程

```
AgentTool.call()
  │
  ├─ 1. Agent 解析
  │   ├─ 如果 subagent_type 省略 → 默认 general-purpose
  │   └─ 在 activeAgents 中查找 agent 定义
  │
  ├─ 2. 权限检查
  │   └─ filterDeniedAgents() — 权限规则可禁止特定 agent（如 Agent(Planner)）
  │
  ├─ 3. System Prompt 构造
  │   ├─ agent.getSystemPrompt()
  │   └─ enhanceSystemPromptWithEnvDetails() — 注入 cwd、platform、date
  │
  ├─ 4. 工具池组装
  │   ├─ assembleToolPool(agent 的 permission context)
  │   └─ filterToolsForAgent() — 按定义过滤工具
  │
  ├─ 5. 隔离（可选）
  │   └─ 如果 isolation="worktree" → createAgentWorktree()
  │
  ├─ 6. 执行
  │   ├─ 同步：iterates runAgent() inline，返回 completed
  │   └─ 异步：registerAsyncAgent() → runAgent() in background → 返回 async_launched
  │
  └─ 7. 清理
      └─ 清理 worktree、MCP 连接、hooks、todos
```

---

## 4. runAgent() — 核心执行引擎

文件：`src/tools/AgentTool/runAgent.ts`

```typescript
async function* runAgent({
  agentDefinition,      // Agent 定义
  promptMessages,       // 初始消息
  toolUseContext,       // 父 agent context（用于创建隔离 context）
  canUseTool,           // 权限检查函数
  isAsync,              // 是否后台运行
  model,                // 模型选择
  maxTurns,             // 轮次上限
  availableTools,       // 预计算工具池
  allowedTools,         // 工具权限规则
  worktreePath,         // worktree 隔离路径
  ...
}) -> AsyncGenerator
```

### 4.1 执行流程

```
runAgent()
  │
  ├─ 1. 初始化
  │   ├─ 创建 SubAgentContext（隔离 context）
  │   ├─ 注册 perfetto tracing（性能监控）
  │   ├─ 注册 frontmatter hooks
  │   └─ 执行 subagent-start hooks
  │
  ├─ 2. 主循环
  │   └─ query() 调用（复用主 Agent 的 query loop）
  │       ├─ while True
  │       │   ├─ compact 检查
  │       │   ├─ 流式 LLM 调用
  │       │   ├─ 如果有 tool_use → 执行工具 → continue
  │       │   └─ 如果纯文本 → 返回
  │       └─ return result
  │
  ├─ 3. 录制 sidechain transcript（用于 /resume）
  │
  └─ 4. 清理
      ├─ 断连 MCP servers
      ├─ 清理 hooks
      ├─ 清理 file state cache
      ├─ 清理 perfetto tracing
      └─ 清理 todos
```

### 4.2 关键设计：多个 sendMessage 自动 yield

子 agent 在执行过程中，如果产出多个 assistant message（即多个 tool 调用轮次），它们都被收集在 `messages` 数组中，最终一并返回。这保证主 agent 看到的是子 agent 的"摘要"而非内部迭代细节。

---

## 5. 上下文隔离 — `createSubagentContext()`

文件：`src/utils/forkedAgent.ts:345-462`

这是 sub-agent 设计中最核心的设计模式。

### 5.1 隔离原则：默认全部隔离

```typescript
function createSubagentContext(parentContext, overrides?) {
  return {
    // === 隔离的（子 agent 有自己的副本）===
    readFileState:     cloneFileStateCache(parentContext.readFileState),  // 文件状态缓存克隆
    abortController:   new linked AbortController,    // 子可独立 abort，父 abort 传播到子

    // === 空操作的（子 agent 不能影响父 agent）===
    getAppState:       wrapped (shouldAvoidPermissionPrompts=true),
    setAppState:       () => {},     // NO-OP：不能修改父状态
    setResponseLength: () => {},
    setInProgressToolUseIDs: () => {},
    addNotification:   undefined,    // 无 UI 控制
    setToolJSX:        undefined,    // 无 UI 控制

    // === 共享的（单向上报）===
    setAppStateForTasks: parentContext.setAppStateForTasks,  // 任务注册能到达根 level
    updateAttributionState: parentContext.updateAttributionState,

    // === 覆盖的（agent 专用）===
    options:            { ...parentOptions, tools: agentTools, model, thinkingConfig },
    agentId:            new UUID,
    agentType:          "general-purpose",
    queryTracking:      { chainId, depth: parentDepth + 1 },  // 深度追踪
  }
}
```

### 5.2 隔离矩阵

| 状态 | 隔离方式 | 原因 |
|------|---------|------|
| `readFileState` | **克隆** | 子 agent 的 Read 记录不应污染父 agent 的上下文恢复逻辑 |
| `abortController` | **关联** | 父 abort 传播到子，但子可独立 abort |
| `setAppState` | **NO-OP** | 子 agent 不能修改 UI 状态、消息列表等 |
| `Task registration` | **共享** | 子 agent 创建的任务需要注册到根 level 的 TaskList |
| `options (tools, model)` | **覆盖** | 使用 agent 定义的工具和模型 |
| `agentId` | **新 UUID** | 每个 agent 有独立标识 |
| `depth` | **parentDepth + 1** | 追踪嵌套层级 |

---

## 6. 工具权限系统

### 6.1 全局禁用的工具

所有 sub-agent 都禁用的工具（`src/constants/tools.ts`）：

```typescript
const ALL_AGENT_DISALLOWED_TOOLS = new Set([
  'TaskOutput',      // 不能读其他 task 的输出
  'ExitPlanMode',
  'EnterPlanMode',
  'AskUserQuestion',
  'TaskStop',        // 不能停其他 task
  // 外部用户: 'Task' 也被禁用（防止无限嵌套）
])
```

### 6.2 默认允许工具集合

```typescript
const ASYNC_AGENT_ALLOWED_TOOLS = new Set([
  'Read', 'Write', 'Edit', 'NotebookEdit',
  'Glob', 'Grep',
  'Bash', 'PowerShell',
  'WebFetch', 'WebSearch',
  'TodoWrite',
  'Skill', 'ToolSearch',
  'EnterWorktree', 'ExitWorktree',
])
```

### 6.3 权限模式继承

1. **父 mode 最高优先** — `bypassPermissions` / `acceptEdits` 总是生效
2. **Agent 自己的模式覆盖父模式** — 除非父是 bypass/acceptEdits/auto
3. **allowedTools 规则累积** — CLI 的 `--allowedTools` 跨 agent 生效
4. **bubble 模式** — 权限弹窗冒泡到父 terminal

---

## 7. Background Agent 生命周期

### 7.1 任务状态机

```
                 registerAsyncAgent()
                        │
                        ▼
  pending ──→ running ──→ completed
                  │
                  ├──→ failed (异常)
                  └──→ killed  (TaskStop)
```

### 7.2 结果通知机制

当后台 agent 完成时，结果以 `<task-notification>` 格式注入到主 agent 的消息流中：

```xml
<task-notification>
  <task-id>{agentId}</task-id>
  <status>completed|failed|killed</status>
  <summary>{status summary}</summary>
  <result>{agent's final text response}</result>
  <usage>
    <total_tokens>N</total_tokens>
    <tool_uses>N</tool_uses>
    <duration_ms>N</duration_ms>
  </usage>
  <worktree-path>...</worktree-path>  <!-- 如果有 worktree 隔离 -->
</task-notification>
```

这个消息以 `role: "user"` 注入，使主 agent 在下一轮对话中看到通知。

### 7.3 关键设计点

Claude Code 的 prompt 明确指示 LLM：
- **不要 sleep/poll** — agent 完成后自动通知，不需要主动检查
- **不要预测结果** — fork/子 agent 的结果只能从通知中获取，不能编造
- **Foreground vs Background** — 需要子 agent 结果时用 foreground，独立工作时用 background

---

## 8. 与主 Agent Loop 的关系

Sub-agent 完全复用主 agent 的 `query()` 循环：

```
主 Agent                          Sub Agent (general-purpose)
─────────                         ────────────────────────────
user: "分析 API 端点"
  → AgentLoop.run()
    → LLM → tool_use: Task(...) ──→ AgentLoop.run()  ← 同一种循环！
    │                                 → LLM → tool_use: Grep(...)
    │                                 → 执行 Grep → 结果
    │                                 → LLM → tool_use: Glob(...)
    │                                 → 执行 Glob → 结果
    │                                 → LLM → 文本回复
    │                                 ← 返回结果
    ← 收到 ToolResult              ←
    → LLM → 文本回复给用户
```

**核心认识**：Sub-agent 不是一个独立的"Agent 类"，而是用**不同的参数**（system prompt、tools、max_turns）重新调用同一个 AgentLoop。

---

## 9. 给 mini_claude_code 的借鉴

### 必须保留的设计精髓

1. **Agent 定义驱动** — 声明式定义，方便扩展
2. **上下文隔离** — 克隆 read_file_state，子 agent 不污染父
3. **工具过滤** — agent 只拥有定义中声明的工具
4. **复用 AgentLoop** — 子 agent 不需新的循环逻辑
5. **Background + 通知** — 异步执行 + `<task-notification>` 格式通知
6. **Agent types in prompt** — 系统 prompt 中注入可用 agent 类型列表

### 可以简化的

- Bridge / remote control → 完全砍掉
- Fork subagent (prompt cache 共享) → 无对应基础设施
- Worktree 隔离 → 后续扩展
- Swarm / teammate / SendMessage → 过度设计
- MCP on sub-agents → 后续扩展
- Sidechain transcript → 后续扩展
- Auto-background (120s 超时) → 简化

---

## 10. 关键源文件索引

| 文件 | 用途 |
|------|------|
| `src/tools/AgentTool/AgentTool.tsx` | Task 工具定义、schema、call 逻辑 |
| `src/tools/AgentTool/runAgent.ts` | Sub-agent 执行引擎 |
| `src/tools/AgentTool/prompt.ts` | Task 工具的系统 prompt |
| `src/tools/AgentTool/built-in/generalPurposeAgent.ts` | General-purpose agent 定义 |
| `src/tools/AgentTool/loadAgentsDir.ts` | Agent 定义加载和解析 |
| `src/tools/AgentTool/agentToolUtils.ts` | 工具过滤、结果最终化、进度追踪 |
| `src/utils/forkedAgent.ts` | `createSubagentContext()` 上下文隔离 |
| `src/utils/worktree.ts` | Git worktree 创建/删除 |
| `src/constants/tools.ts` | 工具 Allow/Deny 列表 |
| `src/tasks/LocalAgentTask/LocalAgentTask.tsx` | Agent 任务生命周期管理 |
| `src/utils/model/agent.ts` | Agent 模型选择逻辑 |
