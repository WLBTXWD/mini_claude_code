# Claude Code 上下文管理深度技术解析

本文是一份面向“上下文管理专项研究”的源码级解析。它不只描述 Claude Code 有哪些压缩机制，还尽量回答这些问题：

- 具体处理哪些内容，不处理哪些内容？
- 阈值是多少，预算怎么计算？
- 同一类内容是截断、持久化、清空、折叠，还是交给 LLM 摘要？
- 为什么要按这个顺序执行？
- 哪些状态必须跨 turn / resume 保持稳定？
- 哪些地方是为了上下文窗口，哪些地方是为了 prompt cache 成本？

主要参考源码：

- `src/query.ts`
- `src/utils/toolResultStorage.ts`
- `src/constants/toolLimits.ts`
- `src/services/compact/autoCompact.ts`
- `src/services/compact/compact.ts`
- `src/services/compact/prompt.ts`
- `src/services/compact/microCompact.ts`
- `src/services/compact/apiMicrocompact.ts`
- `src/services/compact/timeBasedMCConfig.ts`
- `src/utils/collapseReadSearch.ts`
- `src/utils/tokens.ts`
- `src/utils/context.ts`

## 1. 整体模型：不是一个 compact，而是一组上下文视图变换

Claude Code 的上下文管理不是单一函数，而是多层策略叠加。可以按“破坏性从低到高”理解：

| 层级 | 机制 | 是否改写模型可见内容 | 是否调用 LLM | 主要目的 |
|---|---|---:|---:|---|
| 1 | compact boundary 切片 | 是 | 否 | 让模型只看最近压缩后的有效视图 |
| 2 | tool result per-tool persistence | 是 | 否 | 单个工具结果太大时落盘，只给预览 |
| 3 | tool result aggregate budget | 是 | 否 | 一批并行工具结果合并后过大时，挑最大结果落盘 |
| 4 | snip | 是 | 否 | 投影掉一部分历史，降低 autocompact 之前的压力 |
| 5 | microcompact | 是或 cache edit | 否 | 清理旧工具结果，尽量保留更近的工作现场 |
| 6 | context collapse / read-search collapse | 是 | 通常否 | 把连续读/搜/命令操作折叠成结构化摘要视图 |
| 7 | proactive autocompact | 是 | 是 | 主动把旧历史摘要成 compact summary |
| 8 | post-compact restore | 是 | 否 | 把 summary 不适合承载的精确信息补回去 |
| 9 | reactive compact | 是 | 是 | API 真实报 prompt-too-long 后补救并重试 |
| 10 | max output recovery | 是 | 否 | 输出到上限后续写，不属于输入压缩但属于长任务恢复 |

这套系统的核心判断是：上下文价值不是按时间均匀衰减的。旧聊天文本、旧工具输出、最近文件内容、plan mode、skill 指令、后台 agent 状态的价值和处理方式完全不同。

## 2. query.ts 中的实际管道顺序

每次进入主模型请求前，`query.ts` 会先构造一个模型视图：

```text
messagesForQuery = getMessagesAfterCompactBoundary(messages)
applyToolResultBudget()
snipCompactIfNeeded()
microcompact()
contextCollapse.applyCollapsesIfNeeded()
autocompact()
```

然后才进入 streaming model call。模型调用结束后，如果最后一条 assistant 是被暂存的 recoverable error，则进入：

```text
context collapse drain
reactive compact
max_output_tokens recovery
stop hooks
tool loop continuation
```

顺序很关键：

- `applyToolResultBudget` 在 microcompact 前：因为 cached microcompact 只看 tool_use_id，不检查内容；先做内容替换不会干扰 cached microcompact。
- `context collapse` 在 autocompact 前：如果局部折叠已降到阈值以下，就避免 full summary。
- reactive compact 在 API 错误后：它依赖真实服务端错误，而不是本地估算。

## 3. Token 估算：优先相信最近 API usage，再估算新增消息

`src/utils/tokens.ts` 中的 `tokenCountWithEstimation()` 是阈值判断的核心。

它不是从头遍历所有消息做粗估，而是：

