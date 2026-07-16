# Mini Claude Code LocalTracer 技术指南

> 适用范围：当前 Mini Claude Code 的 `observability`、`AppRuntime`、
> `AgentLoop` 与 `ToolOrchestrator` 实现  
> 文档目标：解释 Trace 的数据模型、运行机制、父子 Span、JSONL 格式、
> 隐私边界和排障方法

## 1. Tracer 解决什么问题

`LocalTracer` 是 Mini Claude Code 的本地运行诊断器。它不负责恢复对话，
也不是另一份聊天记录；它记录的是 Agent 执行过程中的结构化元数据，用来回答：

- 一轮用户请求总共花了多久？
- 一轮请求调用了几次模型和几个工具？
- 模型首个 token 返回用了多久，输入输出 token 分别是多少？
- 时间主要花在模型、工具、上下文压缩还是历史记录写盘？
- 某次模型、工具或压缩操作是否失败？
- 并发执行多个工具时，每个结果属于哪个调用？

Trace 文件默认写入：

```text
.traces/<session-id>.jsonl
```

会话历史则写入 `.mini_claude_code/<session-id>.jsonl`。二者职责不同：

| 数据 | 主要用途 | 是否用于恢复对话 |
|---|---|---:|
| History / Transcript | 保存用户、助手和工具消息 | 是 |
| Trace | 性能分析、调用关联和故障诊断 | 否 |

## 2. Trace、Span 和 Event

可以先使用下面的心智模型理解三个概念：

```text
Trace：一次 LocalTracer 实例产生的完整运行轨迹
└── Span：一个有开始、有结束、有耗时的操作区间
    └── Event：某个时间点发生的瞬时事件
```

一次包含工具调用的 Agent 请求可能形成这样的结构：

```text
Trace
└── query：处理一条真实用户消息
    ├── model.request：第一次调用模型
    ├── tool：执行工具 A
    ├── tool：执行工具 B
    ├── model.request：把工具结果交回模型
    └── history.flush：把会话历史写盘
```

### 2.1 Trace

`LocalTracer` 初始化时生成一个新的 `trace_id`。通常一个
`ActiveConversation` 持有一个 `LocalTracer`，两者生命周期一致。

需要特别注意：文件名使用的是 `session_id`，而不是 `trace_id`。如果程序退出后
重新恢复同一个 session，新 `LocalTracer` 会继续追加到原来的 JSONL 文件，但会
生成新的 `trace_id`，`sequence` 也会重新从 1 开始。因此：

- 一个 JSONL 文件代表一个 session 的本地诊断记录；
- 一个 JSONL 文件可能包含多个 trace run；
- 阅读文件时，应先按 `trace_id` 分组，再按 `sequence` 排序；
- 不能假设整个文件中的 `sequence` 永远单调递增。

Trace Viewer 正是按照 `trace_id` 将同一个文件拆分成多个 run。

### 2.2 Span

Span 表示一个持续了一段时间的操作，例如一次模型请求或一次工具调用。
每个 Span 都有唯一的 `span_id`，并在 JSONL 中产生两行记录：

```text
span_start：操作开始
span_end：操作结束
```

两行拥有相同的 `span_id`。`span_end` 额外包含耗时、状态以及执行期间补充的
属性，因此 Trace Reader 可以将它们配对成一个完整操作。

### 2.3 Event

Event 表示瞬时发生的事情，没有持续时间，也不需要 start/end 配对。
当前项目中的 `runtime.close` 就是普通 Event。

## 3. LocalTracer 的生命周期

Runtime 创建新 conversation 时，同时创建对应的 Tracer：

```text
AppRuntime
└── ActiveConversation
    ├── SessionState
    ├── AgentLoop
    ├── HistoryStore 引用
    └── LocalTracer
```

主要流程如下：

1. `AppRuntime._new_conversation()` 创建 `LocalTracer`。
2. 用户提交消息后，`AppRuntime.run_turn()` 打开根 `query` Span。
3. `AgentLoop` 在 query 内创建模型、压缩和历史写盘 Span。
4. `ToolOrchestrator` 为每个工具调用创建独立的 `tool` Span。
5. 一轮请求结束时关闭 `query` Span。
6. Runtime 关闭时写入 `runtime.close`，flush 历史记录，然后关闭 Tracer 文件。

