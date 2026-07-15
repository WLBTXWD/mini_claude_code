# Compact Summary

## Pipeline

Tool budget

Snip

Micro-compact

Collapse

Auto-compact



## Tool budget

如果一条tool_result类型的消息容量超出某一个阈值，就会将这条消息内容持久化写入磁盘，并在消息内用精简的文本替换原文

需要注意的是

1. 阈值判断
   $$
   阈值=min(工具自定义最大长度，系统自定义长度)
   $$
   通常系统自定义长度都更长，工具自定义长度并未生效。Read工具的自定义长度为Infinity，该工具不会执行这个压缩流程（提前被过滤了）意味着Read工具的结果不会持久化，这也合理，持久化Read工具结果没有意义

2. 持久化后的模型可见内容，也就是被替换后的文本内容是：

   ```
   <persisted-output>
   Output too large (...). Full output saved to: <path>
   
   Preview (first 2 KB):
   <前 2KB，优先在换行边界截断>
   ...
   </persisted-output>
   ```

3. 完整处理流程

   ```
   tool result content
     -> 如果为空，替换成 "(ToolName completed with no output)"
     -> 如果含 image block，不处理，必须原样发给 Claude
     -> 计算 content size
     -> 如果 size <= threshold，原样保留
     -> 如果 size > threshold，完整内容写入 tool-results/<tool_use_id>.txt/json
     -> 模型只收到 <persisted-output> 包裹的路径 + 2KB 预览
   ```



## ~~Snip~~

Snip，暂无源码（编译器被剔除），而且也没有对外开放。通俗来讲就是将旧记录直接裁剪

主要的点：什么时候裁剪（触发条件），裁剪保留多少最近对话？（保证连贯性），裁剪注意工具请求与结果的一一匹配；有哪些内容是不可以被裁剪的（优先级）

可能的流程

### 步骤 1：读取当前完整消息队列 & 估算总 Token

入参 `messagesForQuery` 是完整对话数组，结构是**一轮轮对话组**：

```
[system, user, assistant(tool_call), tool_result, user, assistant, ...]
```

1. 调用 `tokenCountWithEstimation()` 估算当前所有消息总 Token；
2. 读取 Snip 触发阈值（模型绑定，如 Sonnet 约 13k 软阈值、Opus 更高）；
3. 同时读取**保护尾部（protected-tail）配置**：强制保留最新一段消息，不允许被删掉。

### 步骤 2：判断是否需要裁剪（按需触发，不是每次都删）

触发条件二选一：

1. 当前总 Token > Snip 上限阈值；

2. 工具结果堆积过多，旧轮次 tool_result 占比超标；

3. 也可能是时间间隔足够长

   

   不满足则直接返回：

   ```
   {messages: 原消息, tokensFreed:0, boundaryMessage:null}
   ```

   ，跳过裁剪。

### 步骤 3：反向扫描、划定「保留尾部」（最关键保护逻辑）

对应注释里 `protected-tail assistant` 机制：

1. **从数组末尾倒序遍历**，优先保留最新交互；
2. 两个硬性停止条件，先到哪个算哪个：
   - 累计保留 Token 达到保护下限（默认 10k Token）；
   - 至少保留完整 N 轮交互（一轮 = assistant + 对应 tool_result 配对，防止工具调用孤儿）；
3. 规则：**完整轮次不可拆分**
   - 只要保留区包含 `assistant tool_call`，必须连带它对应的 `tool_result` 全部留下；
   - 不允许只留调用、丢掉返回，避免模型看不懂工具上下文；
4. 扫描结束后，得到分割线：
   - 分割线**前面**：老旧历史（可全部丢弃）；
   - 分割线**后面**：protected-tail 保护尾部（完整保留不动）。



裁剪优先级

### 优先删除（最早一批被砍掉）

1. 会话初期大量探索类工具输出：`grep`、`ls`、`read_file` 批量文件读取、编译日志；
2. 已完成、无复用价值的旧 `tool_result`；
3. 早期用户试探性提问、失败调试流程。

### 强制保护、绝不被 Snip 裁剪

1. 完整 protected-tail 尾部交互轮次；
2. 系统提示词 system message（永久放在头部保留）；
3. 标记 `compactProtected` 的关键消息：用户核心需求、全局指令、关键报错、重要代码片段；
4. 当前未完成的工具调用配对（assistant+tool_result 成对锁死）。





## ~~Micro-compact~~

### Time-based microcompact

基于时间的微压缩（该功能未上线）：距离上一轮主循环助手消息的时间间隔超过配置阈值时，清空除最近N条可压缩工具返回结果之外的全部旧工具内容。

若未触发压缩逻辑则返回 null（触发条件不满足：功能关闭、会话来源不匹配、时间间隔未达阈值、无需要清理的内容），调用方会顺延执行其他上下文处理分支。

这个机制背后的假设是：超过 60 分钟后服务端 prompt cache 基本过期，旧前缀要重写；既然要重写，不如先缩小旧工具结果。
如果距离上一次主线程 assistant 消息已经很久，服务端 prompt cache 大概率已经冷掉，此时继续保护旧缓存意义不大。Claude Code 会触发 time-based micro-compact，把旧工具结果内容替换为：`[Old tool result content cleared]`



可以压缩的工具：大概就是内置的那几个核心工具 read glob grep webSearch webFetch edit write等，这组工具共同特点是：输出容易大，且旧结果在多轮后通常只保留“曾经做过这个操作”的价值.





## ~~Context collapse~~

无代码，黑盒，编译器被剔除大概思路是：在运行时，将完整消息内容进行压缩，写时不动，读时投影



## Auto-compact

将完整对话发给大模型，进行总结，同时配套做好文件恢复、消息重组等后续措施。

auto-compact是最重要的内容，参考[(27 封私信 / 80 条消息) 万字长文图解Claude Code 源码：上下文窗口管理 - 知乎](https://zhuanlan.zhihu.com/p/2047614659939848398) 有详解





