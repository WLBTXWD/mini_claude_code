# Phase 3：日志与追踪源码研究和重构设计

> 研究日期：2026-07-16  
> Claude Code 源码范围：`/src` 本地快照  
> Mini 对应模块：新增 `observability/`，接入 Runtime、Agent、Tool、History、Subagent  
> 状态：Verified

## 1. 研究目标

建立一套默认本地、结构化、可关联且安全的诊断系统。一次失败的用户请求，应仅通过项目内 trace 文件判断问题发生在模型、压缩、工具、历史持久化还是子 Agent 阶段。

本阶段不以复刻 Claude Code 的远程分析平台为目标，也不记录完整 prompt、thinking、工具输入或结果。

## 2. 源码索引

| 文件 | 关键符号 | 作用 | 状态 |
|---|---|---|---|
| `/src/utils/debug.ts` | `logForDebugging`、debug writer | 人类可读调试文本、级别、过滤和 flush | 已读 |
| `/src/utils/debugFilter.ts` | `parseDebugFilter` | debug 分类包含/排除过滤 | 已读 |
| `/src/utils/log.ts` | `logError`、`ErrorLogSink` | 轻量错误入口、内存队列、延迟挂载 sink | 已读 |
| `/src/types/logs.ts` | `SerializedMessage`、`Entry` | transcript 元数据；与诊断日志分离 | 已读 |
| `/src/services/api/logging.ts` | `logAPIQuery/Error/SuccessAndDuration` | API 成败、耗时、token 和 span 收口 | 已读 |
| `/src/utils/telemetry/events.ts` | `logOTelEvent` | 带 session 属性和单调序号的结构化事件 | 已读 |
| `/src/utils/telemetry/instrumentation.ts` | `initializeTelemetry` | OTLP exporter、资源、flush/shutdown | 已读 |
| `/src/utils/telemetry/sessionTracing.ts` | interaction/model/tool spans | 嵌套 span 生命周期和并发关联 | 已读 |
| `/src/utils/telemetry/betaSessionTracing.ts` | detailed attributes | 内容去重、截断、hash 和隐私开关 | 已读 |
| `/src/utils/telemetry/perfettoTracing.ts` | Chrome Trace events | 本地时间线、未闭合 span 清理、容量上限 | 已读 |
| `/src/utils/telemetry/bigqueryExporter.ts` | metrics exporter | 远程指标转换和关闭语义 | 已读 |
| `/src/utils/telemetry/pluginTelemetry.ts` | twin-column privacy | 用户定义名称的原始/脱敏双列设计 | 已读 |
| `/src/utils/telemetry/skillLoadedEvent.ts` | `logSkillsLoaded` | 有界字段的技能事件 | 已读 |

## 3. Claude Code 完整调用链

```text
用户输入
  -> processTextPrompt
     -> 生成 prompt.id
     -> startInteractionSpan
     -> user_prompt event（内容默认 REDACTED）
  -> API claude.ts
     -> startLLMRequestSpan，保留显式 span 句柄
     -> stream / retry / fallback
     -> logAPIError 或 logAPISuccessAndDuration
     -> endLLMRequestSpan(原句柄)
  -> toolExecution
     -> startToolSpan
     -> permission wait / execution 子 span
     -> tool_result event
     -> endToolSpan
  -> query 完成 / telemetry shutdown
     -> endInteractionSpan
     -> forceFlush + shutdown（带超时）
```

同时存在四条不同用途的数据路径：

1. debug 文本：给人直接阅读，可按级别和分类过滤。
2. error sink：进程早期错误先排队，sink 初始化后落盘。
3. event/metric：低基数结构化分析数据，可能远程导出。
4. span/Perfetto：嵌套耗时、并发关联和时间线。

Transcript 是会话事实，不属于上述诊断出口。Claude Code 明确分离 transcript、debug log、error log 和 telemetry。

## 4. 核心状态与所有权

| 状态 | Claude Code 所有者 | Mini 目标所有者 | 生命周期 |
|---|---|---|---|
| debug writer | 模块级 writer | 不单独实现 | 进程 |
| event sequence | telemetry events 模块 | `LocalTracer` | Runtime/session |
| interaction span | AsyncLocalStorage | `LocalTracer` 的 ContextVar | 单 query |
| model/tool span | 显式 Span + active map | 显式 `TraceSpan` | 单操作 |
| exporter/provider | telemetry bootstrap | 单一 JSONL writer | Runtime/session |
| trace summary | 多个远程/本地后端 | `LocalTracer.diagnostic_summary()` | Runtime/session |

## 5. 正常、失败、取消与并发

### 正常流程

事件有递增 sequence；span start/end 共享 span ID，并记录 parent span、duration、status 和少量结构化属性。模型只记录 model、消息数、token、TTFT/总耗时和是否包含工具调用。

### 失败流程

Claude Code 在 API 成功和失败入口统一结束 LLM span。Mini 同样要求所有关键 span 在 `finally`/上下文管理器中闭合；异常记录类型和脱敏后的短消息，然后继续抛给业务层处理。

### 取消与进程退出

Claude Code 为 exporter 设置 flush/shutdown 超时，并为 Perfetto 未闭合 span 写入 `incomplete`。Mini 使用同步追加、逐行 flush，降低崩溃丢失窗口；Runtime 关闭时再写关闭事件并关闭文件句柄。

### 并发

Claude Code 已明确记录：并行 LLM 请求必须把 `startLLMRequestSpan()` 返回的具体句柄传回结束函数，否则按“最近 span”查找会关联错误。Mini 不提供最近-span fallback；每个并发操作只能结束自己的 `TraceSpan`。

## 6. 隐私与安全

