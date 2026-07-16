# Phase 2：Agent、Tool 与 History 源码研究和重构设计

> 研究日期：2026-07-16  
> Claude Code 源码范围：`/src` 本地快照  
> Mini 对应模块：`core/agent.py`、`tools/`、`history/store.py`、`core/runtime.py`  
> 状态：Verified

## 1. 研究目标

本阶段要稳定一次完整 Agent 回合：准备请求、消费模型流、构造消息、执行工具、持久化、判断是否继续。重点不是复制 Claude Code 的文件结构，而是理解它为并发、权限、工具结果关联、压缩恢复和进程中断解决了哪些问题。

## 2. 源码索引

| 文件 | 关键符号 | 作用 | 状态 |
|---|---|---|---|
| `/src/query.ts` | `query`、`queryLoop`、`State` | Agent 回合状态机和 compact/tool continuation | 已读 |
| `/src/QueryEngine.ts` | `QueryEngine.submitMessage` | 会话级状态、提前持久化、flush、恢复 | 已读 |
| `/src/Tool.ts` | `Tool`、`ToolUseContext`、`buildTool` | 工具契约和默认能力 | 已读 |
| `/src/tools.ts` | `assembleToolPool`、`getTools` | 单一工具池装配、过滤和去重 | 已读 |
| `/src/services/tools/toolOrchestration.ts` | `runTools` | 安全批次划分和并发调度 | 已读 |
| `/src/services/tools/StreamingToolExecutor.ts` | `StreamingToolExecutor` | 工具流式到达时的提前调度 | 已读 |
| `/src/services/tools/toolExecution.ts` | `runToolUse`、`checkPermissionsAndCallTool` | 验证、权限、执行、错误结果映射 | 已读 |
| `/src/services/tools/toolHooks.ts` | `runPreToolUseHooks`、`runPostToolUseHooks` | Hook 与权限决策合并 | 已读 |
| `/src/utils/sessionStorage.ts` | `recordTranscript`、`insertMessageChain`、`buildConversationChain` | JSONL transcript、链、compact 边界和 sidechain | 已读 |
| `/src/utils/sessionStoragePortable.ts` | portable transcript loaders | 大文件增量加载和 compact 截断 | 已读 |

## 3. 完整调用链

```text
用户输入
  -> QueryEngine.submitMessage：加入内存并在请求前持久化 user
  -> query/queryLoop：以不可变参数 + 跨轮次 State 运行
  -> microcompact / auto compact / blocking check
  -> 模型流：收集 assistant 文本与 tool_use
  -> transcript 持久化 assistant
  -> runTools / StreamingToolExecutor
       -> 从 ToolUseContext.options.tools 查找工具
       -> schema + tool validation
       -> PreToolUse hooks
       -> permission decision
       -> tool.call
       -> PostToolUse / failure hooks
       -> 为每个 tool_use 生成带原 ID 的 tool_result
  -> tool_result 持久化并加入下一轮消息
  -> 有 tool_use 则替换 State 继续；否则完成并 flush
```

Claude Code 不信任模型返回的 `stop_reason` 来判断工具续轮，而以实际存在的 `tool_use` block 为准。缺失工具、验证失败、权限拒绝、异常和取消都必须产生相关联的 `tool_result`，避免消息链失效。

## 4. 核心状态与所有权

| 状态 | Claude Code 所有者 | Mini 目标所有者 | 生命周期 |
|---|---|---|---|
| 会话 messages、usage、read cache | `QueryEngine` | `AgentLoop` | 单会话 |
| 单次 query 的 turn/context/compact 状态 | `queryLoop.State` | `AgentRunState` | 单次用户请求 |
| 可用工具集合 | Query 参数 / `ToolUseContext` | `ToolRegistry`，由 `AppRuntime` 注入 | Runtime |
| 权限规则 | permission context + `canUseTool` | `PermissionPolicy` | Runtime/Agent |
| transcript 写队列和每会话尾节点 | session storage project | `HistoryStore` | Runtime |
| 子 Agent transcript | sidechain 文件 | 独立 `HistoryStore(subagent_id=...)` | 子 Agent |

## 5. 正常、失败、取消与恢复

### 正常流程

模型产生工具调用时，先持久化 assistant tool-call 消息，再执行工具；工具结果保留 `tool_call_id`，加入模型上下文后继续下一轮。并发只发生在连续且明确声明安全的工具之间。

### 失败与取消

Claude Code 把工具错误转换为模型可见的 error result，而不是让整个 Agent Loop 崩溃。默认 `isConcurrencySafe=false`，工具无法解析或判断失败时也按不安全处理。Mini 保留这两个 fail-closed 语义。

### Resume / 进程重启

用户消息在模型请求前落盘，所以进程在请求中途退出时仍能恢复用户意图。compact boundary 是新链的根；加载时只恢复最后一个有效边界及其后的活动上下文。sidechain 不进入主链。

### 并发与竞态

Claude Code 旧编排器以完成/进度到达顺序产出并发结果；新版 StreamingToolExecutor 可以在模型仍流式输出时启动工具，并为上下文修改器、取消和 Bash 兄弟任务增加了复杂调度。Mini 当前只在完整 assistant 响应后执行工具，因此采用较简单的完成顺序队列，不复刻提前执行器。

## 6. 权限、安全与隐私

- 工具必须先完成 schema 和工具级验证，再做权限决策，最后调用。
- deny 的优先级高于 allow；权限拒绝仍返回相关联的错误 tool result。
- 默认工具既不是只读，也不允许并发；能力必须显式声明。
- 本阶段只实现 `allow / deny` 和只读模式，不实现交互式 `ask`、classifier、settings 规则语法和 hooks。
- 日志和 transcript 不记录 API Key；sidechain 保持独立文件。

