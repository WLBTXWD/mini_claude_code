# Claude Code Auto-Compact 机制深入解析

> 基于源码 `src/services/compact/` 的完整分析，面向面试准备。

---

## 一、整体架构概览

Claude Code 的上下文管理是一个**多层防御体系**，auto-compact 是中间层（核心层）。从上到下：

```
┌─────────────────────────────────────────────────────┐
│  Layer 0: Micro-compact  (pre-request, 每次API调用前) │
│  - Time-based: 超过1小时不用，清理旧tool results       │
│  - Cached: 利用API cache_edits 清除tool results      │
├─────────────────────────────────────────────────────┤
│  Layer 1: Auto-compact  (每次loop迭代前)              │
│  - Session Memory compact (实验性, 优先尝试)          │
│  - API-based compact (fork agent 生成摘要)           │
├─────────────────────────────────────────────────────┤
│  Layer 2: Reactive compact  (prompt-too-long时触发)   │
│  - 捕获API返回的413/PTL错误                           │
│  - 紧急compact，丢弃最旧消息                           │
├─────────────────────────────────────────────────────┤
│  Layer 3: Circuit Breaker  (熔断保护)                 │
│  - 连续失败3次后停止尝试                               │
│  - 防止损坏的session无限循环重试                        │
└─────────────────────────────────────────────────────┘
```

调用时序（在 `src/query.ts` 主循环中）：

```
microcompact → context_collapse → autoCompact → (API call) → (reactive compact)
```

---

## 二、核心源文件及职责

| 文件 | 职责 |
|------|------|
| `autoCompact.ts` | 触发判定、阈值计算、熔断器、编排入口 |
| `compact.ts` | 核心compact实现：摘要生成、文件恢复、PTL重试、attachment重建 |
| `prompt.ts` | Compaction 用的 prompt 模板（9段结构化摘要） |
| `microCompact.ts` | 微压缩：time-based + cached 两种模式 |
| `timeBasedMCConfig.ts` | 基于时间间隔的微压缩配置（GrowthBook远程配置） |
| `apiMicrocompact.ts` | 服务端API context management strategies |
| `grouping.ts` | 按 API round 分组消息（边界是 assistant message.id） |
| `sessionMemoryCompact.ts` | Session Memory 替代传统compact（实验特性） |
| `postCompactCleanup.ts` | Compact后的缓存/状态清理 |
| `compactWarningState.ts` | Compact警告的UI状态管理 |

---

## 三、Token 阈值体系（关键！）

### 3.1 窗口大小计算

```typescript
// 有效上下文窗口 = 模型上下文窗口 - 输出预留
getEffectiveContextWindowSize(model):
  contextWindow = getContextWindowForModel(model)  // 200K / 1M
  // 可由 CLAUDE_CODE_AUTO_COMPACT_WINDOW 环境变量覆盖
  return contextWindow - min(maxOutputTokens, 20_000)
```

### 3.2 四级阈值

```typescript
// 魔法数字定义
AUTOCOMPACT_BUFFER_TOKENS    = 13_000  // autocompact触发缓冲
WARNING_THRESHOLD_BUFFER     = 20_000  // 警告阈值缓冲
ERROR_THRESHOLD_BUFFER       = 20_000  // 错误阈值缓冲
MANUAL_COMPACT_BUFFER        =  3_000  // 手动compact阻塞限制缓冲

// 实际阈值计算（以200K窗口为例）
effectiveWindow = 200_000 - 20_000 = 180_000

autocompactThreshold = 180_000 - 13_000 = 167_000  // ~93% — 触发autocompact!
warningThreshold     = 180_000 - 20_000 = 160_000  // ~89% — 显示警告
errorThreshold       = 180_000 - 20_000 = 160_000  // ~89% — 显示错误
blockingLimit        = 180_000 -  3_000 = 177_000  // ~98% — 阻塞用户输入
```

```
Token使用量递增 →
 ├─ 160K: isAboveWarningThreshold ─ 显示黄色警告
 ├─ 160K: isAboveErrorThreshold   ─ 显示红色错误
 ├─ 167K: isAboveAutoCompactThreshold ─ 🚀 触发auto-compact!
 └─ 177K: isAtBlockingLimit ─ 阻塞，必须手动/compact
```

### 3.3 环境变量覆盖

