# Claude Code Plan Mode 机制深度分析

> 基于 Claude Code 2.1.88 源码 (`src/`) 分析，为 Mini Claude Code 实现 Plan Mode 提供参考。

---

## 1. 概述

Plan Mode 是 Claude Code 中的一个核心机制，允许用户在让 AI 写代码之前，先让 AI 探索代码库、设计方案、获取用户批准。核心思想是：**大任务先规划再执行，避免浪费精力**。

Claude Code 中有两个 Plan Mode 相关的 Tool：
- `EnterPlanMode` — 进入规划模式
- `ExitPlanMode` — 退出规划模式（提交计划等待审批）

以及一个 `/plan` 斜杠命令供用户手动切换。

---

## 2. 架构全景

```
用户请求 "实现某功能"
       │
       ▼
┌──────────────────┐
│  Agent Loop       │  ← 主循环
│  (core/agent.py)  │
└──────┬───────────┘
       │ 每轮开始前
       ▼
┌──────────────────────────┐
│  Attachment System        │  ← 上下文注入
│  (attachments.ts)         │
│  - plan_mode 指令         │
│  - plan_mode_reentry     │
│  - plan_mode_exit         │
└──────┬───────────────────┘
       │ 注入到消息历史
       ▼
┌──────────────────┐
│  LLM 决定调用     │
│  EnterPlanMode   │
└──────┬───────────┘
       │ tool_use
       ▼
┌──────────────────────────┐
│  EnterPlanModeTool.call() │
│  1. 切换 permission mode  │
│  2. 返回 tool_result      │  ← 包含 plan mode 行为指南
│     (mapToolResult...)    │
└──────┬───────────────────┘
       │ mode = 'plan'
       ▼
┌──────────────────────────┐
│  Plan Mode 中             │
│  - 只能读取文件            │
│  - 只能编辑 plan file      │
│  - 探索代码库 + 设计方案   │
│  - 写入 plan file          │
└──────┬───────────────────┘
       │ 模型决定完成
       ▼
┌──────────────────────────┐
│  ExitPlanModeTool.call()  │
│  1. 读取 plan file        │
│  2. 恢复 prePlanMode      │
│  3. 返回 approved plan    │
└──────┬───────────────────┘
       │ mode 恢复
       ▼
┌──────────────────┐
│  开始编码实现     │
└──────────────────┘
```

---

## 3. 核心模块分析

### 3.1 Permission Mode 状态机

Plan Mode 本质上是 `toolPermissionContext.mode` 的一个状态值。

**模式状态** (`src/utils/permissions/PermissionMode.ts`):
```
'default'  → 正常模式，需要工具权限确认
'plan'     → 规划模式，只读+plan file
'auto'     → 自动模式，自动批准工具调用
'acceptEdits' → 接受编辑模式
'bypass'   → 完全绕过权限
```

**关键数据结构** (bootstrap/state.ts):
```typescript
toolPermissionContext: {
  mode: 'default' | 'plan' | 'auto' | ...,
  prePlanMode: 'default' | 'auto' | undefined,  // 进入plan前的模式
  // ... 其他权限规则
}
```

**模式切换逻辑** (`EnterPlanModeTool.ts:call()`):
1. 记录当前 mode 为 `prePlanMode`
2. 设置 mode 为 `'plan'`
3. 准备 plan mode 上下文 (`prepareContextForPlanMode`)

**模式恢复逻辑** (`ExitPlanModeV2Tool.ts:call()`):
1. 读取 `prePlanMode`
2. 恢复 mode 为 `prePlanMode` (或 `'default'`)
3. 设置 `hasExitedPlanMode = true`
4. 设置 `needsPlanModeExitAttachment = true` (触发退出通知)

---

### 3.2 EnterPlanModeTool

**文件**: `src/tools/EnterPlanModeTool/EnterPlanModeTool.ts`

**核心特征**:
- 无输入参数 (z.strictObject({}))
- `shouldDefer: true` — 始终在工具列表中可见
- `isReadOnly: true` — 标记为只读
- `isConcurrencySafe: true` — 可并发调用
- 在 agent 上下文中禁用 (子代理不能进入 plan mode)

**关键行为** (`call` 方法):
1. 拒绝子代理调用 (`context.agentId`)
2. 调用 `handlePlanModeTransition(currentMode, 'plan')`
3. 更新 AppState: 设置 mode='plan', 通过 `prepareContextForPlanMode` 准备上下文

**`mapToolResultToToolResultBlockParam`** — 核心! 这个函数不返回实际工具结果，而是返回**给模型的指令**:
```
"Entered plan mode. You should now focus on exploring...
DO NOT write or edit any files except the plan file..."

In plan mode, you should:
1. Thoroughly explore the codebase...
2. Identify similar features...
3. Consider multiple approaches...
4. Use AskUserQuestion if you need to clarify...
5. Design a concrete implementation strategy...
6. When ready, use ExitPlanMode to present your plan for approval
```