1. 从后往前找最近一个带真实 `usage` 的 assistant 消息。
2. 使用真实 usage 作为锚点：
   - `input_tokens`
   - `cache_creation_input_tokens`
   - `cache_read_input_tokens`
   - `output_tokens`
3. 再估算该响应之后新增的消息。

为什么这么做？

- 完整重估容易不准，尤其是工具 schema、cache token、server rendering。
- 最近 API usage 是服务端真实计数。
- 但工具调用后会追加 tool_result，所以必须估算“usage 之后新增的上下文”。

代码还处理了并行工具调用的特殊情况：streaming 时一个 assistant response 可能拆成多个 assistant 记录，且共享同一个 message id。`tokenCountWithEstimation()` 会从最后一个 usage-bearing assistant 往前找到同 response id 的第一个 sibling，避免漏算夹在多个 assistant fragment 之间的 tool_result。

## 4. Tool Result Budget：最值得细看的机制

用户问得最关键的点在这里：Claude Code 不是“所有工具输出都截断”，而是分两层、按工具和按 wire-level user message 做预算。

### 4.1 第一层：单个工具结果超过阈值就持久化到磁盘

入口在 `src/utils/toolResultStorage.ts`：

- `processToolResultBlock()`
- `processPreMappedToolResultBlock()`
- `maybePersistLargeToolResult()`

处理方式：

```text
tool result content
  -> 如果为空，替换成 "(ToolName completed with no output)"
  -> 如果含 image block，不处理，必须原样发给 Claude
  -> 计算 content size
  -> 如果 size <= threshold，原样保留
  -> 如果 size > threshold，完整内容写入 tool-results/<tool_use_id>.txt/json
  -> 模型只收到 <persisted-output> 包裹的路径 + 2KB 预览
```

关键数字：

| 常量 | 值 | 含义 |
|---|---:|---|
| `DEFAULT_MAX_RESULT_SIZE_CHARS` | 50,000 | 单工具结果默认持久化阈值 |
| `MAX_TOOL_RESULT_TOKENS` | 100,000 | 全局 token 上限估计 |
| `BYTES_PER_TOKEN` | 4 | byte 到 token 的粗估 |
| `MAX_TOOL_RESULT_BYTES` | 400,000 | 100K token * 4 bytes |
| `PREVIEW_SIZE_BYTES` | 2,000 | 持久化后给模型看的预览长度 |

阈值解析规则：

```text
如果工具声明 maxResultSizeChars = Infinity:
    永不持久化
否则如果 GrowthBook override 有该 toolName:
    使用 override
否则:
    min(tool.maxResultSizeChars, DEFAULT_MAX_RESULT_SIZE_CHARS)
```

所以很多工具虽然声明 `100_000`，实际会被系统默认 50,000 clamp 到 50K。例外是声明更低值的工具。

典型工具阈值：

| 工具 | 声明值 | 实际默认阈值 |
|---|---:|---:|
| `Read` | `Infinity` | 不进入持久化，靠自身 `maxTokens` 控制 |
| `Bash` | 30,000 | 30,000 |
| `PowerShell` | 30,000 | 30,000 |
| `Grep` | 20,000 | 20,000 |
| `McpAuth` | 10,000 | 10,000 |
| `WebFetch` | 100,000 | 50,000 |
| `WebSearch` | 100,000 | 50,000 |
| `Glob` | 100,000 | 50,000 |
| `Edit` / `Write` | 100,000 | 50,000 |
| 多数 Task / MCP / Skill / Config 工具 | 100,000 | 50,000 |

持久化后的模型可见内容形如：

```text
<persisted-output>
Output too large (...). Full output saved to: <path>

Preview (first 2 KB):
<前 2KB，优先在换行边界截断>
...
</persisted-output>
```

注意：它不是把内容截断丢弃，而是完整落盘，模型收到路径和预览。后续如果确实需要全部内容，可以通过读取该路径取回。

### 4.2 空工具结果也会被替换

如果 tool_result 内容为空、空白字符串、空数组，或者数组里只有空 text block，会替换成：

```text
(<toolName> completed with no output)
```

