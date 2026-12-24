<div align="center"><sub>
<a href="../../README.md">English</a> | 简体中文
</sub></div>

<h1 align="center">AgentLoom</h1>

<p align="center">
  <strong>在同一个多 Agent 工作流中混用 smolagents 和 Pi。</strong>
</p>

<p align="center">
  在 YAML 中为每个 Supervisor 和 Worker 选择运行时。可以单独切换一个 Agent，也可以让所有 Agent 使用同一种运行时。
</p>

<p align="center">
  <a href="https://github.com/linora-u/AgentLoom/actions/workflows/tests.yml"><img alt="tests" src="https://github.com/linora-u/AgentLoom/actions/workflows/tests.yml/badge.svg"></a>
  <a href="https://www.python.org/downloads/"><img alt="python >=3.12" src="https://img.shields.io/badge/python-%3E%3D3.12-3776AB?logo=python&logoColor=white"></a>
  <img alt="version 1.0.1" src="https://img.shields.io/badge/version-1.0.1-007EC6">
</p>

AgentLoom 负责协调各个 Agent，每种运行时保留自己的执行循环。在 YAML 中定义
Worker 接口和权限后，即可通过 CLI 或 Python API 运行应用，查看检查点和审计记录。

## 核心价值

### 按 Agent 切换运行时

在每个 Agent 的 YAML 中设置 `agent_runtime: smolagents` 或 `agent_runtime: pi`。
同一个 Supervisor 可以在一次运行中调用两种运行时的 Worker。下面两个示例交换了
Supervisor 和 Worker 的运行时，Worker 提供的接口始终是 `inspect_note(query)`。

| Supervisor 配置 | Worker 配置 | Worker 使用的工具 |
|---|---|---|
| [smolagents](../../applications/mixed_runtime_validation/workflows/smol_to_pi.yaml) | [Pi](../../applications/mixed_runtime_validation/workflows/worker_agents/pi_reader.yaml) | `read` |
| [Pi](../../applications/mixed_runtime_validation/workflows/pi_to_smol.yaml) | [smolagents](../../applications/mixed_runtime_validation/workflows/worker_agents/smol_reader.yaml) | `read_file` |

[`model_type`](llm_config.md) 单独选择模型配置，配置中的 `adapter` 决定请求协议，例如 OpenAI Responses。
在新任务中切换运行时，请确认模型配置、工具和 `runtime_options` 与所选运行时匹配。
恢复已有检查点时，必须使用创建它的运行时和版本。

### Worker 会成为类型化工具

Supervisor 通过 `worker_agents` 显式选择 Worker；每个被选中的 Worker 会自动成为
以自身 `name` 和 `description` 命名、说明的可调用 Tool。简单 Worker 的 Tool 无参数，
任务来自自己的 YAML `task`，默认返回文本；复杂 Worker 使用 Draft 2020-12
`input_schema` / `output_schema` 声明由 Runtime 真正执行的结构化契约。

### Run 产出证据，不靠解析终端猜状态

每个已分配存储的 Run 都有独立的 `run_id`、manifest 和带版本的生命周期事件；
启用文件日志时还会生成有界日志，并保留审计记录和产物。逻辑任务使用稳定的
`task_id` 恢复。CLI JSON/JSONL 和 Python API 读取同一份权威状态。预检
拒绝发生在 Run 及其存储分配之前。

### 长任务有明确的完成责任人

Goal Mode 让根 Supervisor 跨 continuation 和 Worker 调用持续推进同一个目标。
只有根 Supervisor 能携带证据完成 Goal；启用 checkpoint 时，中断后可恢复目标和已完成工作。

### 记忆有审核边界

[Self-Learning v6](self_learning.md) 分开保存可搜索历史和经过证据门禁的记忆。
  Fact 和 Experience 候选需通过证据门禁及作用域审批策略；提升到 Project
  级别必须由人工发起。

### 扩展不会隐式获得权限

Skill 是按需加载的模型上下文包。Hook 是独立显式授权的 Runtime 代码。内置 Tool
的元数据可以在不导入实现的情况下发现；真正的 Tool、文件、Shell 和 MCP 权限
仍由 Agent 配置与权限策略决定。

## 快速开始

源码安装器使用 uv 创建独立、锁定依赖的 Python 虚拟环境，并安装当前版本的
`agentloom` 和 `loom` 命令：

```bash
git clone https://github.com/linora-u/AgentLoom.git
cd AgentLoom
./install
```

目前支持 macOS 和 Linux Shell，需要 Git 与 Bash。安装器会通过官方安装器补齐
`uv`，再把虚拟环境安装到当前仓库的 `.venv`，命令包装和安装记录放在仓库的
`.agentloom`，无需手动激活环境。设置 `AGENTLOOM_INSTALL_DIR=/path/to/install`
可自定义安装根目录，虚拟环境位于该目录的 `venv`。打开新终端后验证：

```bash
agentloom --help
loom --help
```

