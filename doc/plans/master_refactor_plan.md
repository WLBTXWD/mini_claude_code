# Mini Claude Code 全面重构总计划

> 创建日期：2026-07-16  
> 状态：需求基线已确认，Phase 0 进行中  
> 参考源码：仓库本地 `/src` Claude Code 源码快照（只读研究材料，不纳入 Mini 实现）

### 参考源码快照标识

- 项目现有文档将该快照标识为 Claude Code `2.1.88`。
- `/src` 当前包含 1902 个文件，最新文件修改时间为 `2026-06-23T15:41:34Z`。
- 基于“相对路径 + 各文件 SHA-256”生成的清单摘要为：
  `c9d6b0e55d1c82f02cd66988543538b65df5588005e002adf8228aeddc9bb3ab`。
- `/src` 当前被 Git 忽略且未跟踪，因此研究报告必须记录上述摘要；快照变化后重新计算，不能混用旧结论。

## 1. 项目定位

Mini Claude Code 是一个学习、研究并简洁复刻 Claude Code 技术思想的 Python 项目。

项目不追求逐文件、逐功能的一比一移植，而是遵循以下原则：

1. 每个功能模块在设计和实现前，先完整研究 `/src` 中对应的 Claude Code 源码链路。
2. 从源码中提炼核心问题、关键状态、数据流、失败路径和设计取舍。
3. Mini 实现保留能够反映 Claude Code 技术思想的最小机制。
4. 明确记录被保留、简化和暂不实现的内容，不能以“简化”为由破坏核心语义。
5. 在保持学习价值的同时，最终达到可日常使用的稳定性。

当前版本只支持：

- `deepseek-v4-flash`
- `deepseek-v4-pro`

模型配置应保留清晰扩展点，但当前不实现其他模型提供商的兼容逻辑。

## 2. 强制研发流程：Research → Design → Test → Implement

任何功能重构或新增，都必须按以下顺序执行。

### Gate A：Claude Code 源码研究

研究必须覆盖：

- 用户入口与调用入口
- 核心类型和状态模型
- 完整调用链及数据流
- 生命周期与并发模型
- 持久化和恢复语义
- 权限、安全与失败路径
- 与 prompt、context、history、tool、task 的交互
- UI 代码中隐含但影响核心语义的行为

研究产物必须包含准确的 `/src` 文件与关键符号索引，不能只根据文件名或旧文档推断。

### Gate B：技术思想提炼

在开始设计前，将研究结论拆成三类：

- **必须保留**：缺失后会改变该机制的核心思想或行为。
- **可以简化**：Claude Code 为大规模产品、远程服务或复杂 UI 引入，Mini 无需完整复刻。
- **暂不实现**：超出当前目标，但明确依赖关系和未来接入点。

### Gate C：Mini 设计与验收标准

形成 Mini 设计说明，至少包含：

- 用户可见行为
- 模块职责和边界
- 状态所有权
- 接口与数据结构
- 正常、失败、取消和恢复流程
- 自动化验收场景

设计优先复用现有代码；只有当现有结构阻碍正确实现时才重构。

### Gate D：特征测试和实现

1. 先用测试锁定需要保留的现有行为。
2. 为目标行为添加失败测试。
3. 进行最小范围实现或重构。
4. 运行模块测试、全量测试和必要的 CLI 冒烟测试。
5. 更新研究文档、设计文档和 README 状态。

## 3. 当前能力基线

| 模块 | 当前状态 | 重构判断 |
|---|---|---|
| Agent Loop | 已实现基本模型循环、工具调用和流式文本 | 核心职责过多，生命周期由全局状态和 REPL 共同持有 |
| Tool System | 已有 schema、注册表、编排器和基础工具 | 缺少权限策略；并发结果仍整体缓冲 |
| History | 已有 JSONL、parentUuid、resume、subagent sidechain | 属于会话历史，不等同于日志追踪；compact 边界恢复需验证 |
| Compact | 已有 microcompact、自动压缩、失败断路和文件恢复消息 | 单文件过大；持久化、resume 和 token 校准需要端到端测试 |
| Prompt | 已有 system/user/system-context 组装 | 与 Session 生命周期绑定不清，切换模型或会话后可能陈旧 |
| 长期记忆 | 已有文件扫描、索引和 prompt 注入骨架 | 未形成自动提取、相关性召回、跨会话整理闭环 |
| 子 Agent | 已有定义、前后台运行、任务记录和通知骨架 | 缺少完整权限继承、取消语义、生命周期测试和 tracing |
| 日志追踪 | 尚无独立实现 | History 不能替代结构化事件、span 和诊断日志 |
| Plan Mode | 仅有状态字段、PlanManager 和研究方案 | 尚未形成工具、权限限制、审批与恢复闭环 |
| 权限系统 | 尚未实现 | 需要先引入最小策略接口，再逐步实现交互审批 |
| Worktree / 文件复原 | 尚未实现 | 放在权限和文件追踪之后 |