**Prompt** (`src/tools/EnterPlanModeTool/prompt.ts`):
- 详细的工具使用说明，包含何时应使用/不使用 EnterPlanMode 的指南
- 7种应该使用的情况 + 大量例子
- 3种不应该使用的情况

---

### 3.3 ExitPlanModeV2Tool

**文件**: `src/tools/ExitPlanModeTool/ExitPlanModeV2Tool.ts`

**核心特征**:
- 输入参数: `allowedPrompts` (可选) — 实现计划需要的 Bash 权限
- `shouldDefer: true`
- `isReadOnly: false` (因为会写入 plan file)
- `requiresUserInteraction: true` — 需要用户确认

**校验** (`validateInput`):
```typescript
if (mode !== 'plan') {
  return { result: false, message: 'You are not in plan mode...' }
}
```

**权限检查** (`checkPermissions`):
- 非 teammate: 询问用户 "Exit plan mode?"
- Teammate: 自动允许

**`call` 方法核心流程**:
1. 获取 plan 内容 (从 input 或从磁盘读取 `getPlan()`)
2. 如果用户编辑了 plan，同步写入磁盘
3. **Teammate 分支**: 发送 `plan_approval_request` 到 leader 的邮箱
4. **主流程**: 恢复 mode, 设置 flags
5. 返回 plan 内容 + 元信息

**`mapToolResultToToolResultBlockParam`**:
```
"User has approved your plan. You can now start coding..."

## Approved Plan:
<plan content>
```

---

### 3.4 Plan File 管理

**文件**: `src/utils/plans.ts`

**核心设计**:
- Plan 文件存储在 `~/.claude/plans/` 目录 (可配置)
- 文件名使用 **word slug**: `{slug}.md` (如 `velvet-phoenix-7.md`)
- slug 懒加载生成，缓存到 session
- 子代理: `{slug}-agent-{agentId}.md`

**关键函数**:

| 函数 | 用途 |
|------|------|
| `getPlanSlug(sessionId)` | 获取或生成 word slug |
| `getPlansDirectory()` | 获取并确保 plans 目录存在 |
| `getPlanFilePath(agentId?)` | 获取 plan 文件路径 |
| `getPlan(agentId?)` | 读取 plan 内容 |
| `copyPlanForResume(log, sessionId)` | 恢复会话时复制 plan |
| `clearPlanSlug(sessionId)` | /clear 时清除 slug |
| `persistFileSnapshotIfRemote()` | 远程会话时持久化 plan 快照 |

**Plan 恢复** (`recoverPlanFromMessages`):
- 从消息历史中恢复 plan (3种来源):
  1. ExitPlanMode tool_use input 中的 plan
  2. UserMessage 的 planContent 字段
  3. `plan_file_reference` attachment

---

### 3.5 Plan Mode 上下文注入 (Attachment 系统)

**文件**: `src/utils/attachments.ts`

Plan mode 指令通过 **attachment 系统** 注入到每轮对话的消息中。

**3 种 attachment 类型**:

| Type | 触发条件 | 频率 |
|------|---------|------|
| `plan_mode` | mode === 'plan' | 每轮(首次full，后续sparse每5轮一次full) |
| `plan_mode_reentry` | `hasExitedPlanMode` flag + plan file 存在 | 一次性 |
| `plan_mode_exit` | `needsPlanModeExitAttachment` flag | 一次性 |

**节流策略** (`getPlanModeAttachments`):
1. 检测 `hasExitedPlanModeInSession()` → 发送 `plan_mode_reentry` (一次性)
2. 计算距上次 `plan_mode` attachment 的轮数
3. 如果 < TURNS_BETWEEN_ATTACHMENTS → 跳过
4. 如果满足条件 → `plan_mode` attachment (full 或 sparse)
5. 每 5 个 attachment 发一次 full，中间发 sparse

**Full vs Sparse**:
- **Full**: 完整的 5-phase workflow 指令 (~90行)
- **Sparse**: 简短提醒 (~3行) "Plan mode still active..."

---

### 3.6 Plan Mode 工作流指令

**文件**: `src/utils/messages.ts` (`getPlanModeV2Instructions`)

**5-Phase 工作流** (默认):

```
Phase 1: Initial Understanding
  → 使用 Explore subagent 探索代码库
  → 最多 N 个并行 agent

Phase 2: Design
  → 使用 Plan subagent 设计方案
  → 最多 M 个并行 agent

Phase 3: Review
  → 审查 plan agent 的输出
  → 用 AskUserQuestion 澄清疑问

Phase 4: Final Plan
  → 写 plan file (唯一可编辑的文件)
  → 包含: Context, 推荐方案, 文件路径, 复用函数, 验证方法

Phase 5: Call ExitPlanMode
  → 提交 plan 等待审批
```

