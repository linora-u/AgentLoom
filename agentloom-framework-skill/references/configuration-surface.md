# AgentLoom 配置面总览

本文件回答两个问题：一个配置能不能写，以及应该写在哪里。优先以当前代码为准，`docs/en` 是说明材料；两者冲突时，以代码和测试为准，并把冲突记录为待修文档。

## 证据入口

配置相关改动至少交叉看这几类文件：

- 用户文档：`docs/en/config-overview.md`、`agent_config.md`、`goal_mode.md`、`system_config.md`、`llm_config.md`、`skills_config.md`、`hooks.md`、`checkpoint.md`。
- 系统配置加载：`src/config/config.py`、`layered_builder.py`、`config_validation.py`。
- LLM 配置：`src/config/llm_config.py`、`src/runtimes/smolagents/models/model_types.py`、`model_manager.py`。
- Agent 定义与校验：`src/app/definition.py`、`src/app/validation.py`；执行构造：`src/app/factory.py`、`src/app/agent.py`。
- Skill/Hook：`src/execution/skills/parser.py`、`src/execution/skills/catalog.py`、`src/execution/hooks/*`。
- MCP：`src/integrations/mcp/config.py`、`tests/mcp_test/*`。

以上是物理源码位置；Python 导入使用 `agentloom.app`、`agentloom.execution`
等 canonical 名称。标准安装将直接位于 `src/` 的职责模块映射为 `agentloom`，
不支持旧 `src.*` 导入。

## 配置文件与层级

| 配置面 | 写在哪里 | 用途 | 关键规则 |
|---|---|---|---|
| 全局系统配置 | `config/system.yaml` | runtime root、日志、工具、权限、shell、skills、checkpoint 等系统行为 | 存储根与保留策略只在此处生效；应用可覆盖日志和 Trace；字典 deep merge，列表整段替换 |
| 项目模型配置 | `config/system.yaml` 的 `model` | 模型类型、协议、网关、推理参数、限流、重试 | 允许应用按模型名整条覆盖 |
| 私有字段 | 项目或应用 `config/model.local.yaml` | 凭据、请求头和私有参数 | 在同级公开模型之上按字段覆盖，禁止提交 |
| 应用模型覆盖 | `applications/<app>/config/system.yaml` | 当前应用的模型及默认类型 | 同名模型整条替换，其他项目模型保留；Agent YAML 只选择模型类型 |
| 应用级系统覆盖 | `applications/<app>/config/system.yaml` | 当前应用专属的系统行为覆盖 | 从 Agent YAML 路径向上找到最近 `workflows/`，其父目录即 app root |
| Agent YAML | `applications/<app>/workflows/*.yaml` | 单个 Agent 的可选长期指令、必填任务、工具、模型类型、运行模式 | 只有白名单字段会 overlay 到系统配置，其余是 Agent 自身属性 |
| Worker YAML | `applications/<app>/workflows/worker_agents/*.yaml` | 被 Supervisor 调用的 Agent 工具 | 仅被 `worker_agents` 显式引用时注册；Tool 复用 Worker 的 `name` 和 `description` |
| Skill 包 | `applications/<app>/skills/<name>/SKILL.md` 或 `skills/<name>/SKILL.md` | 可按需加载的长期能力、脚本和资源 | `SKILL.md`/`skill.md` 入口；不得声明 Hook |
| Hook Bundle | `applications/<app>/hooks/<name>/HOOK.yaml` 或 `hooks/<name>/HOOK.yaml` | 显式授权的确定性事件行为 | 只由顶层 `hooks.bundles` 引用；永不自动发现 |
| MCP 配置 | `mcp_servers` 指向的 JSON 文件 | 外部 MCP server 工具 | `mcp_servers` 支持 string/list/dict；`null` 表示空配置 |

合并顺序：框架默认值 -> `config/system.yaml` -> `applications/<app>/config/system.yaml` -> Agent YAML 白名单字段。字典递归合并；列表和标量整体替换。

LLM 配置不参与这个链条。`model`、`llm`、`langfuse` 写进 `system.yaml` 或 Agent YAML 会被过滤并警告。