| 环境变量 | 作用 |
|----------|------|
| `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | 覆盖上下文窗口大小 |
| `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` | 按百分比覆盖触发阈值 |
| `CLAUDE_CODE_BLOCKING_LIMIT_OVERRIDE` | 覆盖阻塞限制 |
| `DISABLE_COMPACT` | 完全禁用compact |
| `DISABLE_AUTO_COMPACT` | 仅禁用auto-compact（手动仍可用） |

---

## 四、Auto-Compact 完整执行流程

### 4.1 触发判定 (`shouldAutoCompact`)

```
输入: messages, model, querySource, snipTokensFreed

Guard 检查:
  1. querySource === 'session_memory' → skip (避免fork死锁)
  2. querySource === 'compact'        → skip
  3. querySource === 'marble_origami'  → skip (CONTEXT_COLLAPSE模式下)
  4. isAutoCompactEnabled()           → 检查env var + user config
  5. REACTIVE_COMPACT feature flag    → 仅响应模式跳过
  6. CONTEXT_COLLAPSE feature flag    → collapse模式下跳过
  7. tokenCount >= autocompactThreshold → 真正判定
```

### 4.2 编排入口 (`autoCompactIfNeeded`)

```typescript
async function autoCompactIfNeeded(messages, context, cacheSafeParams, ...):
  // 1. 熔断器检查
  if consecutiveFailures >= 3 → return { wasCompacted: false }

  // 2. 判定是否需要compact
  if !shouldAutoCompact(...) → return { wasCompacted: false }

  // 3. 构建重压缩信息（用于遥测分析）
  recompactionInfo = { isRecompactionInChain, turnsSincePreviousCompact, ... }

  // 4. 优先尝试 Session Memory compact
  smResult = trySessionMemoryCompaction(...)
  if smResult → 成功! 清理状态, return

  // 5. 否则走API-based compact
  try {
    result = compactConversation(...)
    // 成功 → 重置lastSummarizedMessageId, 清理, return
  } catch (error) {
    // 失败 → 递增consecutiveFailures, 可能触发熔断
  }
```

### 4.3 核心压缩 (`compactConversation`)

```
Phase 1: 准备
  ├─ 计算 preCompactTokenCount
  ├─ 执行 PreCompact hooks (用户可自定义行为)
  ├─ 合并 hook 的自定义指令
  └─ 设置流模式为 'requesting'

Phase 2: 生成摘要 (streamCompactSummary)
  ├─ 优先: Forked Agent (共享主对话的prompt cache!)
  │   ├─ 设置 maxTurns=1, skipCacheWrite=true
  │   ├─ canUseTool = ()=>deny  (禁止工具调用)
  │   └─ 失败 → fallback
  └─ Fallback: 直接API流式调用
      ├─ stripImagesFromMessages()  (图片token太大)
      ├─ stripReinjectedAttachments()
      ├─ 只给 FileReadTool + ToolSearchTool
      ├─ thinking: disabled
      └─ PTL重试: 最多3次, 每次truncateHead丢弃最旧的API轮次

Phase 3: 后处理
  ├─ formatCompactSummary(): 剥离<analysis> → 保留<summary>
  ├─ 清空 readFileState cache
  ├─ 生成 boundaryMarker (标记compact边界)
  ├─ 创建 summaryMessages (用户消息, isCompactSummary=true)
  └─ 计算 truePostCompactTokenCount

Phase 4: 重建上下文 (attachments)
  ├─ createPostCompactFileAttachments()  最多5个最近文件, 总预算50K tokens
  ├─ createAsyncAgentAttachmentsIfNeeded()  后台agent状态
  ├─ createPlanAttachmentIfNeeded()         plan文件
  ├─ createPlanModeAttachmentIfNeeded()      plan模式指令
  ├─ createSkillAttachmentIfNeeded()         已调用的skills (每skill 5K, 总预算25K)
  ├─ getDeferredToolsDeltaAttachment()       重新声明工具
  ├─ getAgentListingDeltaAttachment()        重新声明子Agent
  └─ getMcpInstructionsDeltaAttachment()     重新声明MCP

Phase 5: 清理
  ├─ processSessionStartHooks('compact')  重新加载 CLAUDE.md 等
  ├─ executePostCompactHooks()
  ├─ reAppendSessionMetadata()
  ├─ notifyCompaction()  重置prompt cache检测基线
  └─ markPostCompaction()
```

### 4.4 PTL (Prompt-Too-Long) 重试机制

当 compact 请求自身也触发 prompt-too-long 时（大型session的极端情况）：

```typescript
MAX_PTL_RETRIES = 3