**Interview 工作流** (ant/internal):
```
循环:
  1. Explore (用 Glob/Grep/Read)
  2. Update plan file (增量写入)
  3. Ask the user (AskUserQuestion 工具)
直到 plan 完成 → ExitPlanMode
```

---

### 3.7 /plan 命令

**文件**: `src/commands/plan/plan.tsx`

**行为**:
1. **不在 plan mode**: 进入 plan mode
   - 有描述参数 → `onDone(msg, { shouldQuery: true })` (触发新查询)
   - 无参数 → 仅切换 mode
2. **已在 plan mode**:
   - 无 plan → 提示 "No plan written yet"
   - `/plan open` → 在编辑器中打开 plan file
   - `/plan` → 显示当前 plan 内容 + 编辑器提示

---

## 4. 简化后的 Mini 版本设计

对于 Mini Claude Code，我们只需要核心机制，去掉复杂功能：

### 需要实现的：

1. **Permission Mode 状态**: 在 SessionState 中增加 mode 字段
2. **EnterPlanModeTool**: 切换 mode + 返回指令
3. **ExitPlanModeTool**: 读 plan + 恢复 mode + 返回 plan
4. **Plan File 管理**: 创建/读取 plan file (简化版)
5. **Plan Mode 上下文注入**: 在 prompt_manager 中注入指令
6. **/plan 命令**: 切换 + 查看
7. **只读限制**: plan mode 下限制非只读工具

### 不需要实现的（Mini版范围外）：

- PlanSlug 缓存和复杂的 word slug 生成
- Plan 恢复 (resume/copyPlanForResume)
- Teammate/Swarm 集成 (plan_approval_request)
- Attachment 节流策略 (full/sparse 轮替)
- 多种 plan mode variant (Ant/external/Interview)
- Plan 文件快照 (远程会话)
- Auto mode 集成 (TRANSCRIPT_CLASSIFIER)
- 工具结果中的 UI 渲染

---

## 5. 关键设计洞察

### 5.1 `mapToolResultToToolResultBlockParam` 的妙用

这是 Claude Code 中最精巧的设计之一。`EnterPlanMode` 和 `ExitPlanMode` 的真实行为 (修改 mode) 发生在 `call()` 中，但**给模型的反馈不是在 `call()` 中返回的 data，而是在 `mapToolResultToToolResultBlockParam()` 中构造的**。

这样做的好处：
- `call()` 返回结构化的 data (给程序用)
- `mapToolResultToToolResultBlockParam()` 返回自然语言指令 (给模型用)
- 两条路径完全解耦

### 5.2 Attachment 系统作为"软注入"

Plan mode 指令不是硬编码在 system prompt 中的，而是通过 attachment 系统**动态注入**到每轮对话中。这意味着：
- 不在 plan mode 时，零开销
- 进入 plan mode 后，每轮自动提醒
- 支持节流 (不必每轮都发完整指令)
- 退出后一次性通知

### 5.3 只读工具 + Plan File 例外

Plan mode 的核心约束：
- 所有工具只读 (Read, Glob, Grep)
- **唯一例外**: Write/Edit 可以编辑 plan file
- 这通过 `mapToolResultToToolResultBlockParam` 中的指令实现 (软约束)，而非硬编码拦截

### 5.4 prePlanMode 恢复

退出 plan mode 时恢复到进入前的 mode，而不是总是回 `'default'`。这支持了组合使用场景 (如: auto mode → plan mode → 回 auto mode)。

---

## 6. 参考文件清单

| 源码文件 | 用途 |
|---------|------|
| `src/tools/EnterPlanModeTool/EnterPlanModeTool.ts` | EnterPlanMode 工具实现 |
| `src/tools/EnterPlanModeTool/prompt.ts` | 工具 prompt (使用指南) |
| `src/tools/EnterPlanModeTool/constants.ts` | 工具名常量 |
| `src/tools/ExitPlanModeTool/ExitPlanModeV2Tool.ts` | ExitPlanMode 工具实现 |
| `src/tools/ExitPlanModeTool/prompt.ts` | 退出工具 prompt |
| `src/tools/ExitPlanModeTool/constants.ts` | 退出工具名常量 |
| `src/utils/plans.ts` | Plan 文件管理 |
| `src/utils/planModeV2.ts` | Plan Mode V2 配置 |
| `src/utils/messages.ts` | Plan mode 工作流指令生成 |
| `src/utils/attachments.ts` | Attachment 系统 + plan_mode attachment |
| `src/utils/permissions/permissionSetup.ts` | 权限上下文设置 |
| `src/commands/plan/plan.tsx` | /plan 命令 |
| `src/bootstrap/state.ts` | AppState + plan mode transitions |
| `src/utils/permissions/PermissionMode.ts` | PermissionMode 类型定义 |