Application 级 `config/system.yaml` 可覆盖 `logging` 与 `trace`，只影响当前应用。`runtime.root_dir` 和保留策略仍只允许写在项目根 `config/system.yaml`；应用不能改变任务发现与存储边界。Agent YAML 不接受 `runtime`、`logging` 或 `checkpoint`；`checkpoint` 由项目或应用级 system 配置控制。

`tools_mapping` 已移除；Supervisor 与 Worker 的共享预检和实际构建都拒绝此字段。Skill 不授予工具，应通过 Agent 的 `tools` / `toolsets` 配置能力。

需要隔离子进程时只允许使用 `AGENTLOOM_RUNTIME_ROOT` 覆盖整套 canonical runtime home；禁止恢复 self-learning 专用 root 或让日志/checkpoint/session 分根。

在项目或应用 `system.yaml` 里用 `trace: {backend: local}` 保留本地记录，或用 `trace: {backend: "off"}` 关闭追踪。自定义时用 `trace: {module: my_app.extensions.trace, function: create_trace_backend}`。工厂接收当前 Run 的 `context`，返回绑定同一上下文的 `TraceRecorder` 实例。框架负责关闭。不要在 Agent YAML 配置 Trace，或在同一文件混用 `trace` 和 `runtime.trace`。

## Worker 有限批处理策略

应用可直接写 `agents: {review: {path: workflows/review.yaml, concurrency: 3}}`。每个角色的两个字段都必填，共用同一路径的角色必须使用相同容量，不可同时声明 `worker_execution.workers`。


`worker_execution` 只写在项目/Application `config/system.yaml`。项目提供
`defaults.concurrency`；Application 还可用 `workers.<Application-relative YAML path>.concurrency`
覆盖逐 Worker 默认。优先级是框架 1 < 项目默认 < Application 默认 < 逐 Worker <
`BoundWorker.map(concurrency=N)`。所有值为严格正整数，`auto`、布尔值与数字字符串拒绝。
Agent-local `concurrency`/`worker_execution` 及 Supervisor batch policy 均拒绝。

已有 Run 使用 `current_run_app().worker(path).map(WorkItems)`；无 Supervisor 的 Python
编排使用 `with Application.open(application_dir, project_root=...) as app`。每个 map 有独立
容量，返回输入顺序的 `BatchOutcome.outcomes`，作用域退出停止新任务并 drain 已启动任务。
旧 `.batch()`/parallel launcher 仅是 deprecated TaskResult 适配器，无 RPM 推断或默认熔断。

需要逐任务存储或精确 Schema 时，Tool factory 的 `ToolFactoryContext.item_id`
提供实际 `WorkItem.id`。这个身份只供受信宿主使用，不自动进入模型输入。
可用它索引 host-only bindings 中的逐任务依赖，再核对本次输入与可写范围；
相同模型输入的任务也须有独立保存会话。单次 invoke 和 map 使用同一绑定规则，
嵌套调用及错误结束后恢复外层身份。

PI 动态工具可通过 `agentloom.execution.tool_context.current_tool_call_context()`
读取当前工具调用的只读事实：`identity` 为实际原生调用身份，
`assistant_tools` 为同一模型响应中的有序工具名，包含重复名称。
该信息来自实际模型响应；准备与执行期间可读，离开调用返回 `None`。
工具可以据此验证同回合动作约束，执行顺序仍由原生工具 metadata 管理。
例如修改工具与结束工具同回合出现时，结束工具可拒绝批准，
要求后续模型回合先复核真实修改结果；无需创建另一个 Tool Scheduler。

工具执行依赖使用 `agentloom.execution.tool_context.ToolContext` 类型注解注入，
该参数不进入模型 Schema。创建阶段的 `ToolFactoryContext` 与执行阶段分开；
可信 bindings 由 Gateway 在创建时捕获，执行时通过 `ctx.bindings` 访问。
大结果的保存和分页由工具负责。`trace.backend: "off"` 不创建临时 Trace、
自动 ContextEngine 存储或隐式 ContextRef，也不自动追加读取工具。
完整用法见 `docs/en/tool_context.md`。

## Agent YAML 可配置字段

每个 Agent 必填：

```yaml
name: "<agent_name>"
agent_runtime: "smolagents"
description: "<一两句话角色定位>"
task: |
  <本次用户任务>
```