## 4. 目标架构边界

目标不是追求层数，而是让状态和副作用有唯一所有者。

```text
main.py
  └─ AppRuntime                 # 组合根和会话生命周期
       ├─ CLI / REPL            # 仅负责交互与渲染
       ├─ AgentService          # Agent 状态推进
       ├─ LLMClient             # DeepSeek API 边界
       ├─ ContextManager        # prompt、token、compact
       ├─ ToolExecutor          # 注册、权限、调度、结果
       ├─ ConversationStore     # transcript、resume、sidechain
       ├─ TraceRecorder         # 结构化日志和调用追踪
       ├─ MemoryService         # 长期记忆生命周期
       └─ SubagentService       # 子 Agent 和后台任务生命周期
```

约束：

- `main.py` 只负责加载配置、组装依赖和关闭资源。
- CLI 不持有业务事实，不直接重置全局对象。
- 核心路径不依赖进程级可变单例。
- Agent、subagent 使用同一套执行核心，通过显式上下文区分。
- History、trace、memory 分开建模，避免一个 JSONL 系统承担全部职责。
- Tool 在执行前必须经过统一策略接口；完整审批 UI 可以后置。

## 5. 分阶段路线

### Phase 0：建立研究与测试基线

目标：让后续重构具备可信依据和回归保护。

任务：

1. 固化本文档和模块研究模板。
2. 核对 `/src` 参考源码版本、目录来源和研究边界。
3. 建立 Fake DeepSeek Client，所有核心测试默认不访问网络。
4. 补充 Config、REPL、Agent、Tool、History 的特征测试。
5. 定义统一测试、静态检查和 CLI 冒烟命令。

完成标准：

- 当前核心行为有自动化基线。
- `/clear`、`/resume`、`/model`、纯文本响应、工具调用可离线测试。
- 研究文档有统一结构和完成门禁。

### Phase 1：配置与 Runtime 生命周期

Claude Code 研究范围优先从以下入口展开：

- `src/entrypoints/`
- `src/bootstrap/`
- `src/query/config.ts`
- `src/query/deps.ts`
- `src/QueryEngine.ts`
- `src/replLauncher.tsx`

Mini 目标：

1. 建立只支持 `deepseek-v4-flash`、`deepseek-v4-pro` 的类型化配置。
2. 支持配置文件，并允许环境变量覆盖敏感项和运行项。
3. 默认启用 SSL 验证，显式配置才允许自签场景。
4. 引入 `AppRuntime`，统一 Session、LLM Client、Prompt、History 的创建和关闭。
5. 修复 clear/resume/model 切换后的陈旧引用问题。
6. 删除或真正接入当前未生效的依赖抽象。

完成标准：同一 REPL 只有一个运行时状态所有者，资源可以确定性关闭，会话切换不泄漏旧消息。

### Phase 2：Agent Loop、Tool 与 History 核心稳定化

Claude Code 研究范围：

- `src/query.ts`
- `src/QueryEngine.ts`
- `src/Tool.ts`
- `src/tools.ts`
- `src/services/tools/`
- `src/utils/sessionStorage.ts`
- `src/utils/sessionStoragePortable.ts`

Mini 目标：

1. 将 Agent Loop 拆成请求准备、模型流消费、消息构造、工具执行、持久化、完成判断。
2. ToolRegistry 通过依赖注入提供，不再依赖模块级工具实例。
3. 并发工具结果按完成顺序流式返回，同时保持消息关联正确。
4. 建立最小 `PermissionPolicy` 接口，先支持 allow/deny 和只读工具白名单。
5. 明确 History 的 transcript、compact boundary、resume 和 sidechain 语义。

完成标准：主 Agent 的完整回合状态机有端到端测试；压缩前后和进程重启后消息链保持一致。

### Phase 3：结构化日志与追踪

Claude Code 研究范围：

- `src/utils/debug.ts`
- `src/utils/debugFilter.ts`
- `src/utils/log.ts`
- `src/types/logs.ts`
- `src/utils/telemetry/`
- `src/services/api/logging.ts`

核心研究重点：区分本地诊断日志、结构化事件、性能 span、会话追踪和远程 telemetry；Mini 不默认复刻远程上报。

Mini 目标：