原因不是节省 token，而是避免某些模型在 prompt tail 遇到空 tool_result 后误判 turn boundary，输出空响应或 stop sequence。

### 4.3 含图片的工具结果不持久化

`hasImageBlock(content)` 为真时跳过持久化。原因是 image block 必须按多模态内容原样发送，不能写成磁盘路径让模型“自己看”。

这也解释了为什么 reactive compact 里有媒体错误专门恢复路径：普通文本压缩和媒体大小错误不是一类问题。

### 4.4 第二层：单条 wire-level user message 的聚合预算

单个工具结果不过大，不代表一轮并行工具结果不过大。例如 10 个并行工具各输出 40K，单个都低于 50K，但合并后就是 400K。

为此有 message-level aggregate budget：

| 常量 | 值 | 含义 |
|---|---:|---|
| `MAX_TOOL_RESULTS_PER_MESSAGE_CHARS` | 200,000 | 单个 API-level user message 中所有 tool_result 的聚合预算 |

入口：

- `applyToolResultBudget()`
- `enforceToolResultBudget()`

它按“最终 API wire message”分组，而不是按本地 message 数组分组。原因是 `normalizeMessagesForAPI` 会合并连续 user messages；并行工具结果在本地可能是多个 user message，最终发给 API 时会成为同一个 user message。

分组规则：

- user messages 中的 tool_result 会进入当前组。
- assistant message 通常打断组。
- progress / attachment / system 不打断，因为最终可能被过滤或合并。
- 同一个 assistant response 拆出来的多个 assistant fragment 不应打断同一组，代码用 seen assistant id 处理。

### 4.5 聚合预算只替换“fresh”结果，旧决策冻结

每个 conversation thread 有一个 `ContentReplacementState`：

```ts
{
  seenIds: Set<string>
  replacements: Map<string, string>
}
```

候选 tool_result 被分成三类：

| 类别 | 条件 | 处理 |
|---|---|---|
| `mustReapply` | 之前已经替换过 | 直接用 Map 中保存的相同 replacement 字符串 |
| `frozen` | 之前见过但没替换 | 永远不再替换 |
| `fresh` | 第一次见 | 可参与预算选择 |

为什么这么严格？

因为 prompt cache。某个 tool_result 第一次已经以完整内容进入模型，如果下一轮突然改成预览，会改变已缓存前缀，造成 cache miss。Claude Code 宁愿接受某些 frozen 内容超预算，也不在后续 turn 改变它的命运。

### 4.6 选择哪些 fresh 结果替换？

算法在 `selectFreshToReplace()`：

```text
remaining = frozenSize + sum(fresh sizes)
fresh 按 size 从大到小排序
for each largest fresh:
    if remaining <= limit: break
    select it for persistence
    remaining -= original size
```

也就是说：

- 只挑最大的 fresh tool_result。
- 直到“frozen + 剩余 fresh”估算低于 200K。
- 如果 frozen 自己已经超过 200K，不会动 frozen；只能等 microcompact 或后续 full compact。

这不是精确背包算法，因为 replacement 的实际大小要等落盘后才知道。源码注释说明，预览大约 2K，而进入此路径的结果通常远大于 2K，所以用“减掉原始 size”近似足够。

### 4.7 哪些工具会跳过聚合预算？

`query.ts` 传入了 `skipToolNames`：

```ts
new Set(
  toolUseContext.options.tools
    .filter(t => !Number.isFinite(t.maxResultSizeChars))
    .map(t => t.name),
)
```

也就是 `maxResultSizeChars = Infinity` 的工具会跳过。典型是 `Read`。源码解释：Read 的输出不应通过“把结果存成文件再让模型 Read”来管理，那是循环；Read 应该靠自己的 `maxTokens` 边界控制。

### 4.8 持久化记录如何跨 resume 保持一致？

新替换会被写入 transcript：

```ts
{
  kind: 'tool-result',
  toolUseId,
  replacement
}
```

注意保存的是 exact replacement string，而不是只保存路径。原因是后续代码模板、文件大小格式、路径布局变化都可能改变 replacement 字符串；如果 resume 后重新生成，会破坏 prompt cache 稳定性。

resume 时：