通用可选字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `agent_runtime` | `smolagents` / `pi` | 必填。选择完整 Agent runtime；缺失或未注册值在预检阶段失败 |
| `system_prompt` | `str` / `{path: str}` | 可选长期指令；路径相对当前 YAML |
| `task` | `str` / `list[str]` | 必填；列表项在同一 Agent 会话中依次发送 |
| `tools` | `list[dict]` | 预定义工具写 `name`；普通动态工具写 `name/module/function`；任务专属 Schema 写 `name/factory` |
| `model_type` | `str` | 选择 `config/system.yaml` 中定义的模型类型；缺失时使用 `model.default_model_type` |
| `runtime_options.smart_summary` | `bool` | smol 智能摘要；默认 `true` |
| `runtime_options.max_consecutive_model_errors` | 正整数 | smol 连续模型错误上限；默认 `5` |
| `runtime_options.max_steps` | 正整数 | smolagents/PI 最大执行步数，默认 80；PI 一次完整模型回复及其工具批次计一步，达到上限仍未完成则失败 |
| `runtime_options.max_stop_attempts` | 1–100 的整数 | PI 的结束尝试上限，默认 3；包括最终输出纠正及反复调用不可用工具，不代替总步数预算 |
| `runtime_options.compaction` | 原生 PI mapping | PI 自动压缩设置，默认开启；可配置 `enabled/reserveTokens/keepRecentTokens`，与持久 Trace/checkpoint 开关独立 |
| `runtime_options.planning_interval` | 正整数或 `null` | smol 周期性 planning，与 Todo 解耦 |
| `runtime_options.todo_mode` | `"auto"` / `"on"` / `"off"` | smol 任务进度跟踪；默认 `auto`，`on` 强提示多步骤任务先建 Todo，`off` 完全隐藏 |
| `runtime_options.prompt_template_path` | 非空字符串 | smol 系统 prompt 模板路径；不接受 mapping |
| `skills` | `{paths: list[str]}` | 当前 Agent 的额外 Skill 发现目录 |
| `goal` | `bool` 或 `{enabled: bool}` | 仅顶层 Supervisor；开启 continuation 和显式完成 |
| `input_schema` | JSON Schema object | 仅 Worker；省略时 Tool 使用空参数对象 |
| `output_schema` | JSON Schema | 任意 Agent；省略时返回普通文本，可描述任意 JSON 根值 |

后端参数仅解释 `runtime_options`；旧顶层 smol 参数静默忽略，不转换、不拒绝。`max_steps` 两个基座均支持，其他 smol 专属参数不要复制到 PI。`on` / `off` 必须加引号，`prompt_template_path` 必须是字符串。

PI 的 `max_steps` 由 AgentLoom 通过原生 `finishTurn/prepareRequest` 执行，不能当作 SDK 的 Settings 参数透传，也不写进 `system.yaml`。最后一步已经保存成功或自然完成时正常交付；尚需继续则记录 `max_steps_error`，报 `category=max_steps`，不自动重开任务。错误修正和 Stop 继续共用当前调用预算，恢复保留已记录步数，独立 Worker 各自计数。原生 compact 的摘要请求不占对话步数。业务 Tool 只校验参数和业务，不读取框架步号或维护执行与修正预算。

例如在当前 Agent 的 YAML 中限制步数并保留原生自动压缩：

```yaml
agent_runtime: pi
runtime_options:
  max_steps: 40
  compaction:
    enabled: true
```

默认值和原生参数的实际支持以 `src/runtimes/pi/metadata.py`、桥接代码及锁定 SDK 为准。目录扫描只展示当前 YAML 声明，最终是否生效须通过共享配置预检或实际运行核对。

Agent 只接受 provider 原生结构化 tool calls。只要当前 Agent 有可用工具，
AgentLoom 就发送结构化 tools schema；不会从 prose、XML 或 JSON 文本中猜测工具调用。

Supervisor 专属：

```yaml
worker_agents:
  - path: "workflows/worker_agents/<worker>.yaml"
```

规则：`worker_agents` item 只支持 `path`，不支持 `name`。路径相对 Application 根目录或使用绝对路径，必须带 `.yaml`/`.yml` 后缀，例如 `workflows/worker_agents/worker.yaml`；没有目录简写回退。

