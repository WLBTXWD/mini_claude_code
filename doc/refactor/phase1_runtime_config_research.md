# Phase 1：Claude Code 启动、配置与 Runtime 生命周期源码研究

> 模块：启动、配置、Session 与 Conversation Runtime  
> 研究日期：2026-07-16  
> `/src` 源码版本：项目文档标识 Claude Code 2.1.88  
> 快照摘要：`c9d6b0e55d1c82f02cd66988543538b65df5588005e002adf8228aeddc9bb3ab`  
> Mini 对应模块：`main.py`、`cli/`、`state/`、`core/agent.py`、`llm/client.py`、`history/store.py`  
> 状态：Research + Design

## 1. 研究目标

本阶段回答以下问题：

1. Claude Code 如何从 CLI 入口建立一次可交互或 headless 的运行时？
2. 配置如何发现、验证、合并、缓存和应用？
3. 进程状态、Session 状态、单次 query 配置和 conversation 状态分别由谁持有？
4. clear、resume、model 切换和退出时，哪些状态必须原子更新或释放？
5. Mini 如何保留这些思想，同时只支持 DeepSeek 两个目标模型并保持实现简洁？

本阶段不研究权限规则细节、MCP、Worktree、Telemetry 实现细节和 UI 渲染；仅阅读它们与启动顺序、状态所有权直接相关的部分。

## 2. 源码索引

| 文件 | 关键符号 | 作用 | 阅读状态 |
|---|---|---|---|
| `/src/entrypoints/cli.tsx` | `main()` | 极轻 CLI 引导、fast path、动态加载完整 CLI | 已读 |
| `/src/main.tsx` | `main()`、Commander action | 参数解析、init/setup 编排、交互/headless 分流 | 已读相关调用链 |
| `/src/entrypoints/init.ts` | `init()` | 启用配置、应用安全环境、网络和 telemetry 初始化 | 已读 |
| `/src/setup.ts` | `setup()` | cwd/session/worktree、hook 快照、后台服务和 sink 初始化 | 已读 |
| `/src/replLauncher.tsx` | `launchRepl()` | 延迟加载交互 UI | 已读 |
| `/src/bootstrap/state.ts` | `STATE`、`switchSession()`、`regenerateSessionId()` | 进程级状态叶子和原子 Session 切换 | 已读相关状态与 API |
| `/src/query/config.ts` | `QueryConfig`、`buildQueryConfig()` | 在 query 入口拍摄不可变运行门快照 | 已读 |
| `/src/query/deps.ts` | `QueryDeps`、`productionDeps()` | 为 query 注入少量关键 I/O 依赖 | 已读 |
| `/src/query.ts` | `query()`、`queryLoop()`、`State` | 单次用户 turn 内的循环状态机 | 已读核心循环与恢复路径 |
| `/src/QueryEngine.ts` | `QueryEngine`、`submitMessage()`、`ask()` | headless/SDK 的 conversation 生命周期对象 | 已读完整公开生命周期与主流程 |
| `/src/utils/config.ts` | `enableConfigs()`、`getGlobalConfig()`、`getCurrentProjectConfig()` | 旧全局配置、锁写、备份和缓存 | 已读相关实现 |
| `/src/utils/settings/constants.ts` | `SETTING_SOURCES` | 配置来源顺序和启用策略 | 已读 |
| `/src/utils/settings/settings.ts` | `parseSettingsFile()`、`loadSettingsFromDisk()`、`getSettingsWithErrors()` | 分层配置解析、验证、合并和缓存 | 已读相关实现 |
| `/src/utils/settings/settingsCache.ts` | session/per-source/parse cache | 配置缓存和集中失效 | 已读 |
| `/src/utils/settings/types.ts` | `SettingsSchema` | Zod 配置 schema | 已读相关字段 |
| `/src/utils/settings/changeDetector.ts` | `initialize()`、`fanOut()`、`dispose()` | 配置变更监听、集中失效和通知 | 已读 |
| `/src/utils/settings/applySettingsChange.ts` | `applySettingsChange()` | 将新配置同步到 AppState 和权限上下文 | 已读 |
| `/src/utils/model/model.ts` | `getMainLoopModel()`、`getUserSpecifiedModelSetting()` | 模型优先级、别名和运行时解析 | 已读相关实现 |
| `/src/utils/cleanupRegistry.ts` | `registerCleanup()`、`runCleanupFunctions()` | 资源清理注册表 | 已读 |
| `/src/utils/gracefulShutdown.ts` | `gracefulShutdown()` | 信号、关键持久化、限时清理和退出 | 已读 |