1. 定义结构化 TraceEvent 和 span 生命周期。
2. 追踪一次 query、每次模型调用、compact、tool、subagent、history flush。
3. 默认写入项目本地 trace 文件，可配置级别和启停。
4. 对 API key、prompt 中潜在敏感内容进行默认脱敏。
5. 提供单次会话诊断摘要，不引入远程 telemetry。

完成标准：一次失败的 Agent 请求可以仅凭本地 trace 定位到模型、工具、压缩或持久化阶段。

### Phase 4：长期记忆闭环

现有研究文档：`doc/memory/CLAUDE_CODE_MEMORY_MECHANISM.md`，实现前必须按当前 `/src` 再次校验。

Claude Code 研究范围：

- `src/memdir/`
- `src/services/SessionMemory/`
- `src/services/compact/sessionMemoryCompact.ts`
- `src/tasks/DreamTask/DreamTask.ts`
- `src/tools/AgentTool/agentMemory*.ts`

Mini 目标分层：

1. 区分项目指令、长期语义记忆、session memory 和 transcript。
2. 保留“索引 + 主题文件”的可读存储设计。
3. 实现显式记忆写入和写后可见。
4. 实现回合结束的候选记忆提取。
5. 实现简单、可解释的相关性召回。
6. 最后再考虑跨会话整理；不优先实现团队同步和远程记忆。

完成标准：新会话能够召回已确认的重要项目事实，同时不会把完整历史或过时内容无条件注入 prompt。

### Phase 5：子 Agent 完整化

现有研究文档：`doc/subagent/CLAUDE_CODE_SUBAGENT_ANALYSIS.md`，实现前必须按当前 `/src` 再次校验。

Claude Code 研究范围：

- `src/tools/AgentTool/`
- `src/tasks/LocalAgentTask/`
- `src/Task.ts`
- `src/tasks/stopTask.ts`
- `src/tools/Task*Tool/`
- `src/utils/agentContext.ts`
- `src/services/AgentSummary/`

Mini 目标：

1. 明确 AgentDefinition、AgentRun、BackgroundTask 三种对象的职责。
2. 子 Agent 默认隔离消息、history、文件读取状态和 compact 状态。
3. 显式继承模型客户端、项目根目录、trace 和权限策略。
4. 补齐前台、后台、取消、超时、失败、通知和 transcript 测试。
5. 保留 Explore 与 General Purpose 两类内置 Agent，其他类型按需要增加。

完成标准：子 Agent 不污染主 Agent 状态，后台任务可追踪、可取消、结果只注入一次。

### Phase 6：后续重要能力

按依赖顺序推进：

1. 完整权限系统与交互审批。
2. Plan Mode。
3. 文件追踪和 compact 后文件上下文恢复。
4. Worktree 隔离与恢复。
5. 更完整的任务列表和后台运行管理。

每项仍执行相同的源码研究门禁，不因进入后期而跳过。

## 6. 第一轮执行 Backlog

第一轮只处理 Phase 0，不直接重写生产代码：

- [x] 创建并采用模块源码研究模板。
- [x] 记录 `/src` 源码快照标识；版本来源沿用项目现有 `2.1.88` 说明。
- [x] 为当前配置加载建立特征测试。
- [x] 为 `/clear`、`/resume`、`/model` 建立状态转换测试。
- [x] 为 Agent 的文本、工具、错误和 max-turns 流程建立 Fake LLM 测试。
- [x] 为 History 的写入、resume、subagent sidechain 建立测试。
- [x] 输出 Phase 1 的 Claude Code 源码研究报告与 Mini 设计草案。
- [x] 评审 Phase 1 Mini 设计并完成 Runtime、配置和 REPL 生命周期重构。
- [x] 用离线测试覆盖跨 turn 复用、clear、resume、model 和资源关闭。
- [x] 使用真实 API 分别冒烟验证两个目标 DeepSeek 模型。

## 7. 全局完成标准

全面重构完成时必须满足：

- 所有核心模块都有源码研究、Mini 设计和明确的简化记录。
- 所有用户可见核心行为有自动化测试。
- 运行时状态没有隐藏的多所有者和陈旧引用。
- History、trace、memory 的职责和存储格式清晰分离。
- 文件、Shell、网络、后台 Agent 都经过权限策略。
- compact 后 resume 不重新膨胀旧上下文。
- DeepSeek 两个目标模型均通过真实 API 冒烟测试。
- README、配置示例、架构图和实际代码保持一致。

## 8. 变更纪律

- 每次只重构一个明确边界，保持主分支可运行。
- 不为未来提供商预先实现复杂兼容层。
- 不在功能重构中顺手清理无关代码。
- 每个改动都能追溯到研究结论、验收场景或已确认缺陷。
- 旧研究文档只能作为线索，实施前必须用当前 `/src` 源码复核。