`/clear` 和 `/resume` 会切换 conversation。旧 Tracer 会先完成必要的写盘并关闭，
新 conversation 再获得自己的 Tracer。

## 4. 一个 Span 是怎样工作的

典型用法是 Python 上下文管理器：

```python
with tracer.span("model.request", {
    "model": model,
    "message_count": len(messages),
}) as model_span:
    response = await call_model()
    model_span.add_attributes(
        input_tokens=response.input_tokens,
        output_tokens=response.output_tokens,
    )
```

### 4.1 进入 Span

执行 `__enter__()` 时，Tracer 会：

1. 使用单调时钟记录开始时间；
2. 将当前 Span 放入 `ContextVar`；
3. 写入一条 `kind=span_start` 的 JSONL 记录。

简化后的开始记录如下：

```json
{
  "event": "model.request",
  "kind": "span_start",
  "span_id": "0198362c94b54552",
  "parent_span_id": "c7427d80648f4da5",
  "attributes": {
    "model": "deepseek-v4-pro",
    "message_count": 3
  }
}
```

### 4.2 执行期间补充属性

操作完成后才能知道的指标通过 `add_attributes()` 添加，例如：

- 输入和输出 token；
- 是否产生工具调用；
- 输出长度；
- TTFT（Time To First Token，首 token 延迟）；
- 工具是否成功以及结果长度。

`span_start` 已经在进入上下文时写盘，因此新增属性主要出现在对应的
`span_end` 记录中。

### 4.3 正常结束

离开 `with` 时，`TraceSpan.close()` 会：

1. 使用单调时钟计算 `duration_ms`；
2. 写入同一 `span_id` 的 `span_end`；
3. 写入 `status=ok`；
4. 使用进入时保存的 ContextVar token 恢复父 Span。

简化后的结束记录如下：

```json
{
  "event": "model.request",
  "kind": "span_end",
  "span_id": "0198362c94b54552",
  "parent_span_id": "c7427d80648f4da5",
  "duration_ms": 3205.169,
  "status": "ok",
  "attributes": {
    "input_tokens": 5158,
    "output_tokens": 29,
    "ttft_ms": 2608.203
  }
}
```

### 4.4 失败结束

Span 有两种失败方式：

```python
span.fail("model stream ended without a final event")
```

或者让 `with` 内部直接抛出异常。`TraceSpan.__exit__()` 会捕获异常信息、标记
Span 失败，然后继续向外抛出原异常，不会吞掉业务错误。

失败的结束记录包含：

```json
{
  "kind": "span_end",
  "status": "error",
  "level": "error",
  "attributes": {
    "error_type": "Error",
    "error_message": "model stream ended without a final event"
  }
}
```

## 5. 父子 Span 如何建立

创建新 Span 时，`LocalTracer.span()` 会读取当前 `ContextVar` 中的活动 Span：

```text
新 Span.parent_span_id = 当前活动 Span.span_id
```

例如，Runtime 已经打开 `query`，Agent 又在其中打开 `model.request`：

```text
query span_id=q1
└── model.request span_id=m1 parent_span_id=q1
```

模型完成后关闭 `m1`，活动上下文恢复为 `q1`。随后执行工具：

```text
query span_id=q1
├── model.request span_id=m1 parent_span_id=q1
└── tool span_id=t1 parent_span_id=q1
```

### 5.1 为什么需要父子关系

父子关系提供以下能力：

1. **请求归属**：知道某次模型或工具调用属于哪一轮用户 query。
2. **还原 Agent Loop**：看出一轮请求经历了几次“模型 → 工具 → 模型”。
3. **故障定位**：从失败 query 继续下钻到具体失败的子 Span。
4. **性能分析**：判断总耗时主要发生在哪个子操作。
5. **并发隔离**：并发工具拥有不同 `span_id`，不会相互串线。