默认安装 smolagents 和专业代码工具。**要混用两种运行时**，保留默认安装，
准备好 Node.js 22.19+ 和 npm，再安装 Pi SDK。

```bash
loom runtime install pi
```

只用 Pi 时可执行 `./install --runtime pi`。Node.js 代理模式的版本要求和锁定依赖的
安装命令见[运行时安装指南](../en/runtime_installation.md)。

### 配置模型和扩展

从 [config/system.yaml](../../config/system.yaml) 开始。设置 `powerful`、`fast` 和记忆审核使用的
`summary` 的协议、端点和模型名。应用可以在自己的 `config/system.yaml` 中完整替换同名模型。
每个 Agent 在 YAML 中用 `model_type` 选择模型。

密钥写入同级的 `config/model.local.yaml`。Git 会忽略这个文件，其中只需填写要覆盖的字段。

```yaml
model:
  powerful:
    api_key: "<api-key>"
  fast:
    api_key: "<api-key>"
  summary:
    api_key: "<api-key>"
```

Pi 订阅模型使用 Pi 登录。升级旧项目时，把 `model.yaml` 的公开配置移入 `system.yaml`，
密钥移入 `model.local.yaml`，核对后移走旧文件。同一级同时声明两份模型配置会直接报错。

| 想改什么 | 去哪里改 |
| --- | --- |
| 公共模型、Trace 记录方式 | 项目或应用的 `config/system.yaml` |
| Worker 路径和并发 | 应用 `config/system.yaml` 中的 `agents` |
| 单个 Agent 的任务、运行时、模型选择、工具和 Hook | `workflows/*.yaml` |
| 自定义工具、完成检查、Trace 记录器 | 在 `extensions/` 等可导入的 Python 包里写函数，直接在相应 YAML 中指定 `module` 和 `function` |

一次运行共用一个 [Trace 记录器](config-overview.md)，[Hook](hooks.md) 可以按 Agent 配置。
运行以下命令查看最终配置及来源。它不会启动任务或调用模型。

```bash
loom config show applications/mixed_runtime_validation/workflows/smol_to_pi.yaml
```

### 试跑双向调用

安装两种运行时后，选用支持结构化工具调用的默认模型，运行[混用示例](../../applications/mixed_runtime_validation/)。
两次运行都应从同一个文件中读出 `MIXED-ALPHA-8149`。

```bash
loom run applications/mixed_runtime_validation/workflows/smol_to_pi.yaml
loom run applications/mixed_runtime_validation/workflows/pi_to_smol.yaml
```

## 定义 Application

Application 将 Supervisor、Worker、提示词、可选 Tool 和输出放在一起：

```text
applications/release_review/
├── workflows/
│   ├── release_review_agent.yaml
│   └── worker_agents/
│       ├── api_reviewer.yaml
│       └── test_reviewer.yaml
├── config/
│   ├── system.yaml             # 可选的 Application 覆盖配置
│   └── prompts/reviewer.md     # 可选的 Agent system prompt 正文
├── skills/                     # 可选的私有 Skill
└── sysprompt/                  # 可选的 runtime 提示词模板
```

在这个例子中，Pi Supervisor 把 API 审查交给 smolagents Worker。
每个 Agent 的运行时参数都写在自己的 `runtime_options` 中。

```yaml
name: "release_review"
agent_runtime: "pi"
description: "Review an API release and its test evidence."
model_type: "powerful"
system_prompt:
  path: config/prompts/reviewer.md

worker_agents:
  - path: "workflows/worker_agents/api_reviewer.yaml"
  - path: "workflows/worker_agents/test_reviewer.yaml"

task: |
  Ask both Workers for evidence, reconcile conflicts, and return one release decision.

tools: []
runtime_options:
  max_steps: 12
goal:
  enabled: true
```

每个 Worker 声明 Supervisor 看到的接口。省略两个 schema 时 Tool 无参数，
Worker 执行自己的 YAML `task` 并返回文本；只有真实需要类型化 JSON 时才声明：

```yaml
name: "api_reviewer"
agent_runtime: "smolagents"
description: "Review API compatibility risks."
model_type: "fast"

input_schema:
  type: object
  properties:
    request:
      type: string
      description: "Release scope and API diff."
  required: [request]
  additionalProperties: false

output_schema:
  type: object
  properties:
    decision:
      type: string
      enum: [compatible, incompatible]
    findings:
      type: array
      items:
        type: string
  required: [decision, findings]
  additionalProperties: false

task: |
  Review the request, cite evidence, and return prioritized findings.

tools: []
worker_agents: []
runtime_options:
  max_steps: 8
```

定义好两个 Worker 并安装两种运行时后，运行 Supervisor。

```bash
loom run applications/release_review/workflows/release_review_agent.yaml
```

也可以让支持 Skill 的编程助手先读取
[`agentloom-framework-skill/SKILL.md`](../../agentloom-framework-skill/SKILL.md)，
再创建文件、校验配置、运行 Application，并检查 `.agentloom` 证据。