// truncateHeadForPTLRetry():
// 1. 按API round分组消息
// 2. 计算tokenGap = 需要释放的token数
// 3. 从最旧的group开始丢弃，直到覆盖gap
// 4. 至少保留1个group用于摘要
// 5. 在切点插入合成user消息保证API格式
```

---

## 五、Compaction Prompt 设计

### 5.1 两阶段生成

```
模型输出:
  <analysis>                    ← 草稿区，被剥离
    逐条分析每条消息...
    提取技术细节、代码片段...
  </analysis>

  <summary>                     ← 最终进入上下文的摘要
    1. Primary Request and Intent
    2. Key Technical Concepts
    3. Files and Code Sections  ← 含完整代码片段!
    4. Errors and fixes
    5. Problem Solving
    6. All user messages         ← 所有非工具结果的用户消息
    7. Pending Tasks
    8. Current Work              ← 精确描述正在做什么
    9. Optional Next Step        ← 含对话中的直接引用
  </summary>
```

### 5.2 关键设计决策

- **NO_TOOLS_PREAMBLE**: 在prompt最开始就强硬要求**纯文本输出**，因为Sonnet 4.6+ adaptive-thinking模型倾向于调用工具
- **analysis草稿机制**: `<analysis>`作为模型的思考草稿纸，提升摘要质量但不增加上下文开销
- **verbatim引用**: 第9段要求直接引用对话原文，防止任务理解漂移
- **transcriptPath**: 摘要中包含完整对话记录路径，需要时可回查

### 5.3 Partial Compact 变体

| 方向 | 场景 | Prompt差异 |
|------|------|-----------|
| `from` | compact选中消息之后的内容 | "RECENT portion of conversation" |
| `up_to` | compact选中消息之前的内容 | "placed at start of continuing session" |

---

## 六、Micro-Compact（微压缩层）

Micro-compact 在每次 API 调用**之前**运行，比 auto-compact 更轻量。

### 6.1 Time-Based 模式

```typescript
// 触发条件:
gapMinutes >= 60  // 距离上次assistant消息超过60分钟
// → 服务端prompt cache已过期 → 无论如何都要重写 → 先清理

// 行为:
// 保留最近 N 个 compactable tool results
// 其余 tool result content → "[Old tool result content cleared]"
// 保留 tool_use 结构，只清空结果内容
```

支持的 compactable 工具：
- `FILE_READ_TOOL_NAME`
- `SHELL_TOOL_NAMES`
- `GREP_TOOL_NAME`
- `GLOB_TOOL_NAME`
- `WEB_SEARCH_TOOL_NAME`
- `WEB_FETCH_TOOL_NAME`
- `FILE_EDIT_TOOL_NAME`
- `FILE_WRITE_TOOL_NAME`

### 6.2 Cached 模式 (Ant内部)

利用 Anthropic API 的 `cache_edits` 功能，在**不破坏 prompt cache** 的前提下删除 tool results。这是更优的方案：
- 追踪已注册的 tool results
- 达到阈值时通过 cache_edits 删除旧结果
- 不需要修改本地消息内容
- 只在主线程运行（子agent不参与）

---

## 七、Session Memory Compaction（实验性）

一种**无API调用**的 compact 方案：

```
传统 Compact:   messages → fork agent → summary → replace messages
SM Compact:     messages → 从磁盘读session_memory → 复用已有summary → replace messages
```

**流程**：
1. 等待 session memory 提取完成
2. 读取磁盘上的 `session_memory` 文件
3. 如果内容为空/模板 → fallback到传统compact
4. 根据 `lastSummarizedMessageId` 确定哪些消息已被覆盖
5. 保留 `minTokens`(10K) ~ `maxTokens`(40K) 的最近消息
6. 调整切点以保证 tool_use/tool_result 成对（不破坏API协议）
7. 构建 CompactionResult（与传统compact相同的输出格式）

**优势**：无需额外API调用，节省成本+延迟
**限制**：需要 Session Memory 功能已开启且有实际内容

---

## 八、Circuit Breaker（熔断器）

```typescript
MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES = 3

// 背景: 当context"不可恢复地"超过限制(如超大文件)时,
// 每次turn都尝试compact → 每次都失败 → 浪费API调用
// BQ数据: 1,279 sessions有50+次连续失败(最高3,272次)
//         每天浪费约250K API调用