### 5.2 父子关系不是完整因果图

父子关系主要表示执行期间的上下文归属，不一定表示直接因果。

当前实现中，`model.request` 在工具开始执行前已经结束。因此工具 Span 的父亲是
`query`，而不是产生这次工具调用的 `model.request`。工具与模型结果之间还需要
通过 `tool_call_id` 关联。

### 5.3 父 Span 耗时是包含时间

`query.duration_ms` 包含内部模型、工具和历史写盘耗时，不能再把所有子 Span
简单相加到 query 上。并发工具还可能在时间上重叠，子 Span 耗时之和可能大于
真实经过时间。

## 6. 为什么使用 ContextVar 和显式 Span 句柄

多个工具可以通过 `asyncio.create_task()` 并发执行。普通全局变量只能保存一个
“当前 Span”，很容易出现下面的错误：

```text
工具 A 开始
工具 B 开始
工具 A 结束，却错误关闭了最近创建的工具 B Span
```

当前实现使用两层保护：

- `ContextVar`：异步任务继承 query 上下文，但每个任务可以维护自己的活动 Span；
- 显式 `TraceSpan` 句柄：每个 `with` 只能关闭自己创建的那个 Span。

关闭时使用 `ContextVar.set()` 返回的精确 token 进行 reset，而不是搜索
“最近的 Span”。这保证并发工具都是同一个 query 下互不干扰的兄弟节点。

## 7. JSONL 字段说明

JSONL 表示“一行一个 JSON 对象”。即使最后一次写入损坏，前面的行仍然可以
独立读取。

| 字段 | 含义 |
|---|---|
| `timestamp` | UTC ISO 8601 时间戳，方便和外部日志对齐 |
| `sequence` | 当前 LocalTracer 内严格递增的事件序号 |
| `level` | `debug`、`info`、`warning` 或 `error` |
| `event` | 操作或事件名称，例如 `query`、`model.request` |
| `kind` | `span_start`、`span_end` 或 `event` |
| `session_id` | 当前会话 ID，决定默认 Trace 文件名 |
| `trace_id` | 当前 LocalTracer 实例对应的运行 ID |
| `span_id` | 当前 Span ID；普通根外 Event 可以为空 |
| `parent_span_id` | 父 Span ID；根 Span为空 |
| `attributes` | 已脱敏的结构化诊断属性 |
| `duration_ms` | Span 耗时，仅 `span_end` 存在 |
| `status` | `ok` 或 `error`，仅 `span_end` 存在 |

时间戳用于展示绝对时间，`duration_ms` 使用单调时钟计算，不受系统时钟调整影响。
同一个 `trace_id` 内恢复顺序时，应优先使用 `sequence`。

## 8. 当前记录的 Span 和 Event

### 8.1 `query`

一条真实用户消息对应一个根 query Span。

开始时记录：

- `model`：当前模型；
- `user_message_length`：用户消息长度，不是原文；
- `resumed_message_count`：请求开始前已有多少条可见历史消息。

结束时补充：

- `reason`：`completed`、`model_error`、`prompt_too_long` 等；
- `turn_count`：Agent 内部模型迭代轮数。

### 8.2 `model.request`

表示一次普通流式模型请求。一轮 query 可以包含多个 model request。

记录内容包括：

- `model`；
- `message_count`；
- `tool_schema_count`；
- `input_tokens`、`output_tokens`；
- `has_tool_calls`；
- `output_length`；
- `ttft_ms`。

Tracer 不记录逐个 token 或每个 `text_delta`，只在 Span 结束时记录聚合指标。
如果流式响应结束却没有 `final` 事件，Span 会被标记为失败。

### 8.3 `tool`

每个工具调用拥有独立 Span，即使多个工具并发执行也不会共用 Span。

开始时记录：

- `tool_name`；
- `tool_call_id`。

结束时补充：

- `success`；
- `result_length`。

工具原始输入和输出不会写入 Trace。工具不存在或执行返回错误时，Span 被标记为
失败，但错误工具输出仍然不会直接写入属性。

### 8.4 `compact`