- prompt、thinking、工具输入和工具输出默认不写入 trace，只写长度和计数。
- API Key、Authorization、password、secret、access/refresh token 等字段递归脱敏。
- 即使敏感值出现在普通字符串中，也识别 `sk-*` 和 Bearer token 并替换。
- 字符串属性有长度上限，错误消息只保留短文本，不默认记录 traceback。
- 不实现远程上报；所有 trace 默认写入项目 `.traces/`。
- Trace 与 History 分开；不能把 transcript 当诊断事件重复落盘。

## 7. Claude Code 的关键设计思想

1. **按用途分层**：人类 debug、错误、分析事件、span、transcript 不是同一种数据。
2. **显式 span 关联**：并发操作必须持有自己的句柄。
3. **事件有顺序**：时间戳不足以稳定还原同毫秒内的事件，需单调 sequence。
4. **默认不记录内容**：内容日志必须显式开启，且截断、hash、去重。
5. **日志不能破坏业务**：sink/exporter 错误被隔离，关闭有超时或同步兜底。
6. **容量有边界**：内存错误列表、Perfetto events 和 stale spans 都有上限或清理策略。

## 8. 对 Claude Code 架构的取舍

### 保留

- interaction -> model/tool/subagent/history 的父子关系。
- 显式 span 句柄、单调 sequence、结构化属性和确定性关闭。
- 内容默认脱敏、长度/计数优先、错误不影响主流程。

### 简化

- 单一 JSONL 本地出口，不引入 OpenTelemetry、OTLP、BigQuery 或 Perfetto。
- 不实现 debug 分类语法；使用 `trace_level` 做最小级别过滤。
- 不保留 active span 全局 map、WeakRef、TTL interval；Python ContextVar 加上下文管理器即可保证所有权。
- 不实现 prompt/tool schema hash 去重，因为 Mini 默认完全不写这些正文。

### 改进

- Claude Code 的 `sessionTracing.ts` 同时维护 AsyncLocalStorage、WeakRef map、strong map 和 legacy 最近-span fallback，复杂且存在误关联风险。Mini 只允许显式句柄闭合。
- Trace writer 和 Runtime 同生命周期，不使用模块单例；测试、子 Agent 和多 session 不共享隐式状态。
- 关键业务调用点写有解释“为什么”的注释，避免把追踪逻辑藏在巨型 logging 函数中。

## 9. Mini 设计

### 配置

```yaml
trace_enabled: true
trace_level: info  # debug | info | warning | error
```

环境变量 `MINI_CLAUDE_CODE_TRACE_ENABLED`、`MINI_CLAUDE_CODE_TRACE_LEVEL` 可覆盖配置文件。默认启用、本地写入、`info` 级别。

### TraceEvent

每行一个 JSON 对象，包含：

- `timestamp`、`sequence`、`level`、`event`
- `session_id`、`trace_id`
- `span_id`、`parent_span_id`
- `kind`：`event | span_start | span_end`
- `duration_ms`、`status`
- `attributes`：已递归脱敏的有界结构化字段

### 模块职责

- `observability/tracing.py`：`LocalTracer`、`TraceSpan`、JSONL writer、summary。
- `observability/redaction.py`：递归脱敏和截断。
- `AppRuntime`：创建/切换/关闭 tracer，包围 query 根 span。
- `AgentLoop`：model、compact、history flush spans。
- `ToolOrchestrator`：每个 tool call 独立 span。
- `SubAgentRunner`：subagent span，并把同一 tracer 显式传给子 Agent。

### 事件层级

```text
query
├── model.request
├── compact
│   └── model.compact
├── tool
│   └── subagent
│       ├── model.request
│       └── tool
└── history.flush
```

## 10. 注释规范

- 为并发 span 句柄、ContextVar token reset、脱敏规则、flush/close 语义写原因注释。
- 为公开类和方法写 docstring，说明所有权与生命周期。
- 不注释显而易见的赋值、循环或测试断言。
- 注释必须描述当前约束，不保留无法验证的未来设计承诺。

## 11. 验收场景

- [x] 配置默认启用，并支持文件/环境变量覆盖和非法级别校验。
- [x] sequence 严格递增，span start/end ID 一致，父子关系正确。
- [x] 并发工具 span 不串线。
- [x] prompt、API key、Bearer token、工具输入和结果不出现在 trace。
- [x] 模型成功/空流/异常均有可定位的 model span。
- [x] compact、history flush、subagent 均进入 query trace。
- [x] tracer 写入失败不影响 Agent 主流程。
- [x] Runtime 关闭后文件可完整读取，summary 能指出最后失败阶段。
- [x] 全量离线测试无回归。

## 12. 实现映射

| Claude Code 思想 | Mini 文件/符号 | 测试 | 状态 |
|---|---|---|---|
| 结构化事件 + sequence | `LocalTracer.emit` | 顺序/级别过滤 | Verified |
| 显式并发 span | `TraceSpan` | parent/并发工具 | Verified |
| 本地诊断出口 | JSONL writer | 写入/关闭/失败隔离 | Verified |
| 内容默认脱敏 | `redact_value` | key/value secret | Verified |
| API 成败收口 | `AgentLoop._consume_model_stream` | success/empty/error | Verified |
| 生命周期所有权 | `AppRuntime` | clear/resume/close | Verified |

## 13. 暂不实现

- 远程 telemetry、OTLP exporter、metrics 和用户身份属性。
- 完整 prompt/tool 内容 opt-in；先坚持永不记录正文。
- Perfetto/Chrome Trace 格式和可视化 UI。
- 独立文本 debug log；结构化 JSONL 已满足当前诊断目标。