- 对加载到的 messages 收集所有 candidate tool_use_id。
- 全部加入 `seenIds`，冻结既有命运。
- 如果 transcript 有 replacement record，则恢复到 `replacements`。
- fork/subagent resume 还可从 parent state gap-fill inherited replacements。

## 5. Microcompact：旧工具结果的轻量清理

`src/services/compact/microCompact.ts` 的目标是：在 full compact 之前，尽量先清理旧工具结果。

### 5.1 可 microcompact 的工具

`COMPACTABLE_TOOLS` 包括：

- `Read`
- shell 工具
- `Grep`
- `Glob`
- `WebSearch`
- `WebFetch`
- `Edit`
- `Write`

这组工具共同特点是：输出容易大，且旧结果在多轮后通常只保留“曾经做过这个操作”的价值。

### 5.2 Time-based Microcompact

配置在 `timeBasedMCConfig.ts`：

| 字段 | 默认值 | 含义 |
|---|---:|---|
| `enabled` | `false` | 默认不开启 |
| `gapThresholdMinutes` | 60 | 距离最后主线程 assistant 超过 60 分钟触发 |
| `keepRecent` | 5 | 保留最近 5 个 compactable tool results |

触发条件：

- 配置启用。
- `querySource` 是主线程。
- 能找到上一次 assistant 时间戳。
- 当前时间距离上次 assistant 超过阈值。

处理逻辑：

```text
收集 compactable tool_use_id
keepSet = 最近 keepRecent 个
clearSet = 其他更旧的 id
把 clearSet 对应 tool_result.content 替换为:
    [Old tool result content cleared]
```

至少保留最近 1 个，因为 `slice(-0)` 会保留全部，且清空全部工作上下文也不合理。

这个机制背后的假设是：超过 60 分钟后服务端 prompt cache 基本过期，旧前缀要重写；既然要重写，不如先缩小旧工具结果。

### 5.3 Cached Microcompact

cached microcompact 使用 cache editing API 删除服务端缓存中的旧工具结果，而不是直接改本地消息。它按 tool_use_id 工作，不需要检查 tool_result 内容。

这种方式的重点不是“减少本地 transcript”，而是“在不破坏可恢复历史的前提下降低模型输入成本”。

如果 time-based microcompact 已经改写本地内容，就会 reset cached microcompact state，避免下一轮还试图对已不存在的服务端 cache entry 做 cache_edit。

## 6. API Context Management：把清理策略交给服务端

`apiMicrocompact.ts` 实现了 API 原生 context management 配置。

默认值：

| 常量 | 值 | 含义 |
|---|---:|---|
| `DEFAULT_MAX_INPUT_TOKENS` | 180,000 | 触发上下文编辑的输入 token 阈值 |
| `DEFAULT_TARGET_INPUT_TOKENS` | 40,000 | 清理后目标保留输入规模 |

策略类型包括：

- `clear_tool_uses_20250919`
- `clear_thinking_20251015`

工具结果清理：

```text
trigger: input_tokens >= 180_000
clear_at_least: 180_000 - 40_000 = 140_000 tokens
clear_tool_inputs: shell, Glob, Grep, Read, WebFetch, WebSearch
```

工具使用清理可通过 `USE_API_CLEAR_TOOL_USES` 开启，并用 `exclude_tools` 排除 edit/write/notebook edit 等工具。

thinking 清理：

- 如果有 thinking 且不是 redacted thinking，默认 keep `all`。
- 当 `clearAllThinking` 开启时，只保留最近 1 个 thinking turn。

这一层说明 Claude Code 同时存在客户端内容替换和服务端上下文编辑两条路线。

## 7. Context Collapse / Read-Search Collapse：局部折叠而不是全量摘要

源码包里可见的 `collapseReadSearch.ts` 负责把连续的 read/search 操作折叠成 summary group。它更偏 UI / renderable message 视图，但能看出 Claude Code 对“局部可折叠上下文”的建模方式。

可折叠对象包括：

- `Grep`
- `Glob`
- `Read`
- Bash search/read/list 类命令
- 部分 MCP search/read
- memory search/read/write
- hook summaries
- relevant memories attachments