Supervisor 还可配置 `goal: true/false`，或显式 mapping。Goal mapping 不做类型宽松
转换；旧 `token_budget` 静默忽略。`task` 列表的每项分别进入 Goal 模式，
显式完成后才发送下一项。Goal 提供仅根 Supervisor 可见的 `get_goal` /
`update_goal`。Schedule 可以使用同一 YAML。

Worker 专属：

```yaml
input_schema:
  type: object
  properties:
    query:
      type: string
      description: "输入说明"
    count:
      type: integer
  required: [query]
  additionalProperties: false
output_schema:
  type: array
  items:
    type: string
```

规则：Worker 的 Tool 名称和说明来自顶层 `name` 与 `description`。省略
`input_schema` 时 Tool 参数为空对象；省略 `output_schema` 时返回文本。
`input_schema` 必须是 Draft 2020-12 object schema，参数保持原始 JSON 类型；
`output_schema` 可使用任意 JSON 根类型。本地引用可用，远程引用会被拒绝。
结构化输出必须由所选 Runtime/Provider 原生支持并在终态校验，不提供 prompt fallback。

Worker YAML 如果出现任何 `goal` key 必须 fail-closed；不能用 `goal: false` 占位。

## Agent YAML 白名单覆盖

当前代码里的 `_WORKFLOW_OVERLAY_KEYS` 是：

```text
system, runtime_options, context_engine,
tool_access_control, tools, shell_settings,
default_toolsets, toolsets, mcp_servers, self_learning, hooks,
skills, tool_metadata, tool_output_limits
```

注意：

- 这不是 7 个字段；旧文档如果说只有 7 个已经过期。
- `tools` 同时是 Agent 的工具列表；非法类型的覆盖会被校验拒绝，不会退回低层配置。
- `shell_settings`、`toolsets` 可以在 Agent YAML 覆盖；`toolsets` 会整体替换全局 `default_toolsets`。
- `context_engine` 可以在 Agent YAML 覆盖，用于按应用或 Agent 调整可逆上下文压缩。
- `self_learning` 和显式 `hooks` bundle 可以在应用或 Agent YAML 覆盖；reviewer 必须从当前 root 的最终生效配置读取，不能使用进程全局回退。
- `mcp_servers` 可以在 Agent YAML 覆盖，并支持 string/list/dict；`null` 表示空配置。
- `runtime`、`logging`、`checkpoint` 不在 Agent YAML 白名单；不要把存储 root、日志策略或 resume 生命周期塞进 Agent `task`。
- Worker 的有效配置由全局、应用级、Worker YAML 自己重建；不会继承 Supervisor 的运行时覆盖。Worker 需要同样权限时必须自己写。

## system.yaml 配置面

常用顶层字段：

| 字段 | 说明 |
|---|---|
| `system` | `name/version` 元信息 |
| `runtime_options` | 由选中基座解释；混合应用推荐在各 Agent 定义中配置 |
| `context_engine` | 可逆上下文压缩：工具原文进本地 store，模型可见压缩预览和 `ContextRef` |
| `skills` | `{paths: [...]}` 额外 Skill 发现目录 |
| `hooks` | Python、Shell 和显式 `HOOK.yaml` Bundle |
| `agents` | 只在应用级定义，按角色声明 Worker 的 `path` 和 `concurrency` |
| `trace` | 每个 Run 使用一个记录器，`backend: local`、`backend: "off"` 或 `module` + `function` 三选一 |
| `runtime` | 存储根与保留策略只允许全局配置；应用可覆盖 `trace` |
| `logging` | `level/console_enabled/file_enabled/max_file_bytes/backup_count`；run-scoped，可由应用覆盖 |
| `default_toolsets` | 默认加载 toolset 名列表 |
| `toolsets` | Agent 级内置 toolset 覆盖，空列表表示无内置工具 |
| `shell_settings` | shell 命令白名单、安全检查、sandbox、后台任务、audit log |
| `tool_access_control` | 工具路径访问控制 |
| `tool_metadata` | 工具输出截断、并发安全、分类、类型转换 |
| `tool_output_limits` | 上下文压缩阶段的工具输出保留上限 |
| `checkpoint` | checkpoint、resume、heartbeat 开关与保留策略 |
| `mcp_servers` | MCP server 配置入口 |
| `self_learning` | 可搜索运行历史、project/application 记忆与可选结束评审 |