## Runtime 模型

<p align="center">
  <img alt="AgentLoom Runtime 架构" src="../assets/agentloom-runtime-architecture.svg">
</p>

Python Runtime 负责模型路由、Worker Tool 生成、并发、权限、Hook、checkpoint 和
证据。确定性的预处理、校验、缓存和输出仍然使用普通 Python 代码。

Runtime 存储将执行尝试和可恢复任务分开：

```text
.agentloom/
├── runs/<application_id>/<run_id>/
│   ├── manifest.json
│   ├── logs/runtime.log
│   ├── audit/
│   └── artifacts/
├── checkpoints/<application_id>/<task_id>/
│   ├── checkpoint.json
│   ├── workers/<worker>/calls/<index>/checkpoint.json
│   ├── todos.json
│   ├── goal.json
│   ├── context_store/
│   └── file-history/
└── workspaces/agents/<application_id>/<agent_path>/
    ├── insights.md
    └── tasks/<task_id>/{context.md,trace.md}
```

Goal、Todo、context-store、file-history 和 Recall 文件只会在对应能力已配置或被使用
时出现。

## 运行与集成

无需新建 Application，即可运行仓库内置的代码审查 Application：

```bash
uv run loom run applications/ai_quality_analysis/workflows/code_review_agent.yaml
```

其他程序负责调度时，使用机器可读的生命周期事件：

```bash
uv run --locked --extra smol --extra code loom run applications/ai_quality_analysis/workflows/code_review_agent.yaml --output-format json
uv run --locked --extra smol --extra code loom run applications/ai_quality_analysis/workflows/code_review_agent.yaml --output-format jsonl
```

在 Python 中调用 `execute_app()`，会返回包含输出、时间、结构化 Goal 状态和
`RunInfo` receipt 的 `ApplicationRunResult`：

```python
from agentloom.app.runner import execute_app

result = execute_app("applications/release_review/workflows/release_review_agent.yaml")
print(result.output, result.run.run_id)
```

框架源码直接放在 `src/app/`、`src/execution/`、`src/runtimes/`、`src/integrations/` 等职责模块中。
安装配置将 `src/` 映射为 Python 包名 `agentloom`，所以上面的导入实际加载
`src/app/runner.py`，磁盘上不需要再套一层 `agentloom` 目录。
在开发环境中通过 Python API 运行混用示例前，先把两种运行时装到同一个环境中。

```bash
uv sync --managed-python --locked --all-groups --extra smol --extra code
.venv/bin/loom runtime install pi
```

命令入口为 `agentloom`、`loom` 和 `python -m agentloom`。旧的 `src.*` 导入和模块命令已移除。

存储分配后的失败携带同一 receipt；若预检阶段拒绝运行，会在分配运行存储前发出
`run.rejected` 事件。详见[结构化 Run API](run_observability.md)。

持久化 Schedule 复用相同的 Application 契约与 Run 生命周期。自动触发由单独的
前台服务负责，需要显式启动：

```bash
agentloom schedules --project /path/to/project serve
```

## 示例 Application

| Application | 展示能力 |
|---|---|
| `ai_quality_analysis` | 十二个专业 Worker 协作完成分阶段代码审查 |
| `repo_map` | 确定性预处理、自底向上 Agent 分析、批处理和进度持久化 |
| `goal_mode_validation` | Goal 显式完成、自动续跑和 checkpoint 恢复 |
| `self_learning_smoke` | Session 历史、记忆提案、证据和审核边界 |

## 文档

| 文档 | 内容 |
|---|---|
| [配置总览](config-overview.md) | 配置分层、合并与隔离 |
| [Agent 配置](agent_config.md) | Supervisor 和 Worker YAML 字段 |
| [Tool Catalog](tool_catalog.md) | 延迟实现加载、Toolset、元数据和扩展规则 |
| [Skills](skills_config.md) | 发现、按需激活与权限边界 |
| [Hooks](hooks.md) | 显式授权、事件、输入转换和失败语义 |
| [Goal Mode](goal_mode.md) | continuation、完成责任、恢复与调度 |
| [Checkpoint 与 Runtime 存储](checkpoint.md) | Run/task 身份、证据、恢复和保留策略 |
| [Self-Learning v6](self_learning.md) | 历史、候选、审核、审批与提升 |
| [结构化 Run API](run_observability.md) | Python receipt、类型化失败、JSON 与 JSONL |

## 开发与支持

```bash
# Framework
uv run --locked --extra smol --extra code pytest tests -q
```

- Issue：[github.com/linora-u/AgentLoom/issues](https://github.com/linora-u/AgentLoom/issues)
- 联系方式：[raine_walker@163.com](mailto:raine_walker@163.com?subject=AgentLoom%20Collaboration)

如果 AgentLoom 对你的项目有帮助，欢迎 Star，或贡献一个边界清晰的 Application、
修复或验证用例。