## 3. 启动完整调用链

### 3.1 CLI 引导层

`/src/entrypoints/cli.tsx` 保持极轻，先检查 `--version`、后台 worker、remote、daemon、worktree/tmux 等 fast path。普通路径最后才动态加载 `/src/main.tsx`。

核心思想：

- 入口先处理不需要完整应用的命令。
- 用动态 import 控制启动成本和模块初始化副作用。
- 必须影响模块级常量的环境变量，要在加载完整模块图前设置。

Mini 当前没有多入口和大型模块图，不需要复制这些 fast path；只需让 `main.py` 保持组合根职责，不导入未使用的子系统。

### 3.2 init 与 setup 分层

Claude Code 把启动分为两个语义不同的阶段：

```text
entrypoints/cli.tsx
  → main.tsx 参数与 settings flag 预解析
  → init()
      → enableConfigs()
      → 安全环境变量
      → CA / proxy / mTLS
      → telemetry 初始化准备
  → Commander action
      → 模式、权限、trust、工具参数解析
      → setup(cwd, session, worktree, ...)
          → 原子 Session 设置
          → setCwd
          → hooks/file watcher 快照
          → worktree（可选）
          → memory / sink / background service
      → 构建 tools、commands、agents、prompt context
      → launchRepl() 或 runHeadless()
```

`init()` 处理与具体对话无关、但必须早于业务模块的进程初始化；`setup()` 处理依赖最终 cwd、Session 和运行模式的初始化。

Mini 可以将二者压缩为一个 `AppRuntime.create()`，但内部仍需保持顺序：先加载和验证配置，再创建资源，再建立 active session。

### 3.3 退出链路

Claude Code 使用 cleanup registry 收集 watcher、连接和持久化清理函数。`gracefulShutdown()` 的关键顺序是：

1. 防止重复退出并设置 failsafe。
2. 尽早恢复终端并显示 resume 提示。
3. 优先执行 Session 持久化和清理函数，并设置超时。
4. 再执行 SessionEnd hooks 和 telemetry flush。
5. 强制退出兜底。

Mini 不需要终端协议和 telemetry 清理，但必须保留：幂等关闭、History 优先 flush、LLM HTTP client 关闭、后台 Agent 取消和超时兜底。

## 4. 配置系统

### 4.1 配置来源与优先级

Claude Code 的 `SETTING_SOURCES` 按低到高依次为：

```text
userSettings
  → projectSettings
  → localSettings
  → flagSettings
  → policySettings
```

后层覆盖前层；数组采用拼接去重。Policy 内部又采用“第一个可用来源获胜”：remote → 管理员 MDM → managed file → HKCU。

模型解析另有明确优先级：

```text
session /model override
  → startup --model
  → environment
  → settings file
  → built-in default
```

Mini 当前只需要一份项目本地配置和环境变量，不需要复制企业 policy、MDM、remote settings 和多用户层级。

### 4.2 解析和验证

Claude Code 使用 Zod schema 解析 JSON 设置。一个无效文件不会静默变成有效配置：错误会被收集并在 trust 建立后展示。Permission rule 有额外过滤，使单条坏规则不会毁掉整份设置。

Mini 应保留：

- 类型化 schema。
- 明确的未知字段策略。
- 启动时一次性验证。
- 配置错误必须指出字段和来源。
- API key 不写入项目配置文件。

### 4.3 缓存和热加载

Claude Code 有合并结果缓存、每来源缓存和按路径解析缓存。change detector 在生产者 `fanOut()` 中只做一次集中失效，再通知所有消费者，避免每个 listener 重复清缓存和磁盘读取。

Mini 当前不需要文件 watcher 和热加载。显式 `/reload-config` 可以作为未来能力；第一版配置在 `AppRuntime.create()` 时加载，运行期间使用不可变快照。`/model` 只修改当前 Session override，不修改磁盘配置。

### 4.4 安全写入