## 7. 与其他系统的交互

- Prompt：每次模型请求读取当前活动 messages 和 registry schemas。
- Compact：成功后立即写入包含 post-compact snapshot 的边界，重启后不再展开旧上下文。
- Trace：工具开始、结果和权限拒绝继续沿用当前事件。
- Memory：继续通过 prompt/context 注入，不进入工具注册表。
- Subagent：显式继承筛选后的 registry 与 permission policy；history 仍走 sidechain。

## 8. Claude Code 的关键设计思想

1. **显式依赖胜过模块全局查找**：模型看到的工具和执行器能找到的工具必须是同一集合。
2. **状态机胜过递归续轮**：跨轮次状态集中在一个可替换的 State 中，终止条件明确。
3. **工具协议必须闭合**：每个 tool call 最终都有同 ID 的 result，失败也是协议结果。
4. **并发默认关闭**：只有工具自己声明安全才可并发，解析异常回退串行。
5. **持久化先于不可控工作**：用户输入先落盘，compact 边界在释放旧上下文前 flush。
6. **compact 是历史语义，不只是内存优化**：边界必须可持久化并能在恢复时截断旧链。

## 9. Mini 复刻决策：保留、简化、改进

### 必须保留

- Runtime 显式持有并注入工具集合与权限策略。
- fail-closed 并发和每个 tool call 的结果关联。
- 用户消息请求前持久化、compact 后可恢复、sidechain 隔离。
- 一次运行使用配置快照，工具续轮由实际 tool call 判断。

### 可以简化

- 暂不流式提前启动工具；完整收到 tool calls 后再编排。
- 暂不实现 Hook、MCP 输出改写、classifier 和交互式权限询问。
- compact boundary 直接保存 post-compact model-message snapshot；不复刻 Claude Code 为兼容多代 transcript 引入的 preserved segment relink 和 orphan DAG 修复。
- 不做 5MB 以上 transcript 的分块扫描优化，保留未来替换加载器的边界。

### 主动改进

- 不复制 `query.ts` 和 `toolExecution.ts` 的巨型函数。Mini 将请求准备、模型响应归一化、工具执行和持久化拆成可单测的小方法，同时只保留一个 Agent 状态机所有者。
- `PermissionPolicy` 独立于 Tool 基类，避免工具执行、配置规则和 UI 询问相互耦合。
- `ToolRegistry` 是不可变、拒绝重名的值对象；不保留模块级工具实例。
- History 使用每 session 尾节点，而不是 store 级单一 `_last_uuid`，允许一个 Runtime 安全管理多个 session。

## 10. Mini 设计

### 模块职责

- `tools/registry.py`：构造默认工具、去重、筛选、查找、生成 schema。
- `tools/permissions.py`：返回 allow/deny；提供默认允许策略、规则策略和只读策略。
- `tools/orchestrator.py`：分批、限流、完成顺序产出、协议错误归一化。
- `core/agent.py`：唯一的回合状态机，调用上述组件，不自己装配依赖。
- `history/store.py`：JSONL、每会话链尾、compact snapshot、resume。
- `core/runtime.py`：创建并注入长生命周期组件。

### 接口草案

```python
registry = ToolRegistry(tools)
registry.find(name)
registry.select(names)
registry.schemas(names)

decision = await permission_policy.check(tool, parsed_input, context)

async for update in orchestrator.run_tools(tool_calls, context):
    ...

history.write_compact_boundary(messages=post_compact_messages, session_id=...)
```

### 数据流

```text
AppRuntime
  -> ToolRegistry + PermissionPolicy + HistoryStore
  -> AgentLoop
       -> prepare active messages
       -> compact (optional) -> persist boundary snapshot
       -> LLM stream -> normalized assistant response
       -> persist assistant
       -> ToolOrchestrator(registry, policy)
       -> persist correlated results
       -> continue or complete
```

## 11. 验收场景

- [x] 无工具的普通回答完成并恢复一致
- [x] 单工具调用形成 assistant -> tool -> assistant 完整链
- [x] 未知工具、输入错误、执行异常均返回相同 tool call ID
- [x] 两个安全工具按完成顺序产出；不安全工具串行
- [x] 权限拒绝不调用工具，只读模式只允许显式只读工具
- [x] 注入 registry 后模型 schema 与执行查找完全一致
- [x] compact 后关闭并新建 HistoryStore，只恢复 snapshot 和边界后消息
- [x] 两个 session 交错写入时父链不串线
- [x] sidechain 不污染主历史
- [x] 全量离线测试无回归

## 12. 实现映射

| Claude Code 思想/机制 | Mini 文件/符号 | 测试 | 状态 |
|---|---|---|---|
| 显式工具池 | `tools.registry.ToolRegistry` | registry 注入/重名/筛选 | Verified |
| fail-closed 并发 | `Tool.is_concurrent_safe`、`ToolOrchestrator` | 串行与完成顺序 | Verified |
| 权限结果闭合 | `tools.permissions` | deny/read-only | Verified |
| compact 新根 | `HistoryStore.write_compact_boundary` | 重启恢复 | Verified |
| 会话级链尾 | `HistoryStore._session_tails` | 交错 session | Verified |
| 回合状态机 | `AgentLoop` helper methods | 端到端 scripted LLM | Verified |

## 13. 暂不解决的问题

- 交互式权限询问及规则持久化留到后续 Permission 阶段。
- StreamingToolExecutor 的模型流内提前执行、兄弟任务取消和 context modifier 排序暂不实现。
- transcript 大文件增量扫描和历史格式迁移暂不实现；当前 JSONL 规模达到瓶颈后再引入。
- Hook 系统只保留未来插入点，不在 Phase 2 增加空抽象。
