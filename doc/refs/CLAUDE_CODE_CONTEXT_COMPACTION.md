# Claude Code 上下文压缩策略技术报告

本文分析 Claude Code 在 `src/query.ts` 及 `src/services/compact/` 下实现的上下文压缩策略。它的核心不是“历史太长就截断”，而是在每次模型调用前后重构模型真正需要看到的上下文：先移除低价值的大块内容，再尝试局部折叠，最后才用 LLM 生成摘要；压缩完成后，还会把继续工作必需的精确信息重新注入回来。

参考源码主要包括：

- `src/query.ts`
- `src/services/compact/autoCompact.ts`
- `src/services/compact/compact.ts`
- `src/services/compact/microCompact.ts`
- `src/services/compact/postCompactCleanup.ts`
- `src/utils/tokens.ts`
- `src/utils/context.ts`

## 1. 总体策略

Claude Code 的上下文管理可以概括为一条分层管道：

```text
完整会话历史
  -> 取最近 compact boundary 之后的有效视图
  -> 控制过大的 tool result
  -> snip / microcompact 清理低价值大块内容
  -> context collapse 局部折叠
  -> proactive autocompact 主动摘要压缩
  -> 调用主模型
  -> 如果真实 API 报 prompt-too-long，则 reactive compact 后重试
  -> 如果压缩成功，恢复最近文件、plan、skills、agent 状态等精确信息
```

这条管道体现了三个原则：

1. 能不摘要就先不摘要。摘要会丢失细节，所以先尝试更轻量的清理或折叠。
2. 工具结果是主要膨胀来源。Coding agent 的上下文常常不是被聊天撑爆，而是被 `Read`、`Bash`、`Grep`、`WebFetch` 等工具输出撑爆。
3. 压缩后不能只剩 summary。文件内容、plan mode、已调用 skill、后台 agent 状态等需要以结构化附件恢复，否则模型虽然知道“发生过什么”，却缺少继续工作的操作上下文。

## 2. query.ts 中的执行顺序

`src/query.ts` 是压缩管道的主调度点。一次 query 在真正调用模型前，大致会经历以下步骤：

```text
messagesForQuery = getMessagesAfterCompactBoundary(messages)
applyToolResultBudget()
snipCompactIfNeeded()
microcompact()
contextCollapse.applyCollapsesIfNeeded()
autocompact()
buildPostCompactMessages()
调用模型
prompt-too-long / media-too-large recovery
max_output_tokens recovery
```

其中最重要的分界线是：

- 模型调用前：主动降低上下文压力，属于 proactive 路径。
- 模型调用后：真实 API 已经失败，再做恢复，属于 reactive 路径。

## 3. compact boundary：模型视角不等于完整 transcript

Claude Code 会保留完整会话历史，但每次发给模型的未必是完整历史。`query.ts` 入口会先执行类似：

```ts
let messagesForQuery = [...getMessagesAfterCompactBoundary(messages)]
```

如果此前发生过 compact，模型只看到最近一次 compact boundary 之后的消息视图。旧历史已经由 summary 替代，不再直接进入模型上下文。

compact boundary 的作用是给本地历史管理提供明确边界：

- 标记这里发生过一次 compact。
- 记录触发类型，通常是 auto 或 manual。
- 记录压缩前 token 数。
- 记录压缩前最后一条消息的标识。

这让 Claude Code 可以同时做到：

- 本地仍可保留完整 transcript。
- 模型输入只携带压缩后的有效上下文。
- resume 或后续 query 不会反复把已压缩旧历史重新塞回模型。

## 4. tool result budget：先处理最容易膨胀的内容

在 microcompact 之前，`query.ts` 会先运行 `applyToolResultBudget()`，限制工具结果的总量或单个结果大小。这个步骤的设计重点是：工具输出在 coding agent 中非常容易成为最大 token 消耗来源。

常见高风险来源包括：

| 工具类型 | 膨胀原因 |
|---|---|
| `Read` | 大文件内容完整进入上下文 |
| `Bash` | 构建日志、测试日志、依赖安装日志很长 |
| `Grep` / `Glob` | 大量匹配结果 |
| `WebFetch` / `WebSearch` | 长网页或大量搜索结果 |
| `Edit` / `Write` | 文件 diff 或写入结果可能较长 |

这一步不是完整摘要，而是对显然低价值或过大的工具输出做预算控制。它排在 microcompact 前面，因为后续 cached microcompact 可能只基于 tool_use_id 或缓存编辑工作，不直接检查内容本身。

## 5. microcompact：低成本清理旧工具结果

`src/services/compact/microCompact.ts` 实现了 microcompact。它只处理一组 compactable tools，主要包括文件读写、shell、grep/glob、web fetch/search 等。