折叠规则：

- 连续 search/read tool use 会进入同一 group。
- 对应 tool_result 也进入 group。
- assistant text 会打断 group。
- non-collapsible tool use 会打断 group。
- thinking、redacted thinking、attachment、system 不打断；如果 group 正在构造，会 defer 到 group 后。
- user message 中只要有非 collapsible tool_result，就打断 group。

折叠后的 group 不是简单“丢掉内容”，而是保留结构化统计：

- 搜索次数。
- 读取文件路径集合。
- 目录 listing 次数。
- Bash 命令次数。
- memory / team memory 操作次数。
- MCP server 名称。
- hook 总耗时。
- relevant memories。
- git commit / push / branch / PR 信息。

这体现了一个重要思路：很多工具操作的原始输出可以折叠，但“做过什么、读过哪些文件、搜过什么模式、产生了什么 Git 操作”要结构化保留。

## 8. Autocompact 阈值：提前给 summary 留空间

`autoCompact.ts` 中的阈值计算：

```text
reservedTokensForSummary = min(getMaxOutputTokensForModel(model), 20_000)
effectiveContextWindow = getContextWindowForModel(model) - reservedTokensForSummary
autoCompactThreshold = effectiveContextWindow - 13_000
```

关键数字：

| 常量 | 值 |
|---|---:|
| `MAX_OUTPUT_TOKENS_FOR_SUMMARY` | 20,000 |
| `AUTOCOMPACT_BUFFER_TOKENS` | 13,000 |
| `WARNING_THRESHOLD_BUFFER_TOKENS` | 20,000 |
| `ERROR_THRESHOLD_BUFFER_TOKENS` | 20,000 |
| `MANUAL_COMPACT_BUFFER_TOKENS` | 3,000 |
| `MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES` | 3 |

如果默认模型上下文是 200K，且 summary 预留 20K：

```text
effectiveContextWindow = 180K
autoCompactThreshold = 167K
```

所以它不是 200K 快满才压，而是 167K 左右就开始主动压缩。原因是 compact 请求本身也要放入当前上下文，还要生成一个可能很长的 summary。

如果模型支持 1M context，`getContextWindowForModel()` 可返回 1,000,000，但也可能被环境变量 `CLAUDE_CODE_MAX_CONTEXT_TOKENS` 限制。

## 9. Autocompact 触发前的 guard

`shouldAutoCompact()` 不只是判断 token 数。它会先排除：

- `DISABLE_COMPACT`
- `DISABLE_AUTO_COMPACT`
- 用户配置关闭 autoCompact
- `querySource === 'session_memory'`
- `querySource === 'compact'`
- 某些 context-collapse agent source
- reactive-only 模式
- context-collapse enabled 时主动 autocompact 被抑制

context-collapse enabled 时抑制 autocompact 的原因很有意思：collapse 自己在 90% 左右开始 commit、95% 左右阻塞式 spawn。如果 autocompact 在中间抢先运行，就会把 collapse 正准备保留的细粒度上下文直接压成 summary。

## 10. Autocompact 执行路径

`autoCompactIfNeeded()` 的核心流程：

```text
如果连续失败 >= 3:
    跳过
如果 shouldAutoCompact() 为 false:
    跳过
构造 recompactionInfo
先尝试 session memory compaction
如果成功:
    cleanup + reset summary state + notify compaction
否则:
    compactConversation(...)
成功:
    consecutiveFailures = 0
失败:
    consecutiveFailures += 1
```

`recompactionInfo` 会记录：

- 是否同一 chain 中再次压缩。
- 距离上次 compact 过了几个 turn。
- 上次 compact 的 turn id。
- 当前 autoCompactThreshold。
- querySource。

这些主要用于诊断“压缩后下一轮又触发压缩”的问题。

## 11. Compact Prompt：summary 是严格结构化的恢复文档

`prompt.ts` 中的 compact prompt 有几个细节。

### 11.1 强制 no-tools

prompt 最前面是强硬 no-tools preamble：

```text
CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.
```