表示一次完整的上下文压缩操作，记录：

- `pre_message_count`；
- `pre_tokens`；
- `post_message_count`；
- `success`。

### 8.5 `model.compact`

上下文压缩需要调用模型生成摘要时，会在 `compact` 内创建
`model.compact` 子 Span：

```text
query
└── compact
    └── model.compact
```

记录模型、待压缩消息数和摘要输出长度。它与普通 `model.request` 分开，避免把
压缩请求误认为用户请求的一次普通推理。

### 8.6 `history.flush`

表示把内存中的会话历史写入磁盘。它可能发生在：

- query 正常结束；
- `/clear`；
- `/resume`；
- 显式 flush；
- Runtime 关闭。

属性可能是 `session_id`，也可能是 `reason=clear/resume/explicit/runtime_close`。

### 8.7 `runtime.close`

当前唯一的普通 Event，表示 Runtime 开始关闭。它是瞬时事件，没有
`duration_ms`；随后通常会出现一个 `reason=runtime_close` 的
`history.flush` Span。

## 9. 一份真实 Trace 的阅读示例

下面是一份两轮对话 Trace 的简化结构：

```text
第一轮 query：3211 ms
├── model.request：3205 ms
└── history.flush：0.34 ms

第二轮 query：32586 ms
├── model.request：4047 ms，返回工具调用
├── tool × 3
├── model.request：5031 ms，继续返回工具调用
├── tool × 3
├── model.request：3159 ms，继续返回工具调用
├── tool × 2
├── model.request：8529 ms，继续返回工具调用
├── tool × 2
├── model.request：11667 ms，生成最终回答
└── history.flush：0.36 ms
```

从这份结构可以直接得到：

- 第一轮没有工具调用，几乎全部时间花在模型请求；
- 第二轮进行了 5 次模型请求和 10 次工具调用；
- 工具多数只耗时几毫秒到几十毫秒；
- 第二轮的主要瓶颈是模型调用，尤其最后一次约 11.7 秒；
- 历史写盘不到 1 毫秒，不是性能问题；
- 所有 Span 状态都是 `ok`，没有运行错误。

## 10. 推荐的排查顺序

阅读一份 Trace 时，可以按以下顺序分析。

### 第一步：按 `trace_id` 分组

如果中间看到 `sequence` 又从 1 开始，先检查 `trace_id`。这通常表示同一 session
文件中追加了新的程序运行，而不是数据顺序损坏。

### 第二步：找到目标 `query`

查看：

- `duration_ms` 是否异常；
- `status` 是否为 `error`；
- `reason` 是完成、模型错误还是上下文过长；
- `turn_count` 是否异常偏大。

### 第三步：查看 query 的子 Span

- `model.request` 慢：检查总耗时和 `ttft_ms`；
- `tool` 慢：检查具体 `tool_name`；
- `compact` 慢：检查压缩前 token 和 `model.compact`；
- `history.flush` 慢：检查本地文件系统或缓冲写入。

### 第四步：检查模型循环

如果同一个 query 下有很多 `model.request`，通常说明模型反复调用工具。结合
`has_tool_calls`、`message_count` 和工具 Span，可以判断循环是否合理。

### 第五步：检查错误和未闭合 Span

`status=error` 表示操作明确失败。只有 `span_start`、没有对应 `span_end`，通常
表示进程被强制关闭、写盘中断或文件尾部损坏。

Trace Reader 不会因为一行损坏而放弃整个文件；它会跳过损坏行并保留诊断信息。
对于未闭合 Span，Viewer 会将其标记为 incomplete/unknown，并使用当前 run 最后
一个有效时间点估算展示区间。这个估算只用于可视化，不能当作精确耗时。

## 11. 隐私和安全边界

当前 Trace 坚持“元数据优先，不记录正文”：

- 不记录用户 prompt，只记录长度；
- 不记录 thinking；
- 不记录模型完整回复，只记录输出长度；
- 不记录工具输入；
- 不记录工具输出，只记录结果长度；
- 不记录完整 traceback；
- 错误消息会经过统一脱敏和长度限制。