### context_engine

Trace 为 `full` 时，ContextEngine 自动绑定当前 task 的 checkpoint store；`off` 时不自动创建存储。配置只暴露常用阈值；工具显式管理结果保存，不新增 ContextEngine 开关或第二套恢复路径。

```yaml
context_engine:
  min_chars: 2000          # 小于该长度的工具输出不压缩
  preview_max_chars: 3000  # 模型可见预览的最大字符数
```

运行契约：

- 原始 tool/worker 输出写入 task-scoped `context_store`，模型只看到压缩预览和 `ContextRef`。
- `loom_retrieve_context(ref=..., query="", offset=0, limit=200)` 是唯一取回原文的公开工具。
- user/system 原始消息、写入/编辑/删除类工具内容不能被压缩。
- 需要调阈值时优先放应用级 `applications/<app>/config/system.yaml`，不要改全局配置。
- 如果确实新增配置字段，必须同时更新本文件、`yaml-contract.md` 的白名单说明、相关测试和真实 Application 验证。

### self_learning

自学习分成三层：可搜索 History、Application 候选与记忆、Project 记忆。数据库是权威来源；Markdown review artifacts 是人类工作面，不是第二份状态。

```yaml
self_learning:
  enabled: true
  events_retention_days: 90  # 兼容性保留；prune 必须显式传 --retention-days
  memory:
    prompt_max_chars: 12000
    max_item_chars: 4000
    scope_budgets:
      project: 8000
      application: 6000
  review:
    enabled: true
    application:
      review_model: summary
      trigger: {mode: batch, min_completed_runs: 5}
      approval: {fact: auto, experience: manual}
    project:
      review_model: summary
      trigger: {mode: batch, min_candidates: 5}
      approval: {fact: manual, experience: manual}
    artifacts:
      markdown: true
      review_auto_applied: true
```

运行契约：

- History 只用于 `loom sessions search/scroll`，不会被确定性 fallback 变成 memory。
- 模型面对的 `memory` 工具只有 `list|propose`。`propose` 只能为当前 Application 提交 `fact: {text}` 或 `experience: {trigger, symptom, action, verification}`；模型不能写 Project scope，也不能 replace/remove/promote。
- reviewer 只做有界、结构化抽取，不能选择 scope 或审批策略，也不能直接改文件、Skill 或既有记忆。Application review 读取该应用已完成的 root runs 与可信证据；Project review 只读取代码标记的 Project 证据，以及至少两个不同 Application 对同一 typed memory 的交叉印证，不读取原始 Application transcript。
- trigger `manual` 只由 CLI 触发；`after_run` 在成功 root run 且存在上下文时触发；`batch` 分别按 `min_completed_runs` 或 `min_candidates` 阈值触发。
- `approval.*: auto` 仍须通过代码证据门与容量检查，写为 `active_unreviewed`，之后由人类 `acknowledge` 或 `revoke`；`manual` 写为 `pending_pre_review`，由人类编辑 scoped INBOX 后应用。
- review artifacts 位于 `.agentloom/reviews/applications/<app>/` 或 `.agentloom/reviews/project/`：`batches/<review_id>/` 不可变；`markdown: true` 编辑 `INBOX.md`，`false` 编辑 `INBOX.json`。命令是 `loom learn review`、`loom reviews status/apply/rollback`，不存在 `loom memory approve/reject`。
- Project promotion 只能由人类对 Application candidate 执行 `promote_project`；需要 activation evidence。成功后 Project 项为 `active_confirmed`，Application 项变为 `shadowed`，冲突 payload 会被拒绝。
- `loom memory list/add/replace/remove/pending/stats/export` 是管理员直接维护 active memory 的 CLI，与模型 proposal 工具不同；History 保留由 `loom sessions prune --retention-days N` 管理。
- 在 `self_learning.review` 内，Application/Agent overlay 只能改变 `application`；`review.enabled`、Project policy 与 artifact policy 必须来自项目根配置。其他 `self_learning` 字段仍按普通 overlay 合并。
- v5 字段 `self_learning.memory.review_model`、`write_approval` 会被校验器拒绝。迁移到 `review.application|project.review_model` 和各 scope 的 `approval.fact|experience`。

