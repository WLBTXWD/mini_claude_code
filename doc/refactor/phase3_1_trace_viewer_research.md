# Phase 3.1：Trace Viewer 源码研究与设计

> 研究日期：2026-07-16  
> Claude Code 源码范围：`/src` 本地快照  
> 状态：Implemented after research

## 1. 完整阅读范围

- `src/utils/telemetry/perfettoTracing.ts`
- `src/utils/telemetry/sessionTracing.ts`
- `src/utils/json.ts`

## 2. Claude Code 的实现思路

Claude Code 为内部诊断生成 Chrome Trace Event 数据，再交给 Perfetto 或
`chrome://tracing` 展示。持续操作用 Begin/End 事件表达，瞬时状态和计数器使用
独立事件；API 请求还可拆出 TTFT、sampling 和 retry 子阶段。

其可视化链路特别处理了以下边界：

- span 开始与结束使用显式句柄关联，避免并发请求串线；
- 进程、线程和 Agent 元数据与普通事件分开，避免事件淘汰后失去标签；
- 未关闭 span 在过期或进程退出时被标记为 incomplete；
- 事件总量有上限，淘汰后写入可见的截断标记；
- 周期写入和退出写入失败不会破坏主业务；
- JSONL 解析逐行容错，跳过损坏行，并对大文件设置读取边界。

`sessionTracing.ts` 同时证明了一个重要约束：结束并发 LLM 请求时必须传回开始时
获得的具体 span，不能依赖“最近的 span”。其 OpenTelemetry、WeakRef、全局 Map
和兼容 fallback 是 Claude Code 现有生态需要的复杂度，不适合 Mini 直接照搬。

## 3. Mini 的取舍

### 保留

- 按 `(trace_id, span_id)` 配对开始和结束事件；
- 以 query 为一次用户交互的可视化边界；
- 使用统一相对时间轴展示 model、tool、compact 和 history；
- 损坏行、无效时间戳、孤儿 span 和未结束 span 都必须可见；
- Viewer 读取失败不影响聊天 Runtime；
- 页面完全本地运行，不上传 trace。

### 简化

- 不转换为 Chrome Trace Event，也不引入 Perfetto；
- 不实现远程 exporter、进程/线程模型、counter 和 Agent 专属泳道；
- 不启动本地服务，打开时生成一次离线快照；
- 使用 Python 标准库和原生 HTML/CSS/JavaScript，不增加依赖；
- 不修改 Phase 3 已确定的 JSONL writer 语义。

## 4. Viewer 数据流

```text
JSONL file
  -> tolerant line parser
  -> events grouped by trace_id
  -> spans paired by span_id
  -> queries resolved by parent chain
  -> normalized JSON embedded into offline HTML
  -> browser timeline + event table
```

独立命令必须在加载 AppConfig 之前分流，确保查看本地 Trace 不要求 API Key。
REPL `/trace` 在读取当前会话前先 flush tracer，避免页面漏掉已写入缓冲区的事件。

## 5. 验收标准

- 同一 session 文件中的多个 `trace_id` 独立展示，sequence 重置不冲突；
- 正常、损坏、无结束、只有结束和未知事件均可打开；
- 当前真实 Trace 显示 2 个 query、6 次模型请求、10 次工具调用和 0 个错误；
- 页面无外部网络资源，attributes 无法注入脚本；
- `python main.py trace <file>` 在未设置 API Key 时仍可运行；
- `/trace`、`/trace <session-prefix>` 和带引号路径均可用。