还明确说工具调用会被拒绝，而且会浪费唯一 turn。尾部也再次提醒。原因是 compact agent 在 cache-sharing fork path 中可能继承父上下文的完整工具集；如果模型尝试调用工具，就没有 summary 输出，压缩失败。

### 11.2 analysis 会被剥离

prompt 要求输出：

```text
<analysis>...</analysis>
<summary>...</summary>
```

但 `formatCompactSummary()` 会把 `<analysis>` 整段删除，只保留 `<summary>` 并转成 `Summary:`。

也就是说 analysis 是为了提升 summary 质量的 scratchpad，不进入压缩后的上下文。

### 11.3 Full compact summary 九段结构

summary 必须包含：

1. Primary Request and Intent
2. Key Technical Concepts
3. Files and Code Sections
4. Errors and fixes
5. Problem Solving
6. All user messages
7. Pending Tasks
8. Current Work
9. Optional Next Step

特别强调：

- All user messages 必须列出所有非工具结果用户消息。
- Files and Code Sections 要包含文件名、代码片段、函数签名、编辑原因。
- Optional Next Step 必须直接服务于最近用户请求，不能漂回很旧的任务。
- 如果有下一步，要引用最近对话原文，避免任务解释漂移。

### 11.4 Partial compact 有两种语义

`partialCompactConversation()` 支持：

- `from`：保留 pivot 前的早期上下文，摘要 pivot 后的新近部分。这样 preserved prefix 有利于 prompt cache。
- `up_to`：摘要 pivot 前的早期上下文，保留 pivot 后的近期消息。summary 放在 kept recent messages 前面。

`up_to` 会过滤旧 compact boundary / old summary，避免 `findLastCompactBoundaryIndex` 被旧边界误导，把新 summary 丢掉。

## 12. compactConversation：完整压缩的实际步骤

`compactConversation()` 做的不只是调用 summarizer：

```text
1. preCompactTokenCount = tokenCountWithEstimation(messages)
2. 执行 PreCompact hooks，合并 custom instructions
3. 构造 compact prompt 和 summaryRequest
4. streamCompactSummary()
5. 如果 summary 是 PROMPT_TOO_LONG，truncateHeadForPTLRetry 后最多重试 3 次
6. 校验 summary 非空且不是 API error
7. 保存 readFileState 快照
8. 清空 readFileState / loadedNestedMemoryPaths
9. 并行生成 file attachments 和 async agent attachments
10. 补 plan / plan mode / invoked skills / deferred tools / agent listing / MCP instructions
11. 执行 SessionStart hooks
12. 创建 compact boundary
13. 创建 compact summary message
14. 估算 truePostCompactTokenCount
15. notify prompt cache break detection
16. reAppendSessionMetadata()
17. 可选写 reduced transcript segment
18. 执行 PostCompact hooks
19. 返回 CompactionResult
```

压缩请求自身 prompt-too-long 时，`truncateHeadForPTLRetry()` 会丢弃最旧 API round group，并插入 marker：

```text
[earlier conversation truncated for compaction retry]
```

最多 3 次。这个路径是有损的，但比用户卡死在无法 compact 的状态更好。

## 13. Post-compact restore：summary 承载状态，attachment 承载精确信息

`buildPostCompactMessages()` 顺序是：

```text
boundaryMarker
summaryMessages
messagesToKeep
attachments
hookResults
```

### 13.1 最近文件恢复

`createPostCompactFileAttachments()`：

| 参数 | 值 |
|---|---:|
| `POST_COMPACT_MAX_FILES_TO_RESTORE` | 5 |
| `POST_COMPACT_TOKEN_BUDGET` | 50,000 |
| `POST_COMPACT_MAX_TOKENS_PER_FILE` | 5,000 |

选择逻辑：

1. 从 `readFileState` 取最近读过的文件。
2. 排除不应恢复的文件。
3. 如果 preserved messages 中已经有该文件的 Read tool result，则跳过。
4. 按 timestamp 倒序，最多 5 个。
5. 重新调用 FileReadTool 生成 attachment，而不是直接用旧缓存。
6. 总 attachment token 不超过 50K。

这个设计说明：文件内容是继续 coding 的精确上下文，不能只靠 summary。