`redact_value()` 会递归处理字典和列表：

- `api_key`、`authorization`、`password`、`secret`、access/refresh token 等
  敏感键替换为 `<REDACTED>`；
- 普通字符串中的 `sk-*` API Key 和 Bearer token 也会被识别；
- 字符串超过 512 个字符时会截断。

这降低了泄露风险，但 Trace 文件仍可能包含模型名称、工具名称、工具调用 ID、
错误类型和文件系统相关错误短消息。因此 `.traces/` 仍应当作为本地诊断数据
谨慎处理，不建议直接公开提交。

## 12. 写入可靠性和故障隔离

当前 Tracer 的可靠性目标是：普通业务异常不丢失已经产生的诊断事件，Trace
自身的文件系统错误不破坏 Agent 主流程。它适合本地开发和日常故障诊断，但不是
具有强持久化保证的审计日志系统。

### 12.1 一条事件的完整写入路径

核心代码位于
[`LocalTracer._record()`](../../observability/tracing.py) 和
[`LocalTracer._write()`](../../observability/tracing.py)：

```text
emit()/TraceSpan
    │
    ▼
LocalTracer._record()
    ├── 检查 enabled、closed 和 level
    ├── 获取线程锁
    ├── sequence += 1
    ├── 构造结构化 payload
    ├── 对 attributes 递归脱敏
    ├── 更新内存统计
    └── _write()
          ├── 懒创建 .traces 目录
          ├── 以 append 模式打开 JSONL
          ├── 写入一整行 JSON
          └── 立即 flush
```

Tracer 只有在第一次真正写入事件时才创建目录和打开文件。关闭 Trace 或所有事件
都被 level 过滤时，不会仅因为创建了 `LocalTracer` 就产生空文件。

### 12.2 append 和 JSONL 为什么更适合诊断日志

文件使用追加模式打开：

```python
self._handle = self.path.open("a", encoding="utf-8")
```

它不会重写已有 Trace，恢复同一个 session 后也可以在文件尾部追加新的
`trace_id`。JSONL 中每一行又是独立 JSON 对象：

```json
{"sequence": 1, "kind": "span_start", "event": "query"}
{"sequence": 2, "kind": "span_start", "event": "model.request"}
{"sequence": 3, "kind": "span_end", "event": "model.request"}
```

如果写第四行时进程终止，最后一行可能损坏，但前三行仍可解析。Trace Reader
逐行读取，损坏行只生成诊断信息，不会让整个文件失效。

一个更极端的边界是：某一行只写入一半就发生 I/O 错误，下一次启动后新的 JSON
可能直接追加到残缺内容后。这种情况下可能同时损失残缺行和下一条事件，但后续
完整换行后的记录仍可以继续读取。

### 12.3 每事件 flush 能保证什么

每次写入都会立即执行：

```python
self._handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
self._handle.flush()
```

这样在模型或工具突然失败时，已经开始的 Span 通常仍然可见。例如文件可能保留：

```text
span_start query
span_start model.request
```

即使没有对应 `span_end`，也能判断程序是在模型调用期间中断。

但是 `flush()` 和真正的磁盘持久化必须区分：

```text
Python 文件缓冲
    │ flush()
    ▼
操作系统文件缓存
    │ fsync()
    ▼
存储设备
```

当前实现没有调用 `os.fsync()`。因此它能较好地应对 Python 异常、模型或工具
失败、正常退出以及大部分普通进程崩溃，但不严格保证断电、操作系统崩溃或存储
设备缓存尚未落盘时的数据安全。

逐事件 `fsync()` 会提供更强保证，同时也会显著增加高频模型/工具 Span 的磁盘
同步成本。当前实现选择的是诊断可靠性与性能之间的轻量平衡。

### 12.4 线程锁保护了什么

`sequence` 更新、payload 构造和 `_write()` 位于同一个锁内：

```python
with self._lock:
    self._sequence += 1
    ...
    self._write(payload)
```

它在单个进程内保证：

- 文件写入顺序和 `sequence` 顺序一致；
- 两个工作线程不会把两行 JSON 相互穿插；
- sequence 自增和对应事件写入属于同一个临界区。