microcompact 有两条主要路径：

### 5.1 Cached Microcompact

在支持 cache editing 的环境中，Claude Code 尽量不直接改本地消息内容，而是通过 API 的 cache edits 删除服务端 prompt cache 中旧工具结果对应的内容。

这种方式的好处是：

- 减少后续输入成本。
- 尽量保留本地 transcript。
- 尽量不破坏 prompt cache 前缀。

它是成本意识很强的一层：上下文压缩不只是为了“放得下”，也是为了“更便宜、更稳定地继续跑”。

### 5.2 Time-based Microcompact

如果距离上一次主线程 assistant 消息已经很久，服务端 prompt cache 大概率已经冷掉，此时继续保护旧缓存意义不大。Claude Code 会触发 time-based microcompact，把旧工具结果内容替换为：

```text
[Old tool result content cleared]
```

它会保留最近 N 个 compactable tool results，清理更早的结果。代码里还特别避免 `keepRecent = 0` 导致“全部清空”的退化情况，至少保留最近一个结果。

time-based microcompact 的设计含义是：旧工具输出在当前工作现场之外时，完整保留的价值快速下降；用占位符说明“这里曾有工具结果”通常足够。

## 6. snip 和 context collapse：比 full summary 更温和的中间层

Claude Code 在完整 autocompact 之前还会尝试更轻量的上下文变换。

### 6.1 History Snip

`HISTORY_SNIP` 打开时，`query.ts` 会先调用 `snipCompactIfNeeded()`。snip 会移除或投影掉一部分历史，并把释放的 token 数传给 autocompact。

源码中特别提到：某些 token 估算可能仍来自保留 tail 中旧 assistant usage，因此 autocompact 阈值判断需要扣除 `snipTokensFreed`，否则会误以为上下文仍然超标。

### 6.2 Context Collapse

`contextCollapse.applyCollapsesIfNeeded()` 发生在 autocompact 之前。源码注释明确说明：如果 collapse 已经能把上下文降到 autocompact 阈值以下，就不需要 full compact，这样可以保留更细粒度的上下文，而不是把旧历史整体压成一个 summary。

可以这样理解：

- full compact：把旧历史总结成一段 summary。
- context collapse：把部分上下文折叠成更短视图，尽量保留结构。

这体现了 Claude Code 的一个关键偏好：不要过早进入不可逆的摘要压缩。

## 7. proactive autocompact：主动摘要压缩

当轻量清理仍不足以降低上下文压力时，Claude Code 会触发 autocompact。

### 7.1 触发阈值

`src/services/compact/autoCompact.ts` 中的核心计算是：

```text
reservedTokensForSummary = min(modelMaxOutputTokens, 20_000)
effectiveContextWindow = modelContextWindow - reservedTokensForSummary
autoCompactThreshold = effectiveContextWindow - 13_000
```

也就是说，它不是等上下文完全满了才压缩，而是提前预留两部分空间：

- summary 输出空间，最多 20,000 tokens。
- autocompact buffer，13,000 tokens。

这样做是因为 compact 本身也需要一次模型调用。如果当前上下文已经贴近模型上限，压缩请求自身也可能 prompt-too-long，反而无法生成 summary。

### 7.2 递归 guard

autocompact 不会在所有 query source 中触发。例如：

- `compact`
- `session_memory`
- 某些 context-collapse agent source

原因是这些调用本身就是为了压缩或管理上下文。如果让压缩 agent 自己又触发 autocompact，就可能出现死锁或递归压缩循环。

### 7.3 失败熔断

Claude Code 记录连续 autocompact 失败次数。连续失败达到 3 次后，会在本 session 中停止反复尝试主动压缩。

这是为了避免：

```text
尝试压缩 -> 失败 -> 下一轮又尝试 -> 再失败 -> 无限消耗 API
```

这类熔断对长会话非常重要，因为某些上下文状态可能已经不可恢复，比如压缩请求本身也一直 prompt-too-long。

## 8. compactConversation：完整压缩如何生成 summary

`src/services/compact/compact.ts` 中的 `compactConversation()` 是 full compact 的核心。

它大致执行以下流程：

1. 统计压缩前 token。
2. 运行 pre-compact hook。
3. 清理不适合送给 summarizer 的内容，例如图片、文档、会在压缩后重新注入的附件。
4. 构造 compact prompt。
5. 启动 compact agent 生成 summary。
6. 如果 compact 请求自身 prompt-too-long，截掉最旧的 API round 后有限重试。
7. 生成 compact boundary。
8. 生成 compact summary message。
9. 恢复 post-compact attachments。
10. 运行 SessionStart / PostCompact hooks。
11. 返回 `CompactionResult`。

