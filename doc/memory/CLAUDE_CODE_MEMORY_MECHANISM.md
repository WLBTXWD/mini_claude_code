# Claude Code 长期记忆机制源码解析

> 分析范围：本仓库 `src/` 源码快照，分析日期为 2026-07-15。  
> 说明：源码中存在大量编译期 `feature(...)` 和运行期 GrowthBook 开关。本文会区分稳定主干逻辑与实验/灰度分支，不能仅凭“代码存在”推断某个发行版一定启用了该能力。

## 1. 结论先行

Claude Code 的“长期记忆”不是一个向量数据库，也不是把整段聊天永久塞回模型上下文。它本质上是一套**分层的文件持久化 + 分层发现 + 提示词注入 + 按需召回**系统。

核心可以概括为两条主链路：

1. **确定性指令记忆**：`CLAUDE.md`、`CLAUDE.local.md`、`.claude/rules/*.md`。这些文件由用户、项目或管理员维护，Claude Code 按作用域和目录层级发现它们，作为高优先级指令注入上下文。
2. **自动语义记忆（auto-memory）**：每个项目对应一个独立的 memory 目录，`MEMORY.md` 只保存精简索引，真正内容按主题拆成多个 Markdown 文件。主 Agent 可以直接写；开启相关灰度能力时，回合结束后还会启动受限的后台 Agent 自动提取，查询时再按相关性召回主题文件。

围绕这两条主链路，源码还实现了：

- **团队记忆**：auto-memory 下的 `team/` 子目录，可经服务端同步给同一仓库的组织成员。
- **自定义 Agent 记忆**：按 Agent 类型隔离，支持 user/project/local 三种作用域。
- **会话记忆（session memory）**：单个会话的滚动摘要，主要服务上下文压缩，不等同于跨会话长期记忆。
- **会话 transcript**：JSONL 原始记录，用于 `/resume`、历史检索和长期记忆的兜底搜索，也不是语义记忆本身。

最重要的设计思想是：**长期存储可以很大，但自动进入上下文的内容必须很小。**因此 `MEMORY.md` 被设计成索引，并受到 200 行和约 25 KB 的双重限制；主题文件则通过索引或相关性选择器按需加载。

## 2. “记忆”一词在源码中的六类含义

源码对 memory 的使用很宽泛。分析时必须先拆开，否则很容易把会话压缩误认为长期记忆。

| 层 | 典型载体 | 生命周期 | 谁写入 | 如何进入模型上下文 | 是否属于跨会话长期记忆 |
| --- | --- | --- | --- | --- | --- |
| 指令记忆 | `CLAUDE.md`、`CLAUDE.local.md`、`.claude/rules/*.md` | 文件存在期间 | 管理员、用户、团队 | 启动时确定性加载；条件规则可在访问文件时动态加载 | 是 |
| 私有自动记忆 | `.../memory/MEMORY.md` + 主题文件 | 跨会话、按项目 | 主 Agent、后台提取 Agent、dream consolidation | 索引注入或主题文件相关性召回 | 是 |
| 团队记忆 | `.../memory/team/` | 跨用户、跨会话、按仓库 | 各成员的 Agent/用户 | 本地入口注入；服务端同步 | 是 |
| 专用 Agent 记忆 | `agent-memory/<agentType>/` | 跨 Agent 调用 | 对应自定义 Agent | 拼进该 Agent 的 system prompt | 是 |
| 会话记忆 | `<sessionId>/session-memory/summary.md` | 单个会话，可随 resume 延续 | 会话摘要子 Agent | compact 时作为摘要边界 | 否，主要是会话内上下文管理 |
| 会话历史 | `<sessionId>.jsonl` | 跨进程保存 | transcript writer | `/resume` 重建；必要时由模型 grep | 不是语义记忆，但属于持久历史 |

源码中的作用域类型也有两套，名称不要混淆：

- `utils/memory/types.ts` 的 `MemoryType` 表示加载来源：`Managed | User | Project | Local | AutoMem | TeamMem`。
- `memdir/memoryTypes.ts` 的 `MemoryType` 表示自动记忆内容分类：`user | feedback | project | reference`。

## 3. 总体架构

```mermaid
flowchart TD
    A["持久化文件层"] --> A1["CLAUDE.md / rules"]
    A --> A2["私有 auto-memory"]
    A --> A3["team memory"]
    A --> A4["agent memory"]
    A --> A5["session summary / transcript"]

    A1 --> B1["getMemoryFiles：层级发现与解析"]
    A2 --> B2["MEMORY.md 索引或相关性扫描"]
    A3 --> B2
    A4 --> B3["loadAgentMemoryPrompt"]
    A5 --> B4["resume / compact / grep"]

    B1 --> C1["getClaudeMds：用户上下文中的指令块"]
    B2 --> C2["relevant_memories / system-reminder 附件"]
    B3 --> C3["专用 Agent system prompt"]
    B4 --> C4["会话恢复或压缩摘要"]

    C1 --> D["模型当前上下文"]
    C2 --> D
    C3 --> D
    C4 --> D

    D --> E1["主 Agent 直接 Edit/Write"]
    D --> E2["回合结束后台提取"]
    D --> E3["定期 dream 整理"]
    E1 --> A2
    E2 --> A2
    E3 --> A2
```

它不是“保存后立即修改模型权重”的学习系统。所有记忆最终仍是文本，只有在未来某个时刻被加载进 prompt 或附件，才会影响模型行为。

## 4. 存储布局与作用域

### 4.1 指令记忆路径

`getMemoryPath()` 和 `getMemoryFiles()` 定义了主要路径：