当前工具主要运行在单线程 asyncio 中，同步的 `_record()` 本来不会在中途切换
协程。这把锁主要为未来可能使用工作线程的工具保留安全边界。

它不提供：

- 多个进程同时写一个 session 文件时的跨进程锁；
- 网络文件系统上的追加原子性保证；
- `flush()`、`close()` 与另一个线程 `_write()` 之间的完整互斥。

当前单进程 CLI 中这些边界通常不会触发；如果未来引入跨线程关闭或多进程 Agent，
需要让 flush/close 使用同一把锁，或改用单独 writer task。

### 12.5 上下文管理器如何保证 Span 闭合

`TraceSpan` 通过 `with` 管理生命周期：

```python
with tracer.span("tool"):
    await execute_tool()
```

正常离开时自动写入 `status=ok` 的 `span_end`。如果业务代码抛出异常，
[`TraceSpan.__exit__()`](../../observability/tracing.py) 会：

1. 调用 `fail(exc)`；
2. 保存 `error_type` 和 `error_message`；
3. 写入 `status=error` 的 `span_end`；
4. 返回 `False`，让原异常继续向业务层传播。

因此：

```text
记录错误 ≠ 吞掉错误
```

Tracer 负责保留诊断证据，业务层仍负责处理异常。

有些失败不通过 Python 异常表达。例如模型流结束却没有 `final` 事件，Agent
返回 `model_error`，或者请求因为上下文过长返回 `prompt_too_long`。这些路径会
主动调用 `span.fail()`，从而让 model/query Span 正确显示为失败。

如果进程被强制终止，Python 没有机会执行 `__exit__()`，文件中就可能只有
`span_start`。不同退出方式的行为大致如下：

| 退出方式 | `finally` / `__exit__` 是否通常执行 |
|---|---:|
| 普通返回 | 是 |
| Python 异常 | 是 |
| `KeyboardInterrupt` | 通常是 |
| asyncio 任务取消 | 通常是 |
| `SIGTERM` | 取决于信号处理 |
| 强制结束进程 / `SIGKILL` | 否 |
| 断电 | 否 |

未闭合 Span 本身也是诊断信息：操作已经开始，但程序没有走到正常结束点。

### 12.6 Trace 写盘失败如何与业务隔离

`_write()` 只捕获可预期的文件系统错误：

```python
try:
    ...
    self._handle.write(...)
    self._handle.flush()
except OSError as exc:
    self._write_error = str(exc)
    self.enabled = False
```

例如目录无权限、磁盘已满、目标路径是目录或文件句柄失效时，Tracer 会：

```text
保存 write_error
→ enabled=False
→ 停止后续 Trace 写入
→ 不把 OSError 抛回 Agent
```

后续 `_record()` 在入口直接返回，避免每个事件反复触发相同 I/O 错误。写入失败
信息可以通过 `runtime.diagnostic_summary()` 查看。

测试
[`test_writer_failure_never_escapes_into_business_logic`](../../tests/test_tracing.py)
会故意把 Trace 路径指向目录，验证写入错误不会逃逸到业务逻辑，同时 Tracer 会
记录 `write_error` 并自动禁用。

这里的隔离不是“捕获所有异常”。非法 trace level、Tracer 自身程序错误，或者
脱敏/序列化阶段发生的非 `OSError` 仍可能传播。当前 attributes 由内部代码构造，
并先经过 JSON-safe 转换，因此风险较低。严格的保证是：

> 可预期的文件系统错误不会导致 Agent 失败。

没有粗暴捕获所有 `Exception`，是为了避免把 Tracer 的真实程序错误永久隐藏。

### 12.7 正常关闭路径

CLI 入口使用 `try/finally`：

```python
runtime = AppRuntime.create(config)
try:
    await repl_loop(runtime)
finally:
    await runtime.aclose()
```

因此 REPL 普通返回或抛出正常 Python 异常时，都会进入 Runtime 关闭流程：