### shell_settings

可配内容包括：

- `allowed_commands`：命令白名单，`"*"` 表示全放开。
- `allowed_operators`：shell 操作符白名单，支持 `|`、`||`、`&&`、`>`、`>>`、`<`、`;`。
- `security_checks`：`command_substitution`、`process_substitution`、`env_injection`、`ifs_injection`、`control_characters`、`incomplete_commands`、`dangerous_shell_prefix`、`zsh_dangerous_commands`、`parameter_expansion`、`destructive_patterns`。
- `dangerous_paths`、`block_destructive`：破坏性操作保护。
- `sandbox`：`enabled/mode/allow_write/deny_write/network_isolation/excluded_commands`。
- `background_tasks`：`enabled/max_concurrent/auto_background_on_timeout/max_output_bytes/stall_detection/stall_threshold_seconds`。
- `audit_log`：`enabled/log_policy_snapshot/log_success`。

如果用户不确定 shell 权限怎么配，先按 `shell-security-audit.md` 跑真实 workflow，读当前 run 的 `audit/shell.jsonl` 中 `[POLICY_SNAPSHOT]` 和拦截事件，再收敛 `allowed_commands`、`allowed_operators`、路径规则或 sandbox。

### tool_access_control

当前真实 schema 只有 `path_validation` 规则列表，没有全局 `include_paths` / `exclude_paths` 顶层快捷字段。

```yaml
tool_access_control:
  path_validation:
    - tools: ["read_file", "edit_file", "grep_search", "shell_tool"]
      include_paths: ["~/shared", "/data/project"]
      exclude_paths: ["secrets", ".env"]
      path_param_patterns: ["path", "file_path", "directory"]
```

规则：exclude 优先于 include；`tools: ["*"]` 匹配所有工具；工具没有命中任何规则时不做路径检查。

### default_toolsets / toolsets 与工具名

`default_toolsets` 与 Agent 级 `toolsets` 必须写 catalog toolset 名，不是工具名。可用 toolsets：

```text
core_shell, core_file, core_search, context, skills, self_learning, planning
```

常见工具包括：

```text
read_file, write_file, edit_file, list_directory,
grep_search, glob_search, loom_retrieve_context,
shell_tool, check_background_task, kill_background_task, list_background_tasks,
skill, session_search, session_scroll, memory, skill_manage,
todo_write
```

实际完整列表以 `src/tools/catalog.py` 的 `ToolSpec` catalog 为准。读取 metadata
不得导入具体工具；Runtime implementation 只通过 `src/tools/loader.py` 按需加载。

## system.yaml 的 model 配置

基本结构：

```yaml
model:
  default_model_type: powerful
  powerful:
    adapter: openai_chat
    model: "anthropic/claude-..."
    base_url: "https://..."
    temperature: 0.2
    max_tokens: 8192
    timeout: 300
  summary:
    adapter: openai_chat
    model: "openai/gpt-..."
```

规则：

- 仅 smolagents 开启 `smart_summary` 时要求 `summary`；Pi 不要求独立摘要模型。
- `default_model_type` 和 `common` 是保留 key，不作为模型类型。
- 模型类型名可自定义；`powerful`、`fast` 只是约定名。
- Agent YAML 只能写 `model_type`，不能写 LLM 参数。框架自动加载项目及 Agent 所属应用的 `config/system.yaml`，同名模型整条替换，其他全局模型保留。
- 每个模型类型必须有 `model` 和 `adapter`。`model` 是传给 LiteLLM 的不透明名字，不从前缀推断协议。

模型类型字段：