Claude Code 对全局配置使用锁、备份、secure mode 和 auth-loss guard。Mini 第一阶段只读项目配置，因此无需复刻锁和备份；未来提供写配置命令时再单独研究这条链路。

## 5. 状态所有权

### 5.1 Bootstrap State

Claude Code 仍然使用进程级 `STATE`，但它被刻意放在 bootstrap 层作为依赖图叶子。其他模块通过函数访问，不直接替换对象。

`switchSession()` 同时更新 `sessionId` 和 `sessionProjectDir`，清理旧 plan slug，并发出切换事件。这样两个相关字段不会漂移。

源码还明确区分：

- `originalCwd`：Session 启动身份。
- `projectRoot`：稳定的项目身份；中途进入临时 worktree 时不变。
- `cwd`：当前文件操作目录，可以改变。
- `sessionProjectDir`：当前 transcript 实际所在目录。

Mini 当前把 `cwd`、`project_root`、session id 和运行统计全部塞进可整体替换的 `SessionState`，`reset_session()` 会让已有引用立刻陈旧。

### 5.2 QueryConfig 与 Query State

Claude Code 的 `QueryConfig` 只包含在 query 入口需要冻结的 Session ID 和 runtime gates。其他不可变参数由 `QueryParams` 持有；循环可变值集中在 `State`。

核心思想不是“所有配置都全局不可变”，而是：

- 进入一次 query 时，对本次 query 必须稳定的值拍快照。
- 循环状态集中更新，continue 点显式生成下一状态。
- I/O 依赖通过窄 `QueryDeps` 注入，当前只注入 model、compact 和 uuid，而不是制造完整容器。

### 5.3 QueryEngine

`QueryEngine` 的注释明确规定：一个 conversation 一个实例，每次 `submitMessage()` 开启一个新 turn；messages、read-file cache、usage、permission denials 和 abort controller 跨 turn 保留。

值得注意：当前 Claude Code 交互 REPL 仍主要使用 `query()` 路径，`QueryEngine` 主要用于 headless/SDK，并非已经统一所有入口。Mini 规模较小，可以直接采用它表达的 conversation 生命周期思想，而不复制双路径。

`submitMessage()` 还有两个关键行为：

- 用户消息接受后、API 返回前先持久化，进程中途被杀仍可 resume。
- 每 turn 重新解析 prompt/slash command 后，重建本轮 context，但 conversation 缓存继续存在。

## 6. 当前 Mini 缺陷证据

### 6.1 配置

- `cli/config.py` 对每个 DeepSeek 环境变量重复执行相同查找。
- 缺少 API key 时提示设置 Anthropic/OpenAI key，与真实支持范围不符。
- `MAX_TURNS` 实际默认 10，与 `SessionState` 和 README 的 100 不一致。
- 模型值没有限制，任何字符串均可进入 Session。
- 没有配置文件、schema 或字段级错误。

### 6.2 生命周期

- `cli/repl.py` 在循环外缓存 `session` 和 `prompt_manager`。
- `/clear` 使用 `reset_session()` 整体替换全局对象，REPL 局部变量仍指向旧 Session。
- `/clear` 后 `session_messages` 没有清空；后续请求可能把旧对话作为新 Session 初始消息。
- `/resume` 和 `/model` 后 PromptManager 不重建，system prompt 中的模型和上下文可能陈旧。
- 每次用户输入都创建新的 `AgentLoop`，导致 `read_file_state`、`_wrote_context` 等 conversation 状态不能跨用户 turn 保留。
- `HistoryStore` 通过独立模块级单例持有生命周期；切换 project root 时旧 store 未确定性关闭。
- `LLMClient` 创建 `httpx.AsyncClient`，但没有公开 `aclose()`。
- `main.py` 导入 `argparse` 和 session CLI helper，却没有真正解析 README 声明的参数。
- `core/query_deps.py` 没有被 Agent 主链路使用，`production()` 还把声明为 callable 的 compact dependency 设为 `None`。

### 6.3 已建立的特征测试

Phase 0 已新增离线测试，覆盖：

- 显式 DeepSeek 配置和项目根发现。
- 缺少 key 的退出行为。
- clear、resume、model 命令的当前状态转换。
- Agent 文本、工具、max-turns 和空模型流。
- History 消息往返、resume 链尾和 subagent sidechain 写入。
- 未知工具的关联错误结果。

全量结果：35 passed。