```text
_closed = True
→ emit("runtime.close")
→ history.flush span
→ history.dispose()
→ tracer.close()
→ llm.aclose()
```

Runtime 和 Tracer 的 close 都是幂等的；重复关闭会直接返回，不会重复关闭文件或
LLM 客户端。`LocalTracer.close()` 会 flush、关闭文件句柄，并在 finally 中清空
handle。关闭后所有新事件都会被忽略。

### 12.8 关闭流程当前仍有一个薄弱点

当前 [`AppRuntime.aclose()`](../../core/runtime.py) 顺序执行：

```python
with self.tracer.span("history.flush"):
    self.history.dispose()

self.tracer.close()
await self.llm.aclose()
```

如果 `history.dispose()` 抛出异常：

- `history.flush` Span 会被标记为 error；
- 控制流会直接跳出 `aclose()`；
- `tracer.close()` 可能没有执行；
- `llm.aclose()` 也可能没有执行。

Trace 每行已经单独 flush，因此大部分诊断数据通常仍在，但文件和网络资源的
确定性关闭会变弱。更坚固的结构应使用多层 `try/finally`，保证一个资源关闭失败
不会阻止其他资源关闭：

```python
try:
    with tracer.span("history.flush"):
        history.dispose()
finally:
    try:
        tracer.close()
    finally:
        await llm.aclose()
```

`clear_session()` 和 `resume_session()` 也有类似边界：旧历史 flush 失败时，旧
Tracer 的后续关闭和 conversation 切换可能无法完整执行。

### 12.9 level 过滤导致的 end-only Span

当前实现还有一个容易误判的边界：

```python
tracer = LocalTracer(..., min_level="warning")

with tracer.span("model.request") as span:  # 默认 info
    span.fail("empty stream")
```

开始时 `span_start` 是 `info`，会被过滤；失败后 `span_end` 自动升级为 `error`，
又会被写入。最终文件中只有 end，没有 start。

Trace Reader 会把它标记为 incomplete，但这次缺少 start 并不是进程崩溃，而是
级别过滤造成的。测试
[`test_level_filter_and_error_summary`](../../tests/test_tracing.py)
验证了当前行为。

默认 `trace_level=info` 时，现有主要 Span 不会遇到这个问题。未来可以选择：

- Span 边界永远写入，level 只过滤普通 Event；
- 在内存中暂存被过滤的 start，结束变成 error 时补写；
- 让 Reader 区分 filtered start 和真正未闭合 Span。

### 12.10 内存统计与成功写入数量

当前 `_record()` 先更新：

```text
event_counts / error_count
```

然后调用 `_write()`。如果写入失败，summary 已经包含这次事件，但 JSONL 中可能
没有对应行。因此 `diagnostic_summary()` 当前表示：

> Tracer 尝试处理过的事件统计。

它不一定严格等于成功持久化的事件数量。未来如果需要精确区分，可以分别维护
`attempted_count` 和 `written_count`，或者只在 `_write()` 成功后更新统计。

### 12.11 可靠性边界总结

| 场景 | 当前行为 |
|---|---|
| 普通 Span 正常完成 | start/end 都立即写入并 flush |
| Span 内抛出异常 | 自动记录 error end，原异常继续传播 |
| 模型协议失败 | 显式标记 model/query Span 失败 |
| Trace 文件无法打开 | 保存 `write_error`，自动禁用 Trace |
| Trace 写入发生 `OSError` | 不影响 Agent 主流程 |
| Python 进程普通退出 | `finally → runtime.aclose()` |
| 强制结束进程 | 可能留下未闭合 Span |
| 最后一行损坏 | Reader 跳过损坏行，保留其他事件 |
| 突然断电 | 不保证，因为没有 `fsync` |
| 两个进程写同一文件 | 没有跨进程锁，不保证安全 |
| `history.dispose()` 关闭失败 | 可能阻止 Tracer/LLM 后续关闭 |
| `trace_level=warning/error` | 失败 Span 可能只有 end，没有 start |

### 12.12 建议的改进优先级

当前最值得优先加强的是：