### 13.2 Plan 和 Plan Mode

如果有 plan 文件，创建 `plan_file_reference` attachment。

如果当前在 plan mode，创建 `plan_mode` attachment，字段包括：

- `reminderType: 'full'`
- 是否 subagent
- plan file path
- plan 是否存在

目的：压缩可能吃掉之前的 plan mode instructions，所以需要重新注入。

### 13.3 Skills

如果 session 调用过 skills，创建 `invoked_skills` attachment。

| 参数 | 值 |
|---|---:|
| `POST_COMPACT_MAX_TOKENS_PER_SKILL` | 5,000 |
| `POST_COMPACT_SKILLS_TOKEN_BUDGET` | 25,000 |

策略：

- 按最近调用排序。
- 每个 skill 截到 5K tokens。
- 总预算 25K。
- 保留文件开头，因为 skill 使用说明通常在头部。

### 13.4 Async Agent 状态

后台 agent 如果：

- 不是当前 agent。
- 不是 pending。
- 结果还没 retrieved。

则恢复 task attachment：

- task id
- description
- status
- running 时的 progress summary
- completed/error 时的 output 或 error
- output file path

防止模型压缩后忘记已经派发过任务。

### 13.5 Deferred tools / agent listing / MCP instructions

压缩会吃掉之前的 delta attachments，所以 compact 后重新从当前状态生成：

- deferred tools delta attachment
- agent listing delta attachment
- MCP instructions delta attachment

full compact 时用空 baseline，相当于重新公告完整可用状态；partial compact 时会扫描 `messagesToKeep`，只补 kept messages 没覆盖的增量。

## 14. Compact boundary 和 preserved segment relink

partial compact 或 reactive/session-memory 路径可能保留一段原始 messages。为了让磁盘上的 parentUuid 链能正确拼接，`annotateBoundaryWithPreservedSegment()` 会记录：

- `headUuid`
- `anchorUuid`
- `tailUuid`

语义：

- suffix-preserving：anchor 是最后一条 summary message。
- prefix-preserving：anchor 是 boundary 自己。

这是为了让 loader 在重建链时能把“summary 后接 preserved segment”拼起来，而不是被旧 parentUuid 打散。

## 15. Reactive compact：真实 API 失败后的单次补救

`query.ts` 在 streaming loop 中会暂存 recoverable errors，不立即展示：

- prompt-too-long
- media size error
- max_output_tokens

prompt-too-long 恢复顺序：

```text
if context collapse enabled and previous transition is not collapse_drain_retry:
    drain staged collapses
    continue
if reactiveCompact enabled:
    tryReactiveCompact(...)
    if success:
        messages = buildPostCompactMessages(compacted)
        hasAttemptedReactiveCompact = true
        continue
surface withheld error
return prompt_too_long
```

media error 不走 collapse drain，因为 collapse 不能 strip image/document；它直接尝试 reactive compact 的 strip/retry 路径。

关键 guard：

- `hasAttemptedReactiveCompact` 防止同一轮无限 reactive compact。
- 如果恢复失败，不运行 stop hooks，因为模型没有产生有效 response；运行 hook 可能注入更多上下文，造成错误循环。

## 16. Blocking limit：auto compact 关闭时的硬保护

当 auto compact 关闭时，Claude Code 仍会在接近上下文窗口时阻断：

```text
blockingLimit = effectiveContextWindow - 3,000
```

如果触发，会返回 prompt-too-long 类消息，并提示用户手动 `/compact`。

但它会跳过一些情况：

- 刚刚发生 compact。
- snip 已经释放 token。
- querySource 是 `compact` 或 `session_memory`。
- reactive compact / context collapse 能处理 413 的模式。

这是为了避免在“本来可以通过压缩恢复”的路径上提前死锁。

## 17. Max output tokens recovery：输出侧的长任务恢复

输入压缩解决 prompt 太长，输出恢复解决 response 被截断。

`MAX_OUTPUT_TOKENS_RECOVERY_LIMIT = 3`。

流程：