## 7. Claude Code 关键设计思想

### 必须保留

1. **组合顺序明确**：配置验证先于资源和业务对象创建。
2. **配置来源有明确优先级**：不能在不同模块随意读取环境变量。
3. **Query 入口拍快照**：一次模型/工具循环中的关键值保持稳定。
4. **Conversation 对象跨 turn 存活**：消息、文件读取状态、compact 状态和取消控制器不能每次输入重建。
5. **Session 切换原子化**：ID、History tail、消息、Prompt 和 Agent 必须作为一个操作更新。
6. **项目身份与当前 cwd 分开**。
7. **资源确定性关闭**：History 先 flush，网络客户端和后台任务再关闭。
8. **依赖注入保持窄边界**：只注入真实 I/O seam，不建设通用容器。

### 可以简化

1. 单一项目本地配置文件，不实现 user/project/local/policy 五层级。
2. 不实现配置热加载；启动时加载一次。
3. 不实现企业 policy、MDM、remote settings、配置锁和备份。
4. 不实现 CLI fast path 和动态 import 优化。
5. Runtime 只服务交互 CLI，不同时建设 SDK/headless 双入口。
6. 模型不需要 alias、供应商分支和复杂 allowlist，只允许两个枚举值。

### 暂不实现

- `/reload-config`
- SDK/headless QueryEngine
- Worktree 引发的 projectRoot/cwd 切换
- 配置写回命令
- 多 Provider 插件系统
- 企业托管策略

## 8. Mini 设计草案

### 8.1 配置对象

建议新增不可变 `AppConfig`：

```python
@dataclass(frozen=True)
class AppConfig:
    provider: Literal["deepseek"]
    api_key: str
    base_url: str
    model: Literal["deepseek-v4-flash", "deepseek-v4-pro"]
    max_turns: int
    verify_ssl: bool
    auto_compact_enabled: bool
```

项目配置文件建议使用：

```text
<project>/.mini_claude_code/config.yaml
```

API key 仅从 `DEEPSEEK_API_KEY` 环境变量读取。配置优先级：

```text
当前 Session 的 /model override
  → 环境变量
  → 项目 config.yaml
  → 内置默认值
```

第一版环境变量只保留：

- `DEEPSEEK_API_KEY`
- `DEEPSEEK_BASE_URL`
- `DEEPSEEK_MODEL`
- `MAX_TURNS`
- `MINI_CLAUDE_CODE_VERIFY_SSL`

### 8.2 AppRuntime

建议新增 `AppRuntime`，作为进程资源和 active conversation 的唯一所有者：

```text
AppRuntime
  ├─ AppConfig
  ├─ LLMClient
  ├─ HistoryStore
  └─ ActiveConversation
       ├─ SessionState
       ├─ PromptManager
       ├─ AgentLoop
       └─ session_messages
```

职责：

- `create()`：加载配置后创建 LLM、History 和初始 conversation。
- `run_turn(text)`：复用当前 AgentLoop 执行一轮。
- `clear_session()`：flush 旧 Session，创建新 Session，清空消息并重建 Prompt/Agent。
- `resume_session(id)`：flush 旧 Session，恢复 tail/messages，原子替换 active conversation。
- `set_model(model)`：校验模型，更新 Session override，重建依赖模型的 Prompt/Agent。
- `aclose()`：幂等取消后台任务、flush History、关闭 LLM Client。

`cli/repl.py` 只读取输入、调用 Runtime 并渲染事件，不再直接持有 Session/History/PromptManager 的业务状态。

### 8.3 SessionState

`SessionState` 保留为普通 dataclass，但不再通过 `get_session()/reset_session()` 作为核心路径访问。

字段按语义分组：

- 身份：session id、project root、cwd。
- Query 默认值：model override、max turns、compact enabled。
- 使用统计：token、turn、cost。
- 后续模块状态：permission mode、plan slug。

Session 切换创建新实例；外部只能通过 Runtime 获取当前实例，不能缓存后跨切换使用。

### 8.4 Query 快照

现有 `QueryConfig` 可以保留，但必须由 Runtime/Agent 从 `AppConfig + SessionState` 创建，且只包含一次 `run()` 期间需要稳定的字段。

`QueryDeps` 暂不扩张。Phase 1 选择以下二者之一：