compact agent 被限制为只输出文本 summary，不能调用工具。源码中有明确的“Tool use is not allowed during compaction”错误。这样可以避免压缩过程变成新的 agent loop。

## 9. Summary 需要保留什么

Claude Code 的 summary 不是普通聊天摘要，而是面向“继续完成当前工作”的工程状态摘要。

它需要覆盖：

- 用户的原始请求和真实意图。
- 当前任务目标和成功条件。
- 已经读过、改过、创建过的文件。
- 关键代码片段、函数名、路径、接口。
- 重要技术概念、库、框架、模式。
- 遇到过的错误和修复方式。
- 用户后续反馈或方向修正。
- 未完成任务。
- 压缩发生前正在做什么。
- 下一步如果存在，必须直接服务于最近的用户请求。

这个 summary 的读者是未来的模型调用，不是人类用户。因此它强调可恢复工作现场，而不是讲故事式回顾。

## 10. buildPostCompactMessages：压缩后不只剩 summary

`buildPostCompactMessages()` 定义了压缩后的消息顺序：

```text
boundaryMarker
summaryMessages
messagesToKeep
attachments
hookResults
```

这里的 `attachments` 是 Claude Code 压缩策略里非常关键的一层。summary 适合承载“发生过什么”，但不适合承载所有精确上下文。比如模型刚读过一个文件，如果只在 summary 里写“读过 app.py”，下一轮模型仍不知道文件具体内容。

因此 `compact.ts` 会恢复多类信息。

### 10.1 最近文件恢复

`createPostCompactFileAttachments()` 会根据 `readFileState` 选择最近访问文件：

- 最多恢复 5 个文件。
- 每个文件最多 5,000 tokens。
- 总预算 50,000 tokens。
- 如果保留 tail 中已经有相同 Read 结果，就跳过，避免重复注入。

它不是简单使用旧缓存内容，而是通过 FileReadTool 重新读取文件，保证内容较新并经过正常校验。

### 10.2 Plan 文件和 Plan Mode

如果当前 session 有 plan 文件，会创建 plan attachment。若用户处于 plan mode，还会注入 plan mode attachment，保证压缩后模型仍遵守 plan mode 的工作方式。

这解决了一个很实际的问题：压缩可能吃掉之前注入的 mode instructions，如果不恢复，模型会在压缩后“忘记自己还在 plan mode”。

### 10.3 Invoked Skills

如果本 session 调用过 skills，Claude Code 会恢复 skill attachment。它会：

- 按最近调用排序。
- 每个 skill 最多 5,000 tokens。
- skill 总预算 25,000 tokens。
- 截断时保留 skill 文件开头，因为使用说明通常在前部。

这说明 Claude Code 不把 skill 内容完全交给 summary，而是把规范性操作指南作为结构化上下文恢复。

### 10.4 Async Agent 状态

如果存在后台 agent，压缩后会恢复它们的状态，包括：

- task id
- 描述
- running / completed / error 状态
- progress summary 或错误信息
- output file path

这样模型不会因为压缩忘记已经启动过的后台任务，也不会重复派发相同任务。

### 10.5 Deferred Tools 和 MCP Instructions

压缩会吃掉之前的 delta attachments，因此 Claude Code 会重新广播 deferred tools、agent listing、MCP instructions 的增量上下文，确保压缩后的第一轮仍知道当前可用工具和外部服务说明。

## 11. Reactive Compact：真实 API 报错后的补救

即使 proactive autocompact 没有触发，真实 API 仍可能返回 prompt-too-long。原因包括：

- 本地 token 估算不精确。
- 系统提示、工具 schema、用户上下文、附件等最终请求内容比估算更大。
- 媒体内容或文档内容触发服务端限制。

`query.ts` 的 streaming loop 会对可恢复错误做 withheld 处理：先不立即展示给用户，而是在当前请求结束后尝试恢复。

恢复顺序大致是：

1. 如果启用了 context collapse，先 drain 已 staged 的 collapses。
2. 如果仍失败，尝试 reactive compact。
3. reactive compact 成功后，用 post-compact messages 替换当前 state。
4. `continue` 回到 query loop 开头，重试当前请求。
5. 如果恢复失败，才把错误展示给用户并退出。

这一层让 Claude Code 在真实上下文超限时仍有一次自动“缓一口气”的机会。

它也有防死循环机制：`hasAttemptedReactiveCompact` 会记录本轮是否已经尝试过 reactive compact。如果压缩后仍然 prompt-too-long，就不再无限重试。

## 12. Max Output Tokens Recovery

上下文压缩解决的是输入太长，另一个相关问题是输出达到 `max_output_tokens`。