1. 使用 `try/finally` 保证 History、Tracer 和 LLM 相互独立关闭；
2. 消除高级别过滤下错误 Span 只有 `span_end` 的歧义；
3. 分开统计 attempted event 和 successfully written event；
4. 如果未来出现跨线程关闭，让 flush/close 与 `_record()` 共用写锁。

逐事件 `fsync` 和跨进程文件锁目前优先级较低，因为 Mini 当前是单进程 CLI，
而逐事件同步磁盘的性能成本比较明显。只有在 Trace 被提升为审计记录或需要抵抗
机器断电时，才应引入更强持久化方案。

## 13. 配置和查看方式

默认配置：

```yaml
trace_enabled: true
trace_level: info
```

`trace_level` 支持：

```text
debug < info < warning < error
```

低于最小级别的记录不会写入文件。关闭 Trace 时，业务逻辑仍然正常运行，
`span()` 调用只是不产生 JSONL 数据。

交互会话中可以使用：

```text
/trace
/trace <session-id 前缀>
/trace "D:\path with spaces\trace.jsonl"
```

Viewer 会读取原始 JSONL，生成一个不依赖外部服务器的本地 HTML 快照。它不会
修改源 Trace 文件。页面按照 `trace_id` 和 query 分组，展示时间线、Span 属性、
错误和原始事件表。

## 14. 当前设计的限制

当前 Tracer 是为 Mini Claude Code 设计的简洁实现，暂时存在以下边界：

- 不记录每个流式 token 或 delta，只记录聚合后的模型指标；
- 不构建完整因果图，model 与 tool 主要通过 query 和 `tool_call_id` 关联；
- 不实现跨进程 Trace；程序重启后生成新的 `trace_id`；
- 不远程上报，也没有 OpenTelemetry、OTLP、BigQuery 或 Perfetto 依赖；
- 不为 JSONL 自动轮转或限制磁盘总容量；
- 进程被强制终止时，最后一个 Span 可能只有 start 没有 end；
- 目前没有为子 Agent 单独定义专属 Span 类型。

这些取舍使实现保持本地、透明和容易学习。后续只有在真实诊断需求出现时，才应
增加新的 Span 或指标，避免把 Trace 变成难以维护的第二套业务数据库。

## 15. 源码导航

| 文件 | 作用 |
|---|---|
| [`observability/tracing.py`](../../observability/tracing.py) | `LocalTracer`、`TraceSpan`、JSONL 写入和 summary |
| [`observability/redaction.py`](../../observability/redaction.py) | 属性递归脱敏、API Key 识别和字符串截断 |
| [`observability/trace_reader.py`](../../observability/trace_reader.py) | 解析 JSONL、按 trace 分组、配对 Span 和诊断损坏行 |
| [`observability/trace_viewer.py`](../../observability/trace_viewer.py) | 生成并打开离线 HTML Viewer |
| [`core/runtime.py`](../../core/runtime.py) | Tracer 生命周期和根 query Span |
| [`core/agent.py`](../../core/agent.py) | model、compact 和 history Span |
| [`tools/orchestrator.py`](../../tools/orchestrator.py) | 并发工具的独立 Span |
| [`cli/commands.py`](../../cli/commands.py) | `/trace` 命令和 Trace 文件定位 |

Claude Code 源码研究、架构取舍和 Mini 实现映射见：

- [`phase3_logging_tracing_research.md`](../refactor/phase3_logging_tracing_research.md)
- [`phase3_1_trace_viewer_research.md`](../refactor/phase3_1_trace_viewer_research.md)

## 16. 快速记忆

最后可以用下面几句话记住整个系统：

```text
History 保存“聊了什么”，Trace 保存“系统怎样完成这次对话”。
Trace 是一次运行轨迹，Span 是一段操作，Event 是一个瞬时事件。
query 是根 Span，model/tool/compact/history 是它的工作节点。
span_id 配对开始和结束，parent_span_id 表达上下文归属。
先按 trace_id 分组，再按 sequence 阅读；耗时看 span_end。
Trace 默认只保存元数据，不保存 prompt、thinking、工具输入和输出。
```