| 类型 | 默认位置 | 语义 |
| --- | --- | --- |
| Managed | 平台管理目录下的 `CLAUDE.md`，源码注释示例为 `/etc/claude-code/CLAUDE.md` | 组织/设备级策略，所有用户生效 |
| User | `~/.claude/CLAUDE.md` | 当前用户所有项目通用的私有指令 |
| Project | 从文件系统根到当前工作目录沿途的 `CLAUDE.md`、`.claude/CLAUDE.md`、`.claude/rules/*.md` | 通常进入版本控制的项目指令 |
| Local | 沿途的 `CLAUDE.local.md` | 不入库的本机/个人项目指令 |

代码依据：[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L1)、[`src/utils/config.ts`](../../src/utils/config.ts#L1779)。

### 4.2 私有 auto-memory 路径

默认路径形态是：

```text
<memoryBase>/projects/<sanitized-project-root>/memory/
├── MEMORY.md
├── user_role.md
├── feedback_testing.md
├── project_release_context.md
└── ...
```

其中：

- `memoryBase` 默认是 Claude 配置目录（通常为 `~/.claude`）；远程运行时可由 `CLAUDE_CODE_REMOTE_MEMORY_DIR` 覆盖。
- 项目标识优先使用 canonical Git root；没有 Git 根时回退到稳定的 project root。
- 因为使用 canonical Git root，同一主仓库的多个 worktree 会共享 auto-memory，而不是各自产生一套。
- 完整目录可由 `CLAUDE_COWORK_MEMORY_PATH_OVERRIDE` 覆盖，也可由可信 settings 来源的 `autoMemoryDirectory` 覆盖。
- 项目提交进仓库的 `.claude/settings.json` 被明确排除在 `autoMemoryDirectory` 的可信来源之外，防止恶意仓库把自动写目录指到 `~/.ssh` 等敏感位置。

代码依据：[`src/memdir/paths.ts`](../../src/memdir/paths.ts#L82)、[`src/memdir/paths.ts`](../../src/memdir/paths.ts#L200)。

### 4.3 团队记忆路径

团队记忆位于私有 auto-memory 的子目录：

```text
<auto-memory>/team/
├── MEMORY.md
└── <team topic files>.md
```

它仍然按项目隔离，但语义从“当前用户私有”变成“同一仓库组织成员共享”。团队记忆必须建立在 auto-memory 已启用的前提上。

代码依据：[`src/memdir/teamMemPaths.ts`](../../src/memdir/teamMemPaths.ts#L67)。

### 4.4 自定义 Agent 记忆路径

自定义 Agent 在 frontmatter 中声明 `memory: user | project | local` 后才拥有独立记忆：

| Scope | 路径 |
| --- | --- |
| user | `<memoryBase>/agent-memory/<agentType>/` |
| project | `<cwd>/.claude/agent-memory/<agentType>/` |
| local | 默认 `<cwd>/.claude/agent-memory-local/<agentType>/`；远程环境写入持久挂载中的项目命名空间 |

每种作用域仍采用 `MEMORY.md + 主题文件` 格式，但内容只注入对应 Agent，而不会自动污染主 Agent 的全局记忆。

代码依据：[`src/tools/AgentTool/agentMemory.ts`](../../src/tools/AgentTool/agentMemory.ts#L10)、[`src/tools/AgentTool/loadAgentsDir.ts`](../../src/tools/AgentTool/loadAgentsDir.ts#L593)。

## 5. 指令记忆：CLAUDE.md 如何被发现和合并

### 5.1 加载顺序

`getMemoryFiles()` 的实际顺序是：

1. Managed `CLAUDE.md` 与 managed rules。
2. User `~/.claude/CLAUDE.md` 与 `~/.claude/rules/*.md`。
3. 从文件系统根方向向当前工作目录逐级处理 Project 和 Local 文件。
4. 显式 `--add-dir` 目录中的 `CLAUDE.md`、`.claude/CLAUDE.md` 和 rules（需相关环境开关）。
5. auto-memory 的 `MEMORY.md` 入口。
6. team-memory 的 `MEMORY.md` 入口。

`claudemd.ts` 顶部注释说明“后加载的文件优先级更高、模型更关注”，但代码没有实现一个键值级的冲突合并器。所谓优先级主要来自**拼接顺序和提示语义**：更靠近 CWD、加载更晚的内容出现在后面，冲突最终仍由模型解释。

根目录本身没有被 upward walk 加入 `dirs`，循环在到达 `parse(currentDir).root` 时停止；日常项目路径通常不受影响，但这是源码精确行为。

代码依据：[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L790)。

### 5.2 项目目录层级

发现算法从 `originalCwd` 一直向上走，再 reverse 成“上层目录 → 当前目录”。因此下面结构：

```text
/repo/CLAUDE.md
/repo/.claude/rules/general.md
/repo/packages/web/CLAUDE.md
/repo/packages/web/CLAUDE.local.md
```

在 `/repo/packages/web` 启动时会按外层到内层加载；更具体的目录文件更晚进入上下文。

对 Git worktree 还有去重逻辑：如果当前工作树嵌套在主仓库中，主仓库工作树里的已提交 Project 文件会跳过，避免与 worktree checkout 重复；`CLAUDE.local.md` 仍可从主仓库加载，因为它通常被 gitignore，不一定存在于 worktree checkout。

### 5.3 `.claude/rules/*.md`

rules 目录会递归扫描所有 `.md` 文件，并支持 frontmatter 中的 `paths` 条件：

```markdown
---
paths:
  - "src/api/**"
  - "tests/api/**"
---

仅在访问 API 相关文件时需要的规则。
```

规则分为两类：

- **无 `paths` 的无条件规则**：启动阶段直接加载。
- **有 `paths` 的条件规则**：访问、读取或由 IDE 打开某个目标文件时，按 glob 动态匹配并作为 `nested_memory` 附件注入。

动态加载会维护 `loadedNestedMemoryPaths` 做非淘汰式去重；不能只依赖 100 项 LRU 的 `readFileState`，否则 LRU 淘汰后同一个规则会反复注入。

代码依据：[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L697)、[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L1205)、[`src/utils/attachments.ts`](../../src/utils/attachments.ts#L1685)。

### 5.4 `@include` 机制

指令文件可以在普通 Markdown 文本节点中写：

```markdown
@./docs/build-rules.md
@~/company/common-guidelines.md
@/absolute/path/to/policy.txt
```

解析器具有以下约束：

- 不解析 fenced code、inline code 和纯 HTML token 内的 `@path`。
- 支持相对路径、home 路径和绝对路径；会移除 `#fragment`。
- 只允许白名单中的文本扩展名，避免把图片、PDF 等二进制文件灌入上下文。
- 最大递归深度为 5，并用规范化路径和 symlink resolved path 防循环。
- 外部 include 默认需要批准；User memory 的 include 始终允许外部路径。
- `claudeMdExcludes` 只作用于 User/Project/Local，不会排除 Managed、AutoMem 或 TeamMem。

值得注意的是，文件顶部注释和 `processMemoryFile()` 的函数注释写着“include 在主文件之前”，但当前函数实现实际先 `result.push(memoryFile)`，再递归追加 include，即**父文件在前、被包含文件在后**。本文以可执行实现为准。

代码依据：[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L343)、[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L451)、[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L537)、[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L618)。

### 5.5 文件内容预处理

每个指令文件读入后会：

1. 解析并移除 frontmatter，同时保存 `paths` glob。
2. 移除块级 HTML 注释；代码块和行内代码中的注释不受影响。
3. 对 AutoMem/TeamMem 的 `MEMORY.md` 执行入口截断。
4. 若注入内容与磁盘原文不同，保存 `rawContent` 并标记 `contentDiffersFromDisk`。这样读缓存能用于去重和变更检测，但 Edit/Write 仍会要求真正 Read，避免对“被剥离或截断的局部视图”直接编辑。

普通 memory 文件建议上限为 40,000 字符；`getLargeMemoryFiles()` 可识别超大文件，但这里是检查接口，不是对所有 `CLAUDE.md` 的强制截断。强制双重截断只用于 AutoMem/TeamMem 的入口索引。

## 6. Prompt 注入：记忆何时真正影响模型

Claude Code 把“如何使用记忆”和“本次召回了什么”分成两个通道。

### 6.1 记忆操作规范进入 system prompt

`constants/prompts.ts` 通过：

```ts
systemPromptSection('memory', () => loadMemoryPrompt())
```

把 auto-memory 的操作规范放进 system prompt。该规范告诉模型：

- 记忆目录已经存在，可以直接写。
- 用户明确说“记住”时应立即保存，明确说“忘记”时应删除。
- 使用四种内容类型。
- 不要保存可由代码、Git、`CLAUDE.md` 推导出的信息。
- `MEMORY.md` 是索引，不是正文。
- 记忆可能过时，执行当前建议前必须对照代码或外部资源验证。

这个 section 被缓存，目的是维持 prompt cache 的稳定前缀。自定义 SDK system prompt 通常替换默认 prompt；但如果调用方同时设置 `CLAUDE_COWORK_MEMORY_PATH_OVERRIDE`，`QueryEngine` 会额外注入 memory mechanics，视为调用方对该机制的显式 opt-in。

代码依据：[`src/constants/prompts.ts`](../../src/constants/prompts.ts#L450)、[`src/memdir/memdir.ts`](../../src/memdir/memdir.ts#L419)、[`src/QueryEngine.ts`](../../src/QueryEngine.ts#L311)。

### 6.2 指令和索引进入 user context

`context.ts` 中的链路是：

```text
getUserContext
  -> getMemoryFiles
  -> filterInjectedMemoryFiles
  -> getClaudeMds
  -> claudeMd 字段
```

`getClaudeMds()` 会给每个文件加上来源说明，并在最前面加入“这些代码库和用户指令覆盖默认行为”的强提示。TeamMem 还会包裹在 `<team-memory-content source="shared">` 中。

因此源码中的 `CLAUDE.md` 内容并不是直接拼进 `constants/prompts.ts` 的静态 system prompt，而是作为会话前置的 user context 注入。它在语义上仍被明确声明为必须遵循的指令。

代码依据：[`src/context.ts`](../../src/context.ts#L145)、[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L1153)。

### 6.3 两种 auto-memory 召回模式

源码同时保留两种分支：

#### 模式 A：入口索引常驻

当 `tengu_moth_copse` 未启用时，auto/team 的 `MEMORY.md` 会随其他 memory files 经 `getClaudeMds()` 进入初始上下文。模型先看到索引，需要详细信息时再用 Read/Grep 打开主题文件。

#### 模式 B：按查询相关性预取

当 `tengu_moth_copse` 启用时，`filterInjectedMemoryFiles()` 会把 AutoMem/TeamMem 入口从初始上下文过滤掉，改由每个用户回合的异步 prefetch 选择主题文件：

1. 取最后一条真实用户输入；单词级短输入不触发。
2. 递归扫描 memory 目录的 `.md`，排除 `MEMORY.md`。
3. 每个文件只读前 30 行解析 `name/description/type` 等 frontmatter；最多保留按 mtime 排序后的 200 个文件。
4. 用默认 Sonnet side query 根据用户问题和 manifest 选择最多 5 个“确定有帮助”的文件。
5. 读取每个被选文件，最多 200 行且最多 4096 字节；单回合理论上最多约 20 KB。
6. 作为 `relevant_memories` 附件，以 `<system-reminder>` 形式送给主模型。
7. 同一上下文窗口累计注入达到 60 KB 后停止 prefetch；compact 清除旧附件后可重新召回。

prefetch 与主 Agent 首次推理并行且**不阻塞**。只有它在某次 agentic loop 迭代收集点之前完成，才会被加入后续迭代；如果首轮就直接结束，慢于首轮的结果可能不会进入本回合。

若用户 `@` 提及带 memory 的自定义 Agent，相关性搜索只查该 Agent 的 memory 目录，实现召回隔离；否则搜索主 auto-memory。

代码依据：[`src/memdir/findRelevantMemories.ts`](../../src/memdir/findRelevantMemories.ts#L39)、[`src/memdir/memoryScan.ts`](../../src/memdir/memoryScan.ts#L25)、[`src/utils/attachments.ts`](../../src/utils/attachments.ts#L269)、[`src/utils/attachments.ts`](../../src/utils/attachments.ts#L2188)、[`src/utils/attachments.ts`](../../src/utils/attachments.ts#L2355)、[`src/query.ts`](../../src/query.ts#L297)、[`src/query.ts`](../../src/query.ts#L1592)。

### 6.4 过时信息防护

召回文件携带 mtime。超过 1 天的主题文件会附加 freshness caveat，明确告诉模型这是时间点观察，代码行为和 `file:line` 引用可能已经过期，必须验证当前代码。

同时 system prompt 也要求：

- 记忆中的文件路径先检查是否存在。
- 函数和 flag 先 grep。
- 当前状态优先读代码或 `git log`。
- 当前事实与记忆冲突时，以当前事实为准并修正旧记忆。

这说明 Claude Code 把长期记忆定位为**检索线索和行为上下文**，而不是权威数据库。

代码依据：[`src/memdir/memoryAge.ts`](../../src/memdir/memoryAge.ts#L1)、[`src/memdir/memoryTypes.ts`](../../src/memdir/memoryTypes.ts#L181)。

## 7. Auto-memory 的数据模型

### 7.1 为什么是“索引 + 主题文件”

写一条记忆是两步：

1. 把完整内容写到独立主题文件。
2. 在同目录 `MEMORY.md` 增加一行链接和一句 hook。

推荐结构：

```markdown
<!-- MEMORY.md -->
- [测试偏好](feedback_testing.md) — 集成测试必须连接真实数据库，原因是历史上出现过 mock/prod 偏差
- [用户背景](user_role.md) — 用户是资深 Go 工程师，正在学习本项目 React 前端
```

```markdown
<!-- feedback_testing.md -->
---
name: Integration testing preference
description: User requires integration tests to use a real database because mocks previously hid migration failures
type: feedback
---

集成测试必须连接真实数据库，不使用数据库 mock。

**Why:** 过去 mock 与生产迁移行为不一致，导致测试通过但生产失败。

**How to apply:** 修改持久化或迁移逻辑时，优先补真实数据库集成测试。
```

索引负责低成本定向，主题文件负责承载细节。这比把所有记忆堆进一个巨大 `MEMORY.md` 更适合 prompt cache 和相关性召回。

### 7.2 双重容量控制

`MEMORY.md` 的强制限制为：

- 最多 200 行。
- 最多 25,000 字符量级（常量名为 `MAX_ENTRYPOINT_BYTES`，但实现用 JavaScript `string.length` 统计，并非严格 UTF-8 字节长度）。

超过限制时先按行截，再在限制前最后一个换行处截断，并在注入内容末尾附加 warning。磁盘文件不会因此被改写，只是本次上下文看到局部内容。

代码依据：[`src/memdir/memdir.ts`](../../src/memdir/memdir.ts#L34)。

### 7.3 四种内容类型

| 类型 | 保存什么 | 不应保存什么 |
| --- | --- | --- |
| `user` | 用户角色、目标、知识背景、沟通偏好 | 与工作无关的负面判断、敏感画像 |
| `feedback` | 用户纠正过或明确认可过的协作方式；最好记录 Why 和 How to apply | 一次性指令、只对当前回合有用的偏好 |
| `project` | 代码/Git 无法推导的目标、截止时间、事故背景、决策动机 | 架构快照、文件结构、调试修复步骤 |
| `reference` | 外部权威信息的位置，如 Linear 项目、Slack 频道、Grafana 面板 | 把可能变化的外部内容全文复制进记忆 |

显式排除项包括：代码模式、架构、文件路径、Git 历史、修复配方、已写入 `CLAUDE.md` 的内容和当前会话临时状态。即使用户说“保存本周 PR 列表”，提示词也要求追问真正非显而易见、值得跨会话保留的部分。

代码依据：[`src/memdir/memoryTypes.ts`](../../src/memdir/memoryTypes.ts#L14)、[`src/memdir/memoryTypes.ts`](../../src/memdir/memoryTypes.ts#L181)。

## 8. 长期记忆如何写入

### 8.1 主 Agent 直接写

`loadMemoryPrompt()` 明确告诉主 Agent：

- 用户明确要求记住时，立即选择合适类型写入。
- 用户要求忘记时，查找并删除相关条目。
- 先检查现有记忆，尽量更新而不是制造重复。
- 主题化组织而非按时间堆日志。

默认 auto-memory 和 Agent memory 路径在文件权限层有 read/write carve-out，因为默认位置位于通常被视为危险目录的 `~/.claude`。但 Cowork 完整路径 env override 不享受自动写放行，需要调用方配置普通 allow rule；这是为了避免任意 SDK 指定目录获得静默写权限。

代码依据：[`src/memdir/memdir.ts`](../../src/memdir/memdir.ts#L199)、[`src/utils/permissions/filesystem.ts`](../../src/utils/permissions/filesystem.ts#L1553)。

### 8.2 回合结束后台提取

当编译期 `EXTRACT_MEMORIES`、运行期开关和模式条件都满足时，完整 query loop 结束、模型给出无工具调用的最终回答后，`stopHooks` 会 fire-and-forget 调用 `executeExtractMemories()`。

后台提取的执行过程：

```mermaid
sequenceDiagram
    participant M as Main Agent
    participant S as stopHooks
    participant E as Extraction Agent
    participant D as Memory Directory

    M->>S: 最终回答，无待执行 tool call
    S->>E: fork 当前完整对话与 prompt cache
    E->>D: 扫描主题文件 frontmatter manifest
    E->>E: 判断新增消息中是否有可持久化事实
    E->>D: Read / Grep / Glob
    E->>D: 仅在 memory 目录 Edit / Write
    E-->>S: 写入的文件路径
    S-->>M: 可选 memory_saved 系统通知
```

关键实现细节：

- 它是主对话的“完美 fork”，复用 prompt cache，但 `skipTranscript: true`，不把后台过程写入主 transcript。
- 用 `lastMemoryMessageUuid` 作为游标，只分析上次成功提取后的新增消息。
- 如果 compact 已移除游标对应消息，退化为统计全部可见消息，而不是永久停止。
- 如果主 Agent 在该范围已经 Edit/Write auto-memory，后台提取直接跳过并推进游标，避免同一回合重复写。
- 默认每个符合条件回合都可运行，但 `tengu_bramble_lintel` 可调节每 N 个回合运行一次。
- 同一时间只允许一个 extraction；重叠请求只保留最新 context，当前任务结束后补跑一次 trailing extraction。
- 成功后推进游标；异常时不推进，下次重新考虑这段消息。
- 最多 5 个 Agent turn，避免后台 Agent 陷入验证或探索循环。

后台 Agent 的权限被严格收窄：

- Read/Grep/Glob 可用。
- Bash 仅允许工具自身判定为只读的命令。
- Edit/Write 只能落在 auto-memory 目录内。
- MCP、Agent、写能力 Bash 和其他工具都会被拒绝。

这使自动提取成为一个 best-effort 的受限异步任务，不会因为提取失败阻断用户主流程。

代码依据：[`src/query/stopHooks.ts`](../../src/query/stopHooks.ts#L131)、[`src/services/extractMemories/extractMemories.ts`](../../src/services/extractMemories/extractMemories.ts#L1)、[`src/services/extractMemories/extractMemories.ts`](../../src/services/extractMemories/extractMemories.ts#L121)、[`src/services/extractMemories/extractMemories.ts`](../../src/services/extractMemories/extractMemories.ts#L169)、[`src/services/extractMemories/extractMemories.ts`](../../src/services/extractMemories/extractMemories.ts#L291)。

### 8.3 Auto-dream：跨多会话整理

auto-dream 是第二层异步维护机制，目标不是逐回合抽取，而是定期整理已经积累的日志、transcript 和主题文件：

- 默认调度参数是距离上次 consolidation 至少 24 小时，且至少有 5 个其他 session 更新过。
- 时间门通过但 session 数不足时，session 扫描有 10 分钟节流。
- 使用 `.consolidate-lock` 防止多个进程同时整理；陈旧 holder 可恢复。
- forked Agent 读取最近 session 和 memory 内容，去重、修正矛盾、拆分过大的主题、删除过时事实并重建精简 `MEMORY.md`。
- 仍复用 `createAutoMemCanUseTool()`，只能在 memory 目录写。
- `autoDreamEnabled` 用户设置优先于远端默认开关。

assistant/KAIROS 长会话模式还有一条特殊路径：新事实先追加到 `logs/YYYY/MM/YYYY-MM-DD.md`，夜间 dream 再把 daily logs 蒸馏成主题文件和 `MEMORY.md`。这避免“永久会话”频繁重写同一个索引。

代码依据：[`src/services/autoDream/autoDream.ts`](../../src/services/autoDream/autoDream.ts#L1)、[`src/services/autoDream/consolidationPrompt.ts`](../../src/services/autoDream/consolidationPrompt.ts#L10)、[`src/memdir/paths.ts`](../../src/memdir/paths.ts#L242)、[`src/memdir/memdir.ts`](../../src/memdir/memdir.ts#L319)。

## 9. Auto-memory 的启用与关闭

`isAutoMemoryEnabled()` 按“第一个明确来源生效”的顺序判断：

1. `CLAUDE_CODE_DISABLE_AUTO_MEMORY=true/1`：关闭。
2. 同一变量显式 false/0：开启。
3. `CLAUDE_CODE_SIMPLE`（`--bare`）：关闭。
4. 远程 CCR 且没有持久 memory mount：关闭。
5. settings 中 `autoMemoryEnabled`：使用配置值，支持项目级 opt-out。
6. 默认开启。

`--bare` 同时跳过 auto-memory、后台提取、auto-dream 和自动 `CLAUDE.md` 发现；但显式 `--add-dir` 仍可触发相应目录的指令加载。

`/memory` UI 可：

- 打开或新建 User/Project 指令文件。
- 展示已加载、`@include` 和动态 memory 文件。
- 打开 auto/team/agent memory 文件夹。
- 切换 `autoMemoryEnabled` 和 `autoDreamEnabled`。

代码依据：[`src/memdir/paths.ts`](../../src/memdir/paths.ts#L22)、[`src/main.tsx`](../../src/main.tsx#L976)、[`src/commands/memory/memory.tsx`](../../src/commands/memory/memory.tsx#L1)、[`src/components/memory/MemoryFileSelector.tsx`](../../src/components/memory/MemoryFileSelector.tsx#L50)。

## 10. Team memory 的同步语义

Team memory 是源码中最接近“共享知识库”的层，但底层仍是 Markdown 文件。

### 10.1 启用条件

必须同时满足：

- 编译期包含 `TEAMMEM`。
- auto-memory 开启。
- GrowthBook `tengu_herring_clock` 开启。
- 第一方 Anthropic OAuth 可用并具备 inference/profile scopes。
- 当前仓库存在 `github.com` remote，能得到 repo slug。

setup 会异步启动 watcher。它先 pull，再无条件监听本地 team 目录；即使服务端暂时没有任何内容，也必须启动 watcher，才能捕获团队的第一条本地记忆。

### 10.2 Pull

- GET 支持 ETag / `If-None-Match`，304 时跳过。
- 服务端内容按 key 覆盖本地同名文件，即 pull 是 server-wins-per-key。
- 只在内容变化时写磁盘，避免无意义更新 mtime、触发 watcher 和使 memory cache 失效。
- 若确实写入，会清除 `getMemoryFiles` 缓存。

### 10.3 Push

- watcher 对变更做 2 秒 debounce。
- 本地文件按 SHA-256 与 `serverChecksums` 比较，只上传差异 key。
- PUT 是 upsert；未出现在本次 PUT 的 server key 被保留。
- body 约 200 KB 分批，单文件上限 250,000。
- 412 冲突时最多重试 2 次：只拉服务端 hashes，重算 delta，不下载正文。
- 对同一个 key 的并发编辑不做内容 merge。由本地编辑触发的 push 采用 local-wins，以避免刚写的本地内容静默丢失。
- 本地删除**不会传播**到服务端；下一次 pull 会把服务端文件恢复回来。

这不是 Git 式三方合并，也不是 CRDT，而是“服务端 key-value upsert + ETag + 内容 hash delta”。

### 10.4 安全

- 写路径先做 `resolve()` containment，再解析最深已存在祖先的 realpath，防 `..`、prefix、symlink、dangling symlink、URL 编码和 Unicode normalization 穿越。
- FileWrite/FileEdit 在工具输入验证阶段扫描新内容中的潜在 secret，发现后拒绝写 team memory。
- push 前再次使用基于 gitleaks 模式的 client-side secret scanner；命中文件会跳过上传，只记录 secret 类型，不记录值。

代码依据：[`src/services/teamMemorySync/index.ts`](../../src/services/teamMemorySync/index.ts#L1)、[`src/services/teamMemorySync/index.ts`](../../src/services/teamMemorySync/index.ts#L760)、[`src/services/teamMemorySync/index.ts`](../../src/services/teamMemorySync/index.ts#L869)、[`src/services/teamMemorySync/watcher.ts`](../../src/services/teamMemorySync/watcher.ts#L1)、[`src/memdir/teamMemPaths.ts`](../../src/memdir/teamMemPaths.ts#L223)、[`src/services/teamMemorySync/teamMemSecretGuard.ts`](../../src/services/teamMemorySync/teamMemSecretGuard.ts#L3)。

## 11. 自定义 Agent 记忆与快照

自定义 Agent 的 memory 配置会让 `getSystemPrompt()` 在原 Agent prompt 后拼接 `loadAgentMemoryPrompt()`。与主 auto-memory 不同，它没有 `getClaudeMds()` 等价层，因此 builder 会直接读取并附上该 Agent 的 `MEMORY.md` 内容。

三个 scope 的意图不同：

- user：跨项目通用，记忆应更抽象。
- project：针对当前项目，并可随 `.claude/agent-memory/` 进入版本控制与团队共享。
- local：针对项目和当前机器，不进入版本控制。

实验性 `AGENT_MEMORY_SNAPSHOT` 还支持把项目中的 snapshot 初始化到本地 Agent memory：

- 本地没有 `.md` 时直接 initialize。
- snapshot 比上次 synced timestamp 更新时标记 `prompt-update`，由主流程提示合并/替换。
- `.snapshot-synced.json` 记录同步来源时间。

此外，相关性召回遇到 `@agent-name` 时会搜索该 Agent 的独立目录，说明 Agent memory 同时具备“创建时全量入口注入”和“主线程提及时按需召回”两条使用方式。

代码依据：[`src/tools/AgentTool/agentMemory.ts`](../../src/tools/AgentTool/agentMemory.ts#L100)、[`src/tools/AgentTool/agentMemorySnapshot.ts`](../../src/tools/AgentTool/agentMemorySnapshot.ts#L1)、[`src/tools/AgentTool/loadAgentsDir.ts`](../../src/tools/AgentTool/loadAgentsDir.ts#L260)。

## 12. 为什么 session memory 不是长期记忆

Session Memory 也会写一个 Markdown 文件：

```text
<projectDir>/<sessionId>/session-memory/summary.md
```

但其目标是压缩当前会话：后台 forked Agent 周期性更新会话笔记，compact 时用该文件代替传统的即时摘要 API 调用，再保留最近一段原始消息。

默认阈值：

- 当前上下文达到 10,000 tokens 后初始化。
- 距上次提取至少增长 5,000 tokens。
- 通常还要求 3 次工具调用；若最后一个 assistant turn 没有工具调用，可在自然停顿点仅凭 token 阈值触发。

它只允许后台 Agent Edit 当前 `summary.md`，并使用 `lastSummarizedMessageId` 确定 compact 边界。恢复旧 session 时可以继续利用该文件，但它不会自动进入新 session，也不参与 auto-memory 的项目级主题召回。

因此：

- auto-memory 回答“下次新会话我应该记得什么”；
- session memory 回答“当前长会话压缩后不能丢什么”。

代码依据：[`src/utils/permissions/filesystem.ts`](../../src/utils/permissions/filesystem.ts#L257)、[`src/services/SessionMemory/sessionMemoryUtils.ts`](../../src/services/SessionMemory/sessionMemoryUtils.ts#L16)、[`src/services/SessionMemory/sessionMemory.ts`](../../src/services/SessionMemory/sessionMemory.ts#L1)、[`src/services/compact/sessionMemoryCompact.ts`](../../src/services/compact/sessionMemoryCompact.ts#L506)。

## 13. Transcript 的角色

主 session transcript 默认保存在项目命名空间中的：

```text
~/.claude/projects/<sanitized-cwd>/<sessionId>.jsonl
```

它是 append-only 的消息/元数据日志，带 `uuid`、`parentUuid` 等信息，可构建分支对话链并支持 `/resume`。subagent transcript 放在 session 子目录中。

auto-memory prompt 把 transcript 搜索明确标成“last resort”：

1. 先 grep topic memory files。
2. 找不到时再 grep `.jsonl` transcript。

原因很直接：transcript 大、噪声多、按会话组织；auto-memory 已经是从 transcript 中蒸馏出的跨会话语义层。auto-dream 也会扫描近期 session，进一步把历史整理成长期主题记忆。

代码依据：[`src/utils/sessionStorage.ts`](../../src/utils/sessionStorage.ts#L199)、[`src/utils/sessionStorage.ts`](../../src/utils/sessionStorage.ts#L436)、[`src/memdir/memdir.ts`](../../src/memdir/memdir.ts#L375)。

## 14. 缓存、重载与一致性

### 14.1 两层缓存

- `getMemoryFiles` 是 memoized 的文件发现/读取结果。
- `getUserContext` 也被 memoize，并包在 `getMemoryFiles` 外层。

只清 inner cache 不足以让下一回合重读文件，因为 outer `getUserContext` 可能直接命中。因此 compact 后的 cleanup 同时：

1. 清 `getUserContext.cache`。
2. `resetGetMemoryFilesCache('compact')`。
3. 清 system prompt sections。

这样压缩后重建上下文时会重新加载最新 `CLAUDE.md` 和 memory index，并可触发 `InstructionsLoaded` hook。

### 14.2 写后可见性

长期记忆写入磁盘后不意味着当前已构建的 user context 会被原地改写：

- 主 Agent 自己刚写的内容仍在当前消息链里，所以本回合通常不需要重新注入。
- 开启相关性召回时，未来用户回合会重新扫描主题 frontmatter，新记忆可以被 selector 找到。
- 新 session 一定会重新构建 context。
- compact、worktree 切换、resume 切换、显式 `/memory` 入口等路径会清理相关缓存。

团队 initial pull 在 setup 中异步启动。pull 写入后会清 `getMemoryFiles` cache，但如果外层 user context 已经构建，当前上下文不一定立即重建；后续重载或按需读取才会看到最新入口。这是异步启动与 prompt cache 稳定性之间的取舍。

代码依据：[`src/utils/claudemd.ts`](../../src/utils/claudemd.ts#L1115)、[`src/services/compact/postCompactCleanup.ts`](../../src/services/compact/postCompactCleanup.ts#L1)、[`src/services/teamMemorySync/index.ts`](../../src/services/teamMemorySync/index.ts#L825)。

## 15. 安全边界汇总

| 风险 | 源码措施 |
| --- | --- |
| 恶意仓库把 auto-memory 指到敏感目录 | `autoMemoryDirectory` 不接受 projectSettings 来源；路径必须绝对且不能是根、UNC、含 NUL |
| `@include` 灌入二进制或无限递归 | 文本扩展名白名单、深度 5、processed path 和 symlink 去重 |
| 外部文件被项目静默加载 | Project/Local external include 默认需要批准；可显示 warning |
| 后台提取 Agent 越权 | 工具 allowlist；Bash 只读；Edit/Write 仅 memory 根目录；最多 5 turns |
| team key 目录穿越 | decode/Unicode/backslash/absolute path 拒绝；resolve + realpath containment |
| team memory 泄露凭据 | 写工具前 secret guard + 上传前二次扫描；只报告类型，不报告 secret 值 |
| 截断内容被误当成完整文件编辑 | `contentDiffersFromDisk` + `rawContent` + `isPartialView`，Edit/Write 要求显式 Read |
| 旧记忆被当成当前事实 | mtime freshness warning + prompt 中强制验证当前代码/资源 |
| 共享记忆冲突 | ETag、hash delta、有限冲突重试；同 key 明确 local-wins，不伪装成自动 merge |

## 16. 端到端时序

```mermaid
sequenceDiagram
    participant CLI as Claude Code 启动
    participant P as Prompt Builder
    participant F as Filesystem
    participant L as LLM Main Agent
    participant R as Relevance Selector
    participant X as Extraction/Dream Agent

    CLI->>P: 初始化配置、工作目录、feature gates
    P->>F: ensure auto/team memory dir
    P->>P: loadMemoryPrompt（操作规范）
    P->>F: getMemoryFiles（Managed→User→Project/Local→入口）
    P->>L: system prompt + user context

    Note over L,R: 用户新回合
    par 主推理
        L->>L: 处理用户问题
    and 可选相关性预取
        R->>F: 扫描主题 frontmatter
        R->>R: 选择最多 5 个文件
    end
    R-->>L: 若及时完成，后续迭代注入 relevant_memories
    L->>F: 可选直接写 topic + MEMORY.md
    L-->>CLI: 最终回答

    opt 开启后台提取且主 Agent 未直接写
        CLI->>X: fork 新增消息
        X->>F: 受限 Edit/Write memory files
    end

    opt 达到 auto-dream 时间/session 门槛
        CLI->>X: fork consolidation
        X->>F: 去重、修正、整理索引
    end

    Note over CLI,F: 下次新会话或 compact 重载后，磁盘结果重新进入上下文
```

## 17. 设计取舍与局限

### 17.1 优点

- **透明可编辑**：所有长期记忆是 Markdown，用户可通过 `/memory` 或编辑器查看和修正。
- **作用域清晰**：管理员、用户、项目、本地、团队、Agent 相互分层。
- **成本可控**：索引常驻、正文按需；有行数、字符数、单文件、单回合和会话累计预算。
- **不依赖专用数据库**：离线、本地和 Git 工作流都容易兼容。
- **可审计**：InstructionsLoaded hooks、访问 telemetry、磁盘 diff 都能观察行为。
- **安全边界明确**：自动写 Agent 权限被收窄，团队同步有额外 secret 和路径防护。

### 17.2 局限

- **记忆质量依赖模型判断**：是否值得保存、分类、去重、何时过时主要由 prompt 约束，不是确定性知识抽取。
- **没有事务**：主题文件与 `MEMORY.md` 是两步写；中途失败可能造成孤儿文件或悬空索引。
- **没有通用语义向量检索**：当前相关性分支先看 frontmatter manifest，再由 side model 选文件；description 质量直接决定召回率。
- **异步结果不保证本回合命中**：prefetch 零等待，后台提取也是 best-effort。
- **优先级是文本语义而非形式化覆盖**：两个 `CLAUDE.md` 冲突时没有 AST 合并或强制 resolver。
- **团队冲突不合并正文**：同 key 并发编辑会 local-wins，可能覆盖他人更新。
- **删除同步不完整**：本地删除 team file 不会删除服务端副本。
- **部分注释与实现有漂移**：例如 `@include` 的先后顺序；分析和调试应以执行代码为准。
- **大量行为受灰度开关影响**：不同构建、账户、远程模式和交互模式可能走不同路径。

## 18. 一句话心智模型

可以把 Claude Code 的长期记忆理解为一个小型分层知识管理系统：

```text
CLAUDE.md = 人维护的、确定性加载的规则
MEMORY.md = 机器维护的、受预算约束的目录
topic files = 真正的长期语义内容
relevance prefetch = 查询时的按需召回器
extract/dream agents = 写入与整理器
team sync = 文件级共享复制层
session summary = 当前长会话的压缩缓存
transcript = 原始历史与最终兜底
```

所以，Claude Code 所谓“记住”并不是让模型参数发生长期变化，而是让模型在未来会话开始或处理相关问题时，**重新读到经过分层、筛选和预算控制的持久文本**。

## 19. 关键源码索引

| 主题 | 主要文件 |
| --- | --- |
| `CLAUDE.md` 发现、解析、include、rules、注入格式 | [`src/utils/claudemd.ts`](../../src/utils/claudemd.ts) |
| user/system context 组装 | [`src/context.ts`](../../src/context.ts) |
| memory system prompt 接入点 | [`src/constants/prompts.ts`](../../src/constants/prompts.ts) |
| auto-memory 路径、开关、override | [`src/memdir/paths.ts`](../../src/memdir/paths.ts) |
| memory prompt、入口截断、搜索提示 | [`src/memdir/memdir.ts`](../../src/memdir/memdir.ts) |
| 四种记忆类型与 stale guidance | [`src/memdir/memoryTypes.ts`](../../src/memdir/memoryTypes.ts) |
| frontmatter 扫描 | [`src/memdir/memoryScan.ts`](../../src/memdir/memoryScan.ts) |
| 相关性选择 | [`src/memdir/findRelevantMemories.ts`](../../src/memdir/findRelevantMemories.ts) |
| prefetch、动态 nested memory、附件预算 | [`src/utils/attachments.ts`](../../src/utils/attachments.ts) |
| prefetch 在 agentic loop 中的启动与收集 | [`src/query.ts`](../../src/query.ts) |
| 回合结束触发 | [`src/query/stopHooks.ts`](../../src/query/stopHooks.ts) |
| 后台长期记忆提取 | [`src/services/extractMemories/extractMemories.ts`](../../src/services/extractMemories/extractMemories.ts) |
| 定期 consolidation | [`src/services/autoDream/autoDream.ts`](../../src/services/autoDream/autoDream.ts) |
| 团队记忆路径与安全 | [`src/memdir/teamMemPaths.ts`](../../src/memdir/teamMemPaths.ts) |
| 团队同步协议 | [`src/services/teamMemorySync/index.ts`](../../src/services/teamMemorySync/index.ts) |
| 团队目录 watcher | [`src/services/teamMemorySync/watcher.ts`](../../src/services/teamMemorySync/watcher.ts) |
| Agent 独立记忆 | [`src/tools/AgentTool/agentMemory.ts`](../../src/tools/AgentTool/agentMemory.ts) |
| 会话记忆 | [`src/services/SessionMemory/sessionMemory.ts`](../../src/services/SessionMemory/sessionMemory.ts) |
| 会话记忆用于 compact | [`src/services/compact/sessionMemoryCompact.ts`](../../src/services/compact/sessionMemoryCompact.ts) |
| transcript 存储和恢复 | [`src/utils/sessionStorage.ts`](../../src/utils/sessionStorage.ts) |
| 文件读写权限 carve-out | [`src/utils/permissions/filesystem.ts`](../../src/utils/permissions/filesystem.ts) |
| `/memory` UI | [`src/components/memory/MemoryFileSelector.tsx`](../../src/components/memory/MemoryFileSelector.tsx) |