// 实现:
consecutiveFailures: 每次失败+1, 成功重置为0
达到3 → 该session后续所有turn跳过autocompact
```

---

## 九、Post-Compact 上下文重建

Compaction 后必须重建以下上下文（否则模型"失忆"）：

| 重建内容 | 预算限制 | 实现 |
|---------|---------|------|
| 最近读取的文件 | 最多5个, 总50K tokens | `createPostCompactFileAttachments()` |
| 已调用的Skills | 每skill 5K, 总25K tokens | `createSkillAttachmentIfNeeded()` |
| Plan文件 | 无限制 | `createPlanAttachmentIfNeeded()` |
| Plan模式指令 | 无限制 | `createPlanModeAttachmentIfNeeded()` |
| 后台agent状态 | 无限制 | `createAsyncAgentAttachmentsIfNeeded()` |
| 工具集声明 | 按需 | `getDeferredToolsDeltaAttachment()` |
| Agent列表 | 按需 | `getAgentListingDeltaAttachment()` |
| MCP指令 | 按需 | `getMcpInstructionsDeltaAttachment()` |
| CLAUDE.md等 | 完整 | `processSessionStartHooks('compact')` |

---

## 十、与 query.ts 主循环的集成

```typescript
// src/query.ts 主循环伪代码
while (true) {
  // 1. Micro-compact (每次API调用前)
  microcompactResult = await deps.microcompact(messagesForQuery, ...)

  // 2. Context Collapse (如果启用)
  if (CONTEXT_COLLAPSE) { projectCollapsedContext() }

  // 3. Auto-compact (如果token超过阈值)
  { compactionResult } = await deps.autocompact(
    messagesForQuery, toolUseContext, cacheSafeParams,
    querySource, tracking, snipTokensFreed
  )
  if (compactionResult) {
    // 重建消息列表: boundary + summary + keep + attachments + hooks
    messagesForQuery = buildPostCompactMessages(compactionResult)
    // 重置tracking
    tracking = { compacted: true, turnCounter: 0, turnId: uuid() }
  }

  // 4. 调用API
  stream = queryModel(messagesForQuery, ...)

  // 5. 如果API返回prompt-too-long → Reactive Compact

  // 6. turnCounter++ (追踪compact后的turn数，用于重压缩分析)
  if (tracking?.compacted) tracking.turnCounter++
}
```

---

## 十一、面试要点总结

### 11.1 这个系统解决了什么问题？

LLM的上下文窗口有限（200K/1M tokens），长对话会超出窗口 → API返回 `prompt_too_long` 错误。Auto-compact 在**达到窗口限制前**主动压缩对话历史。

### 11.2 为什么需要多层机制？

| 层级 | 解决的问题 |
|------|-----------|
| Micro-compact | tool results 占据大量token，清除旧结果可释放空间 |
| Auto-compact | 核心压缩机制，用AI总结替代原始消息 |
| Reactive compact | 防漏网之鱼——如果上述都没阻止PTL，最后的紧急手段 |
| Circuit breaker | 防止不可恢复的session无限重试，浪费API调用 |

### 11.3 关键技术亮点

1. **Prompt Cache 共享**: Fork agent 复用了主对话的系统提示词+工具定义+前缀消息的缓存 → 大幅降低 cache_creation 成本
2. **两阶段摘要**: `<analysis>`草稿+`<summary>`正式 → 提升质量但不增加上下文
3. **PTL自愈**: compact请求自身也可能超限 → 3次重试+逐次丢弃旧消息
4. **Session Memory替代方案**: 无额外API调用的compact → 更快更便宜
5. **API协议保护**: `adjustIndexToPreserveAPIInvariants` 确保切点不破坏 tool_use/tool_result 配对
6. **去重优化**: 重建attachments时跳过已被preserved messages包含的内容

### 11.4 可配置性

- 环境变量覆盖各阈值
- GrowthBook远程配置实验参数
- Hooks机制（PreCompact/PostCompact）允许用户注入自定义行为
- `autoCompactEnabled` 用户设置开关

### 11.5 代码质量体现

- **死代码消除**: `feature()` 包裹的特性在外部build中DCE
- **循环依赖处理**: `grouping.ts` 独立拆分, `truncateHeadForPTLRetry` 提取为纯函数
- **熔断器模式**: 防止级联失败
- **遥测埋点**: 每个阶段都有 `logEvent` 用于线上监控分析
