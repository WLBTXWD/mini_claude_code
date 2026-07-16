# Mini Claude Code

一个用于学习和简洁复刻 Claude Code 核心技术思想的 Python 项目。

本项目不会一比一照搬 Claude Code。每个核心模块在实现前，都要先研究仓库
`/src` 中对应的 Claude Code 源码，记录它解决的问题、关键不变量和生命周期，
再实现适合 Mini 版本的最小方案。研究与实现计划见
[`doc/plans/master_refactor_plan.md`](doc/plans/master_refactor_plan.md)。

## 当前范围

当前版本只支持以下模型：

- `deepseek-v4-flash`
- `deepseek-v4-pro`

现有基础能力包括异步 Agent Loop、流式输出、工具编排、JSONL 会话历史、长期
记忆、上下文压缩和子 Agent。权限、Plan Mode、Worktree 等能力将在完成对应
Claude Code 源码研究后继续重构。

## 安装

建议使用项目虚拟环境：

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
```

Linux 或 macOS 下将解释器路径替换为 `.venv/bin/python`。

## 配置

API Key 只能通过环境变量提供：

```bash
export DEEPSEEK_API_KEY="sk-..."
```

PowerShell：

```powershell
$env:DEEPSEEK_API_KEY = "sk-..."
```

可选项目配置文件为 `.mini_claude_code/config.yaml`：

```yaml
provider: deepseek
base_url: https://api.deepseek.com
model: deepseek-v4-pro
max_turns: 100
verify_ssl: true
auto_compact_enabled: true
trace_enabled: true
trace_level: info
```

支持的环境变量覆盖项：

- `DEEPSEEK_BASE_URL`
- `DEEPSEEK_MODEL`
- `MAX_TURNS`
- `MINI_CLAUDE_CODE_VERIFY_SSL`
- `MINI_CLAUDE_CODE_TRACE_ENABLED`
- `MINI_CLAUDE_CODE_TRACE_LEVEL`

优先级为：当前会话 `/model` 覆盖 > 环境变量 > 项目 YAML > 默认值。配置在
启动时加载一次，当前不支持热加载。SSL 验证默认开启。

## 运行

```bash
.venv/Scripts/python main.py
```

交互命令：

- `/help`：查看帮助
- `/clear`：开始新会话并保存旧会话
- `/resume [id]`：恢复历史会话，支持唯一 ID 前缀
- `/memory`：查看长期记忆和最近会话
- `/model <name>`：切换当前会话模型
- `/cost`：查看 token 用量
- `/exit`：退出并落盘

## 运行时结构

`AppRuntime` 是应用资源和当前 conversation 的唯一所有者：

```text
main.py
  └─ AppRuntime
       ├─ AppConfig（启动时不可变快照）
       ├─ LLMClient（退出时确定性关闭）
       ├─ HistoryStore（退出时确定性落盘）
       ├─ LocalTracer（本地结构化诊断与 span）
       └─ ActiveConversation
            ├─ SessionState
            ├─ PromptManager
            ├─ AgentLoop（同一会话跨用户 turn 复用）
            └─ messages
```

`/clear`、`/resume` 和 `/model` 通过 Runtime 的原子状态转换更新相关对象，避免
全局状态和 REPL 局部引用不一致。`AgentLoop` 仍保留兼容性的全局 Session
fallback，但正常 CLI 主路径使用显式依赖注入。

关键目录：

```text
agents/     子 Agent 定义、运行和后台任务
cli/        配置加载、命令、终端渲染和 REPL
core/       Runtime、Agent Loop、Prompt 和 Compact
history/    JSONL 会话持久化
llm/        DeepSeek OpenAI-compatible 客户端
memory/     文件型长期记忆
state/      SessionState 数据结构及兼容入口
tools/      工具定义、注册和编排
observability/ 本地 JSONL Trace、span 与敏感信息脱敏
doc/        重构计划、源码研究与设计记录
src/        Claude Code 本地源码研究快照（不参与 Mini 运行）
tests/      离线特征测试与回归测试
```

## 本地 Trace

结构化 Trace 默认启用，写入项目 `.traces/<session-id>.jsonl`。每个事件包含
递增序号、query/model/tool 等 span 的父子关系、耗时和有限的诊断属性。
Prompt、thinking、工具输入和工具结果不会写入 Trace；API Key、Bearer token
等敏感值还会在写入前递归脱敏。

`trace_level` 支持 `debug`、`info`、`warning`、`error`。代码中的注释重点说明
span 并发关联、隐私边界和资源关闭原因，避免为显而易见的语句增加噪声。

### Trace Viewer

交互会话中使用 `/trace` 打开当前会话的离线时间线。也可以按会话 ID 前缀或
JSONL 路径查看其他文件：

```text
/trace
/trace 446549f7
/trace "D:\path with spaces\trace.jsonl"
```

不启动聊天、不配置 API Key 时，可以使用独立入口：

```bash
.venv/Scripts/python main.py trace .traces/<session-id>.jsonl
```

Viewer 在系统临时目录生成一次性 HTML 快照并交给默认浏览器打开，不启动本地
服务器，也不加载外部资源。页面按 `trace_id` 和 query 分组，提供耗时时间线与
逐行事件表；损坏行、无效时间戳和未闭合 span 会显示为诊断信息。

## 测试

```bash
.venv/Scripts/python -m pytest -q -p no:cacheprovider
```

离线测试不调用真实模型 API。需要验证真实服务时，在提供有效
`DEEPSEEK_API_KEY` 后单独运行双模型冒烟测试：

```bash
.venv/Scripts/python scripts/smoke_deepseek_models.py
```

冒烟脚本使用生产环境的流式客户端依次调用两个目标模型，只输出成功状态和
token 用量，不会输出、保存或修改 API Key。

最近一次真实验收：2026-07-16，两个目标模型均通过。

## 模块重构流程

每个后续模块都遵循同一门禁：

1. 确定 Mini 模块边界和用户行为。
2. 完整研究 `/src` 中对应 Claude Code 实现及其调用链。
3. 输出源码证据、关键思想、舍弃项和 Mini 设计。
4. 先建立或更新特征测试，再做小步实现。
5. 运行离线回归；涉及模型行为时再执行受控真实 API 冒烟测试。

研究记录模板见
[`doc/plans/module_research_template.md`](doc/plans/module_research_template.md)。