`query.ts` 对 max output tokens 也有恢复路径：

- 如果可以提升输出上限，先把当前请求用更大的 output token cap 重试一次。
- 如果仍达到上限，会注入一条 meta user message，要求模型直接续写、不要道歉、不要复述。
- 有恢复次数限制，避免无限续写循环。

虽然这不是上下文压缩本身，但它和长任务连续执行密切相关：输入侧用 compact 保持可调用，输出侧用续写 recovery 保持任务不断裂。

## 13. Prompt Cache 成本意识

Claude Code 的压缩策略和 prompt cache 紧密绑定。它不只关心“能不能放进上下文窗口”，还关心“这样处理会不会破坏缓存、增加成本”。

几个明显例子：

- compact agent 尽量复用主线程 prompt prefix。
- cached microcompact 使用 cache edits，而不是总是直接改本地消息。
- time-based microcompact 只在 cache 大概率过期后直接清理内容。
- compact 后会通知 prompt cache break detection，避免把预期中的 cache read 降低误判成异常。
- 压缩后重置一些 cache baseline。

这说明 Claude Code 把长会话问题看成双重问题：

- 上下文窗口容量问题。
- 长上下文调用成本和缓存稳定性问题。

## 14. 错误处理和死循环防护

Claude Code 在压缩管道里有多处防护：

| 防护点 | 目的 |
|---|---|
| query source guard | 防止 compact/session_memory 这类内部 query 自己触发压缩 |
| consecutive failure circuit breaker | 防止 autocompact 失败后每轮反复消耗 API |
| reactive compact single attempt | 防止 prompt-too-long 后无限压缩重试 |
| compact request PTL retry | 压缩请求自身超限时，丢弃最旧 API round 后有限重试 |
| stop hook skip on API error | 防止错误响应又触发 stop hook 注入更多上下文形成循环 |
| media error recovery guard | 防止 oversized media 在 preserved tail 中反复触发同一错误 |

这些防护比压缩算法本身更重要。没有它们，长会话系统很容易进入“压缩失败 -> 注入错误或 hook -> 更长 -> 再失败”的循环。

## 15. 对 mini_claude_code 的启发

`mini_claude_code` 当前已经有简化版压缩器：token 估算、工具结果 microcompact、LLM summary、最近消息保留、最近文件恢复、连续失败熔断。和 Claude Code 相比，最值得继续学习的不是复杂功能，而是几个架构思想。

### 15.1 压缩是一条管道，不是一个 if

不要只做：

```text
if tokens > limit:
    summarize(history)
```

更好的简单版本是：

```text
准备请求
  -> 清理旧大工具结果
  -> 估算完整请求 tokens，包括 system prompt 和 tools
  -> 超阈值再做 LLM summary
  -> summary + 最近消息 + 最近文件恢复
  -> 调用模型
  -> 如果真实 prompt-too-long，压缩一次并重试
```

### 15.2 resume 必须理解压缩边界

如果运行时只把 `state.messages` 替换为压缩结果，但历史 JSONL 仍完整保存旧 transcript，那么 resume 后可能又把旧历史完整加载回来，压缩效果就丢了。

因此 mini 版本应该至少有一个简单 compact snapshot 或 compact boundary：

- 本地完整历史可以保留。
- `get_messages_for_model()` 应该优先返回最近 compact snapshot 之后的模型视图。

### 15.3 手动 compact 应该真的触发压缩

Claude Code 区分 manual compact 和 auto compact。mini 版本中的 `/compact` 不必完整复刻 hooks，但至少应该做到：

- 设置下一轮强制压缩标志，或立即基于当前 session messages 压缩。
- 压缩后更新模型视图。
- 给用户显示压缩前后 message/token 概览。

### 15.4 post-compact restore 比 summary 更可靠

summary 适合保存“任务状态”，不适合保存“文件原文”。mini 版本应继续保留最近文件恢复，而且可以更精简：

- 恢复最近 3-5 个 read file。
- 每个文件限制固定字符数或 token 数。
- 如果 preserved tail 中已有同一文件内容，就不重复恢复。

### 15.5 Reactive compact 是体验兜底

本地估算永远不可能完全准确。mini 版本可以实现一个简单策略：

```text
try model call
except prompt_too_long:
    if not retried:
        compact messages
        retry once
    else:
        surface error
```

这会显著改善长会话临界点体验。

## 16. 一句话总结

Claude Code 的上下文压缩不是“删除旧消息”，而是持续维护一个适合下一次模型调用的工作视图：先清理低价值大块内容，再尽量局部折叠，最后才摘要旧历史；摘要后还要恢复继续工作所需的精确上下文，并用熔断和单次重试避免长会话在失败路径上自我放大。