1. 如果启用了 capped default 且还没提升过，先把 max output tokens 提到 `ESCALATED_MAX_TOKENS = 64,000` 重试同一请求。
2. 如果仍 hit limit，则追加 meta user message：
   - 直接继续。
   - 不道歉。
   - 不 recap。
   - 如果正好中断在思路中间，就接着写。
   - 把剩余工作拆小。
3. 最多恢复 3 次。
4. 耗尽后才把错误交给用户。

这和上下文压缩配合，保证长任务在输入侧和输出侧都不容易断掉。

## 18. Prompt cache 是贯穿全局的隐含目标

Claude Code 很多看似复杂的状态设计，都是为了 cache stability。

典型例子：

- tool result replacement 一旦 seen 就冻结命运。
- replacement 保存 exact string，而不是重算。
- fork subagent clone parent replacement state。
- compact agent 尽量复用主线程 prompt cache。
- time-based microcompact 只在 60 分钟后 cache 大概率过期时直接改内容。
- compact / cache deletion 后 notify prompt cache break detection，避免误报。
- `sentSkillNames` 不在 compact 后重置，避免重新注入 4K 左右 skill listing 的纯 cache creation 成本。

所以 Claude Code 的上下文管理不是单纯“压 token”，而是在三个目标之间折中：

1. 不超上下文窗口。
2. 尽量保留继续工作的关键信息。
3. 尽量不破坏 prompt cache 和成本模型。

## 19. 可以抽象出的设计模式

如果把 Claude Code 的实现抽象成通用上下文管理架构，可以得到这些模式。

### 19.1 分类型处理上下文

| 上下文类型 | 适合的处理 |
|---|---|
| 旧自然语言对话 | LLM summary |
| 旧大工具输出 | 清空 / 持久化预览 / microcompact |
| 最近工具输出 | 保留原文 |
| 最近文件内容 | post-compact restore |
| mode / policy / skill | attachment 恢复 |
| 后台任务状态 | structured task attachment |
| thinking blocks | API clear_thinking 或保留最近 |
| 媒体内容 | strip / media-specific recovery |

### 19.2 决策稳定性比局部最优更重要

tool result budget 宁可让 frozen 内容超预算，也不在后续 turn 改变它。这是上下文管理系统很重要的现实原则：一旦内容进入 prompt cache，后续修改它的代价可能比节省 token 更高。

### 19.3 Summary 不是万能容器

Claude Code 明确把 summary 和 attachments 分工：

- summary：任务状态、意图、决策、错误、当前工作。
- attachments：文件原文、plan、skills、agent 状态、工具/MCP说明。

这比“把所有东西都总结到一段文字里”可靠得多。

### 19.4 Recovery 必须有熔断

所有恢复路径都要有上限：

- autocompact 连续失败 3 次熔断。
- compact request PTL 最多重试 3 次。
- reactive compact 同轮最多尝试一次。
- max output recovery 最多 3 次。

否则上下文管理本身会变成 token 消耗黑洞。

## 20. 对 mini_claude_code 的落地启发

如果在 `mini_claude_code` 中学习 Claude Code，不建议一次复刻所有高级功能。可以按收益排序：

1. 保留现有 LLM summary compact，但让 resume 能识别 compact snapshot / boundary。
2. 给 tool_result 做两层预算：
   - 单工具超过阈值落盘 + 2KB preview。
   - 单轮聚合超过 200K 时，挑最大的 fresh 工具结果落盘。
3. 给 replacement 决策加 `seenIds` 和 `replacements`，避免 resume 或后续 turn 改变已经发送过的内容。
4. 保留最近文件恢复，限制为 3-5 个文件、每个 5K token 左右。
5. 增加 reactive compact：真实 prompt-too-long 后压缩一次并重试。
6. 给 compact 失败、reactive retry、output recovery 都加次数上限。

最小可行链路：

```text
prepare messages
  -> apply per-tool result persistence
  -> apply per-message aggregate budget
  -> microcompact old tool results
  -> if estimated tokens > threshold: LLM compact
  -> post-compact restore recent files
  -> model call
  -> on prompt-too-long: compact once and retry
```

这套简单实现就已经学到了 Claude Code 的核心：按信息类型和生命周期管理上下文，而不是把所有历史当作同一种文本。