| 字段 | 说明 |
|---|---|
| `adapter` | Wire protocol，必填：`openai_chat`、`openai_responses`、`anthropic_messages` |
| `model` | LiteLLM 模型 ID，必填 |
| `base_url` | API 网关 |
| `api_key` | 私有 `model.local.yaml` 中的 API key |
| `description` | 日志/文档描述 |
| `temperature` | 温度 |
| `max_tokens` | 整数或 `"max"` |
| `timeout` | 单次请求超时 |
| `num_retries` | 请求重试设置；PI 映射给原生 SDK，不限制 Agent 总步数 |
| `retry_delay` / `max_retry_delay` | 指数退避参数 |
| `extra_headers` | dict 或 JSON 字符串 headers |
| `context_cache` | 是否注入 cache control |
| `system_prompt_boundary` | 静态/动态系统 prompt 分割 marker |
| `requests_per_minute` | 模型类型级 RPM，用于限流与并发 auto |
| 其他未知字段 | 收进 `extra_completion_params` 并透传给 `litellm.completion()` |

未知字段透传适合 provider 特性，例如 `reasoning_effort`、`tool_choice`、`extra_body`。写之前要确认目标 endpoint 支持；Agent 的 `max_steps` 与 `max_stop_attempts` 放在 `runtime_options`，不放模型配置。协议调用失败时原样向上抛出，不切换 adapter。

`langfuse` 目前只是配置模型预留，未接入自动 tracing；不要为了“完整”强行配置。

## Skills 配置

AgentLoom Skill 使用 OpenCode 兼容的 `SKILL.md` 包：

```text
<skill-dir>/
├── SKILL.md
├── references/
├── scripts/
└── assets/
```

`SKILL.md` frontmatter 必填：

```yaml
---
name: tdd
description: Test-driven development workflow.
---
```

支持字段：

```yaml
license: MIT
compatibility: Requires git.
metadata:
  owner: platform
```

规则：

- unknown frontmatter 字段静默忽略。
- 未识别字段不进入运行时元数据。
- `name` 必须是小写 kebab-case，最长 64；`description` 最长 1024。
- 同层同名 Skill 报错；Agent 覆盖 Application，Application 覆盖项目。

Skill 配置格式：

```yaml
skills:
  paths:
    - shared/skills
```

加载层级：

1. 项目 `skills/` 约定目录与项目配置的额外 `skills.paths`。
2. Application `skills/` 约定目录与 Application 配置的额外路径。
3. Agent YAML 的额外路径。

prompt 只展示 catalogue，模型调用 `skill(name)` 后才获得选中正文。Skill
发现和加载不触碰 Hook，也不授予文件、Shell、脚本或网络权限。

执行前进行完整拓扑静态预检：Supervisor 和所有 Worker 的 Skill frontmatter、
名称与同层重名错误在 Run 分配前拒绝。每个定义的有效配置快照保留已解析的 Skill
目录与正文，运行使用该快照。新检查或新调用重新读取磁盘；
已有调用保持原正文。资源文件列表仍在激活时采样，不是整个 Skill 目录的文件快照。

## Hooks 配置

在全局 system、应用 system 或 Agent YAML 的顶层 `hooks:` 直接引用可信 Python 函数，不需要第二次注册。

```yaml
hooks:
  Stop:
    - id: review-complete
      module: my_app.extensions.review
      function: check_review
```

Python 函数同步接收 `HookContext`，返回 `HookResult` 或 `None`。宿主提供的 `context.bindings` 可以与 Tool 共享对象。Shell Hook 和可复用的 Bundle 也可直接声明。


```yaml
hooks:
  bundles:
    local-audit:
      path: hooks/local-audit
  PreToolUse:
    - id: security-checker.pre-tool
      matcher: "Write|Edit|Bash"
      command: python hooks/security-checker/scripts/check.py
      timeout: 10
```

Bundle 目录必须包含 `HOOK.yaml`，其 `name` 与配置 key 一致；Bundle 不自动发现且不能递归引用 Bundle。直接条目与 Bundle 条目使用同一个事件映射 schema。

事件名：

```text
PreToolUse, PostToolUse, PostToolUseFailure,
SessionStart, SessionEnd,
Stop, StopFailure,
SubagentStart, SubagentStop,
TaskCreated, TaskCompleted,
```

用 `id` 标识检查，按需设置 `matcher` 和 `enabled`。Python 使用 `module` 与 `function`，Shell 使用 `command` 和可选 `timeout`。Shell stdin 是版本化 JSON，stdout 统一为 `decision`、`modified_input`、`agent_context`、`user_message`、`reason`、`telemetry`。`PreToolUse` 和 `Stop` 是 fail-closed gate；其余事件是 fail-open observer。