1. 真正接入 AgentLoop，并只保留 model call、compact、uuid；或
2. 删除当前未使用实现，等拆分 Agent Loop 时按实际 seam 重建。

推荐选 2，避免在 Runtime 重构阶段同时改 Agent 内核。

### 8.5 关闭顺序

```text
停止接受新输入
  → 取消 active/background agent
  → flush 当前 History
  → dispose History writers
  → close LLM HTTP client
```

关闭必须幂等；任一非关键清理失败不能阻止 History flush。

## 9. 状态转换

### clear

```text
flush(old_session)
  → create new SessionState
  → history.reset_tail()
  → session_messages = []
  → rebuild PromptManager
  → rebuild AgentLoop
```

### resume

```text
validate target
  → flush(old_session)
  → history.init_tail(target)
  → load target messages
  → create target SessionState
  → rebuild PromptManager
  → rebuild AgentLoop
```

### model change

```text
validate exact model enum
  → update session override
  → rebuild model-dependent PromptManager
  → rebuild AgentLoop/Compactor model snapshot
```

### new turn

```text
Runtime.run_turn()
  → reuse active AgentLoop
  → pass current session messages
  → update messages from History after completion
```

## 10. 实现步骤

1. 新增配置 schema/loader 和测试，不改调用方。
2. 为 `LLMClient` 增加幂等 `aclose()`。
3. 新增 `AppRuntime` 和 Runtime 单元测试。
4. 让 `main.py` 创建并关闭 Runtime。
5. 让 `repl_loop(runtime)` 只负责交互和渲染。
6. 将 slash command 的业务状态转换迁移为 Runtime 方法。
7. 移除核心路径对 Session/History 全局单例的依赖。
8. 删除确认未使用的 CLI import 和旧 QueryDeps。
9. 更新 README 的配置、运行方式和实际结构。

每一步保持现有 35 个测试通过，并新增对应目标行为测试。

## 11. 验收场景

- [x] 无 API key 时，错误只提 DeepSeek 且不泄露配置内容。
- [x] 只接受 `deepseek-v4-flash`、`deepseek-v4-pro`。
- [x] 环境变量按定义覆盖 config.yaml。
- [x] 默认 SSL 验证开启。
- [x] `/clear` 后新请求不含旧 messages、Prompt 或 Session ID。
- [x] `/resume` 后消息、history tail、Prompt 和 Agent 指向同一 Session。
- [x] `/model` 后下一次调用使用新模型，system prompt 同步更新。
- [x] 同一 Session 多个用户 turn 复用 read-file 和 compact 状态。
- [x] 退出时 History 已落盘且 HTTP client 已关闭。
- [x] 重复关闭 Runtime 不报错。
- [x] 全量离线测试通过。
- [x] 两个 DeepSeek 模型分别完成一次真实 API 冒烟测试。

真实 API 验收记录（2026-07-16）：

- `deepseek-v4-flash`：流式响应通过，21 input tokens / 26 output tokens。
- `deepseek-v4-pro`：流式响应通过，21 input tokens / 26 output tokens。
- 密钥仅从用户环境变量读取，测试脚本不保存或输出密钥。

## 12. 实现映射

| Claude Code 思想 | Mini 目标 | 计划测试 |
|---|---|---|
| init/setup 有序组合 | `AppRuntime.create()` | 配置错误不创建资源 |
| QueryEngine 一 conversation 一实例 | active `AgentLoop` 跨 turn 复用 | read state/compact state 保留 |
| QueryConfig 入口快照 | 每次 `AgentLoop.run()` 创建冻结快照 | mid-turn 状态不漂移 |
| switchSession 原子更新 | Runtime clear/resume 方法 | 所有 session 相关对象同时替换 |
| 模型优先级 | session > env > yaml > default | 参数化配置测试 |
| cleanup registry / graceful shutdown | `AppRuntime.aclose()` | flush/close 顺序和幂等性 |

## 13. 未决问题

当前没有阻塞 Phase 1 实现的问题。以下选择已在本设计中作出，可在评审时调整：

- 配置文件采用 `.mini_claude_code/config.yaml`。
- API key 不允许写入配置文件。
- 第一版不支持配置热加载。
- 当前未使用的 `QueryDeps` 先删除，Agent 拆分阶段再按真实 seam 引入。