配置层级为 global system、application system、Agent；高层同事件同 ID 完整替换或用 `enabled:false` 删除，禁止字段级合并和跨事件复用 ID。`matcher` 省略或 `"*"` 表示全部，否则按完整匹配正则。所有匹配 Hook 顺序执行；`PreToolUse` 转换逐个传递，阻断后立即短路。

## checkpoint 配置

Runtime 与 checkpoint 的身份边界：`run_id` 表示一次 attempt，resume 时改变；`task_id` 表示同一逻辑任务，resume 时保持不变。

```yaml
runtime:
  root_dir: ".agentloom"
  successful_run_retention_days: 7
  failed_run_retention_days: 30
  artifact_retention_days: 3
  cleanup_interval_hours: 24

logging:
  level: "INFO"
  console_enabled: true
  file_enabled: true
  max_file_bytes: 26214400
  backup_count: 3
```

```yaml
checkpoint:
  enabled: true
  cleanup_on_success: true
  max_resume_age: 604800
  heartbeat_interval: 5
```

每次 attempt 都写入 `.agentloom/runs/<application_id>/<run_id>/manifest.json`。启用 file log 时才有 `logs/runtime.log`；有 shell/tool 证据时才有对应 artifacts；成功结果存在时才写 `artifacts/result.txt`；checkpoint 证据存在时才复制 `audit/{task_tree.json,task_events.jsonl}`。Manifest 只指向真实存在的文件。逻辑任务状态独立写入 `.agentloom/checkpoints/<application_id>/<task_id>/`，包含 Supervisor checkpoint、heartbeat、ContextStore、file-history 和 Worker per-call checkpoint。Agent 工作区位于 `.agentloom/workspaces/agents/<application_id>/<agent_path>/`，任务状态隔离在 `tasks/<task_id>/`；持久 Schedule 位于 `.agentloom/schedules/`。这些状态随同一个 runtime root 一起移动。日志关闭、轮转和 run 清理不能影响 checkpoint、workspace 或 Application outputs。

CLI 契约：文件日志默认按配置落盘，单次关闭用 `loom run --no-file-log`；不存在 `--log-to-file`。`loom list-tasks`、`loom clean-tasks`、`loom run --resume <task_id>` 验证 checkpoint；`loom clean-runtime` 应用 run retention。真实运行必须读 manifest、runtime.log 与 shell.jsonl，不能只看退出码。

## MCP 配置

AgentLoom 支持把 MCP server 工具追加进 Agent 工具集。`mcp_servers` 可以写在系统配置、应用级 system overlay 或 Agent YAML 白名单字段中。

```yaml
mcp_servers: "config/.mcp.json"
```

```yaml
mcp_servers:
  - "config/.mcp.json"
  - "config/extra-mcp.json"
```

```yaml
mcp_servers:
  path: "config/.mcp.json"
  timeout: 30
  tool_timeout: 60
  tool_name_prefix: true
```

dict 形式也支持 `paths: [...]`；`mcp_servers: null` 是有效的空配置。无效类型、无效连接配置或缺失文件在共享静态预检时拒绝。Skill 校验脚本直接调用该预检，不另写 MCP 类型或路径规则。

## 生成配置时的取舍

- 只有当前应用需要的配置，优先放 `applications/<app>/config/system.yaml` 或 Agent YAML；不要改全局 `config/system.yaml`。
- 配置越少越好。新增配置前先确认它改变用户可观察行为；能用代码默认表达的边界不要暴露成开关。
- 模型路由和公共 API 参数写入 `config/system.yaml`，凭据写入 `config/model.local.yaml`；不要把 endpoint、key、temperature 写进 Agent YAML。
- Worker 需要权限就写在 Worker YAML 或 app-level system；不要指望 Supervisor 传下去。
- 普通列表覆盖是替换，不是追加；`toolsets` 要写完整意图。Skill 发现保留各层来源，分别解析每层 `skills.paths`，再按作用域处理同名覆盖。
- 确定性逻辑放 `extensions/*.py`，推理协议放 workflow，长期领域协议才放 Skill。
- 需要 Hook 时直接声明同步 Python 函数、Shell 命令或显式引用 Hook Bundle；不要创建承载 Hook 的 Skill。
