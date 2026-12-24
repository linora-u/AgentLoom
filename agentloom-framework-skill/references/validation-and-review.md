# 验证与评审

## 必跑校验

先做环境前置检查：

```bash
pwd
test -f config/system.yaml
git check-ignore -v config/model.local.yaml
```

用 `loom config show <Agent YAML>` 核对生效模型及来源。`config/model.local.yaml` 只存私有值，验证时不打印、不复制、不提交密钥。Pi 订阅使用 Pi 登录。

```bash
.venv/bin/python agentloom-framework-skill/scripts/validate_application_yaml.py \
  --app-root applications/<app_name>
```

通过标准：`summary.valid == true` 且 `error_count == 0`。

此脚本是 `agentloom.app.definition` 共享预检的 CLI 适配器，不维护第二套字段、路径、模型或 MCP 规则。它递归发现 `workflows/` 下全部 YAML Agent 定义，不跟随 symlink；相对路径中包含 `worker_agents` 目录段的定义按 Worker 处理，其余按 Supervisor 处理。它读取项目模型目录和有效配置，检查每个 Supervisor 的完整 Worker 引用图；未被引用的 Worker 也调用共享 Worker 校验。应用模型配置由框架自动合并，项目模型文件可省略；实际所需模型缺失会失败，不能跳过模型校验后报告通过。

输出保留 `summary` 与 `errors` envelope；共享诊断使用 `field: definition`、`rule: shared_definition`，`message` 保留 canonical 原因。目录缺失、没有定义等 authoring 结构错误使用独立规则，不保证旧脚本的字段级 rule 名称。

```bash
.venv/bin/python -c "
import sys
sys.path.insert(0, 'agentloom-framework-skill')
from scripts.scan_tools import scan_app_structure
print(scan_app_structure('applications/<app_name>'))
"
```

结构扫描与校验共用相同的递归、角色感知定义发现器，并通过 `load_agent_definition` 读取 YAML，拒绝重复 YAML key。普通 Markdown 只能通过 `system_prompt.path` 引用。扫描只提取事实，不代替有效配置预检；两者都不构造模型、导入工具实现、连接 MCP 或执行 Hook。

检查点：

- 是否有 Supervisor。
- Worker 数量是否符合设计。
- Worker 是否正确依赖默认空参数/文本契约，或声明有效的
  `input_schema` / `output_schema`。
- `tools` 是否与 YAML `task` 动作匹配。
- `agent_runtime`、`model_type`、所选基座的 `runtime_options` 是否合理。
- `runtime_options.max_steps` 是否为严格正整数；PI 还需区分结束尝试预算与总步数。业务 Tool 是否误放轮次计数、修正次数或 Hook 步号控制。
- Agent YAML 是否误写 LLM 参数、无效 `runtime_options.planning_interval` / `runtime_options.todo_mode`、非字符串 `runtime_options.prompt_template_path`、错误 `fixed_args` 或 `mcp_servers`。
- Agent YAML 不得配置已退休的 `concurrency` / `worker_execution`；Worker policy 只配置在项目/Application system.yaml，所有 concurrency 值都为严格正整数。
- 生成器不得输出旧顶层 smol 参数：运行时会静默忽略，不会替作者转换或拒绝。`todo_mode` 的 `"on"` / `"off"` 必须加引号。
- Goal mapping 是否显式配置 `enabled`、Worker 是否错误配置 Goal；所有
  `task` 是否都是非空字符串或非空字符串列表。

```bash
.venv/bin/python -m py_compile applications/<app_name>/<app_name>_app.py
find applications/<app_name>/extensions -name '*.py' -print0 2>/dev/null | xargs -0 -r .venv/bin/python -m py_compile
```

## 可选运行验证

```bash
.venv/bin/loom create applications/<app_name>/workflows/<app_name>_agent.yaml \
  -o /tmp/<app_name>_generated_app.py
.venv/bin/python -m py_compile /tmp/<app_name>_generated_app.py
```

真正运行：

```bash
.venv/bin/python applications/<app_name>/<app_name>_app.py "<用户需求>"
```

运行会触发模型调用。失败时记录真实错误，不要伪装通过。

## 代码改动后的 Application 功能验证

代码编写、配置契约、Tool/Hook/ContextEngine/checkpoint/shell 等框架能力改动后，验证不能停在单测、schema 校验或 `loom create`。必须把“真实 Application 运行”作为功能验收层。

最低要求：

- 至少选择 3 条能覆盖改动面的真实 workflow；改动影响默认工具、ToolSpec、工具权限、上下文压缩、checkpoint、shell、worker 调度时，优先跑 5 条以上。
- 现有应用无法覆盖新契约时，新增最小验证 Application，目录保留在 `applications/<validation_app>/`，README 写明运行命令、覆盖的契约和预期证据。
- 每条 Application 要使用隔离输出目录或 `/tmp/agentloom-*` 路径，避免污染用户业务产物。
- 跑完必须读取日志和关键产物。只看退出码、只看最终回答、或只看“PASS”字样都不够。

日志审计要求：

- 文件日志默认按 `logging.file_enabled` 写入当前 run 的 `logs/runtime.log`；不存在 `--log-to-file`。记录 `manifest.json` 给出的 `application_id`、`task_id`、`run_id` 与真实 run 路径；需要验证关闭文件日志时才使用 `--no-file-log`。
- 检查日志里实际出现了预期 tool 调用、worker 调用、hook 拦截/放行、checkpoint/context/audit 写入等证据。
- 检查日志中的 `ERROR`、`Traceback`、`Exception`、`WARNING`、`parse failure`、`stale`、`blocked`；非阻塞警告也要判断是否符合预期。
- 对写文件、ContextRef、checkpoint、shell audit 这类功能，必须检查落地产物内容，而不是只相信模型总结。

推荐覆盖矩阵：

| 改动类型 | 至少跑的 Application |
|---|---|
| 默认工具 / ToolSpec / toolsets / implementation loader | `applications/tool_registry_core_validation`、`applications/tool_registry_markdown_validation`、`applications/test_demo/workflows/test_tool_resolve_agent.yaml`、`applications/test_demo/workflows/test_tool_truncation_agent.yaml`、`applications/self_learning_smoke`；catalog/loader 改动五条都跑 |
| 文件工具 / checkpoint file history | `applications/test_demo/workflows/test_edit_file_agent.yaml`、`test_file_rewind_agent.yaml`、`test_checkpoint_agent.yaml` |
| 搜索 | `applications/tool_registry_core_validation`，必须验证 `grep_search` 与 `glob_search` 的真实调用和结果 |
| ContextEngine / 压缩 | `applications/test_demo/workflows/test_tool_truncation_agent.yaml` 与 ContextRef Application 测试 |
| shell 权限 / audit | `applications/test_shell_audit/*`、`applications/test_shell_allowlist_matrix/*` |
| 多 Worker 调度 | `applications/mixed_runtime_validation`、`applications/test_demo/workflows/test_checkpoint_complex_supervisor.yaml` |
| PI 最大步数 / 停止 / 修正预算 | `tests/pi_test/test_step_budget_application.py`，及受影响业务 Agent 的真实保存任务 |

### PI 步数验证

局部边界测试使用已安装的 PI SDK 和本地 HTTP 模型桩：

```bash
.venv/bin/python -m pytest tests/pi_test/test_step_budget_application.py -q
```

改动框架步数机制时，还需通过原生 Application 跑真实 LLM。使用受影响应用或隔离的验证 YAML，分别触发预算耗尽、同会话工具错误修正和提前成功；模型来自项目或应用的 `config/system.yaml`，按用户指定配置准备，不另造加载器。输出使用新目录；工具序列和整数参数明确标为测试资料。仓库中的模型桩测试不依赖未提交的本地应用。

验收检查：上限为 2 时不发第 3 个对话请求；最后一步成功和提前保存仍正常交付；错误修正、结构化输出纠正和 Stop 继续不重置预算；同轮多个 Tool 计一步；独立 Worker 预算不串用；恢复保留已记录步数；原生 compact 不占对话步数。核对实际 HTTP 请求、response_id、Tool 结果和终结事件，预算耗尽必须为 `max_steps_error`，不能将正常保存误记为失败。

静默应用没有 runtime log 时，按配置确认日志关闭，读取同一 Run 的 manifest、runtime events 和显式验证回执。修改桥接源码后先通过官方 `loom runtime install pi` 重建锁定 SDK，源码稳定后再开始回归，避免将构建指纹过期误判为业务失败。

`applications/architecture_contract_validation` 通过原生结构化工具调用验证嵌套 Application 与拒绝场景。保留九类具名回归，包括区分空购物车与零金额非空购物车的 `zero_price`；50 项独立 oracle 不随生成结果放宽。最终 `test_report` 必须是最后一次 verifier 的真实 pytest 报告相对路径，写入前检查类型、当前身份和 JSON/JUnit/调用证据。多次调用同名 Worker 时，按当前任务的 call index、开始/完成事件和实际输入输出关联，并按 runtime 的 SHA-256 前缀规则重算 checkpoint 中 task_input 的哈希，不能只比较几个哈希字段；允许验证失败后的修复循环，不能固定选第一次调用，也不能用未来或其他任务的结果补齐证据。

交付时至少列出：

- 实际运行的 Application 数量和 workflow 路径。
- 每条的退出码、日志路径、final answer 或关键输出。
- 日志审计结论：哪些错误/警告是预期，哪些需要修复。
- 新增验证 Application 的路径和覆盖目的。
- 未跑的高风险 Application 及原因。

## 框架运行时功能验证

修改 ContextEngine/CCR、checkpoint、resume、日志/维测、并发 Worker、文件回滚、任务列表或任务清理时，不能只跑单测；至少选 2 个真实 Application 或已有真实 workflow 跑功能路径。优先使用仓库里的 `applications/test_demo/*checkpoint*`、`applications/test_demo/*file_rewind*`、`applications/feature_planner_demo` 这类覆盖面明确的应用。

建议用隔离运行根，避免污染用户已有 checkpoint。隔离子进程优先用 `AGENTLOOM_RUNTIME_ROOT` 覆盖整个 canonical runtime home；它会同时移动 runs、checkpoints、sessions、learning 和 `self_learning.db`，不会只改某一类存储：

```bash
export AGENTLOOM_RUNTIME_ROOT=/tmp/agentloom-runtime-checkpoint
```

只有在专门验证配置解析时，才在隔离 checkout 的项目根 `config/system.yaml` 修改 `runtime.root_dir`。存储根和保留策略仍只允许全局配置；Application overlay 仅可覆盖 `logging` 和 `trace`。执行前清理 `/tmp/agentloom-runtime-checkpoint`，验收结束后取消环境变量或恢复隔离 checkout 的配置。

必须验证的证据：

- `loom run <agent.yaml>` 从 YAML 读取任务，能同时创建 `.agentloom/runs/<application_id>/<run_id>/manifest.json` 与 `.agentloom/checkpoints/<application_id>/<task_id>/`（使用自定义 root 时替换 `.agentloom`）。
- Manifest 必须记录 `application_id`、`task_id`、`run_id` 和最终状态；`logs/runtime.log`、`audit/shell.jsonl`、`artifacts/{shell,background,skills}` 只能写进当前 run。
- 新 checkpoint 有 `task_events.jsonl`；`task_tree.json` 只是投影且能被 `loom list-tasks --detail` 展示。
- 多 Worker 或重复 Worker 调用场景下，`workers/<worker>/calls/<call_index>/checkpoint.json` 存在，`call_index` 不互相覆盖。
- resume 场景要实际执行 `loom run <workflow.yaml> --resume <task_id>`；若为了制造中断而提前停止，记录中断方式和恢复结果。
- Goal 改动必须真实验证：普通 final 与 `max_steps` 后 continuation、根工具完成、Worker 工具隔离、旧预算字段静默忽略、旧预算耗尽 checkpoint resume、目标指纹拒绝、manifest/JSONL canonical Goal 对象。至少一条应是 30 分钟级复杂多 Worker Application，不能用简单问答替代。
- Resume 后必须证明 `task_id` 不变、`run_id` 改变，新旧 attempt 分属两个 run 目录，但都关联同一个 task checkpoint；heartbeat 和 run event 使用新 `run_id`。
- 涉及 subagent/Worker checkpoint 时，要分别验证 Supervisor 中断恢复和 Worker 半路中断恢复；Worker 恢复必须证明没有新开重复 `call_index`，且能从 per-call memory checkpoint 继续。
- file-history 场景要检查 `file-history/snapshots.json` 和备份文件，确认早期备份没有被后续 snapshot 覆盖。
- Checkpoint 清理场景要实际跑 `loom clean-tasks --all`；run retention 要跑 `loom clean-runtime`，证明不会删除 checkpoint、`.agentloom/workspaces/`、self-learning 状态或 Application outputs。
- 存储根或运行路径改动完成后，运行 `uv run python tests/acceptance/clean_checkout_storage_validation.py --revision HEAD`；它在干净临时 worktree 跑受支持全量套件，并拒绝重新生成顶层 `.runtime` 或 `.logs`。

ContextEngine/CCR 额外必须验证：

- 历史消息压缩后，tool/worker 原始输出进入 task-scoped `context_store/entries/*.json`。
- 模型可见内容是 `ContextRef` 预览，不是旧 temp-file 路径或不可逆截断。
- `loom_retrieve_context` 能按 ref、query、offset/limit 取回原文中的中间隐藏内容。
- 重复压缩已带 `ContextRef` 的历史不会二次压缩。
- 写入/编辑/删除类工具和 user/system 原始消息不会被压缩。
- checkpoint/resume 后，旧历史里的 ref 仍能 retrieve。
- JSON、search、log、多 worker 至少各有一条真实 Application 或集成验证覆盖；log 必须证明错误/traceback/尾部保留。
- 如果新增或修改配置字段，验证必须覆盖默认配置和应用级覆盖，并同步 `agentloom-framework-skill/references/configuration-surface.md`。

当前仓库可用的真实 LLM 验证脚本：

```bash
.venv/bin/python tests/agent_test/real_checkpoint_validation.py \
  --scenario all --workspace /absolute/new/checkpoint-evidence
```

它会运行 `applications/test_demo/workflows/test_checkpoint_complex_supervisor.yaml`，分别制造 Supervisor 中断、Worker 中断和已完成 Worker 交接处中断，并检查最终文件、task event、worker call 复用和 Worker memory restore。

该 Supervisor 在已发布 YAML 中声明 `timeout_seconds: 1200`，因为同步 Worker 的完整运行时间计入调用方 Python 代码块预算。验收副本须保留这一配置，记录定义 hash；不要用未记录的脚本超时覆盖掩盖失败。超过预算后执行器会等待线程结束再报错，不会取消已提交的副作用；同一次 attempt 内随后重试仍是新调用，不能算作 checkpoint resume 的复用保证。

Phase 2 使用固定单行 Python literal 调用 Worker；首次执行和 resume 都必须逐字复用，包括空格和标点。Worker 身份使用完整格式化 task 的精确哈希，换行折叠或同义改写会产生新调用。不要修改 runtime 哈希规则来掩盖 Application 输入漂移，也不要改写历史失败输入让验收通过。
Completed-Worker probe 从 canonical Phase 2 唯一 Python 调用的 literal 提取同一 query，不另写副本；缺失、多调用或动态表达式都应显式失败。

Supervisor 中断必须等到初始化副作用 ledger 与预期文件均落盘、对应成功且有 observation 的 ActionStep 已提交到 checkpoint，并且 Worker 尚未启动。只有 Todo 步数或文件已出现都不足以证明这个时机；初始化 shell 会清空工作目录，过早注入的恢复探针会被合法删除。停止进程后须再次检查边界，再注入 ContextRef / file-history 探针。历史恢复使用新建的 `--prepare-only` 材料和 `--resume-state`，保留失败尝试，不覆盖或改写已有 checkpoint。

如果真实模型调用因权限、额度或超时失败，不能标为通过；记录失败命令、错误文本、已产生的 checkpoint 证据，以及还缺哪条功能路径。

## Shell 安全与审计验证

修改 shell 权限、审计、sandbox、路径安全、后台任务或 stall 检测时，不能只跑单测。按 `shell-security-audit.md` 先确认 audit log 能记录有效策略，再用真实 Application 验证该允许的允许、该拒绝的拒绝。

建议在隔离 checkout 的全局 `config/system.yaml` 中把 `runtime.root_dir` 设为 `/tmp/agentloom-runtime-shell-security`，并在执行前清理该目录。

核心真实 LLM 验证：

```bash
.venv/bin/loom run applications/test_shell_audit/workflows/test_shell_policy_snapshot_agent.yaml
.venv/bin/loom run applications/test_shell_audit/workflows/test_shell_audit_log_agent.yaml
.venv/bin/loom run applications/test_shell_audit/workflows/test_shell_audit_signals_agent.yaml
.venv/bin/loom run applications/test_shell_allowlist_matrix/workflows/test_shell_allowlist_matrix_agent.yaml
```

补充验证：

```bash
.venv/bin/loom run applications/test_demo/workflows/test_security_transparency_agent.yaml
.venv/bin/loom run applications/test_demo/workflows/test_background_task_agent.yaml
.venv/bin/loom run applications/test_demo/workflows/test_shell_stall_detection_agent.yaml
.venv/bin/loom run applications/test_demo/workflows/test_shell_session_isolation_supervisor.yaml
```

通过标准：

- LLM final 不能只写 PASS，必须列出当前 run 的 `manifest.json`、`logs/runtime.log`、`audit/shell.jsonl` 路径和关键证据行。
- runtime log 与 Shell audit 必须属于同一个 `<application_id>/<run_id>` run 目录，不能借用其他 run。
- 全允许场景必须有 `[POLICY_SNAPSHOT]`，且记录 `allowed_commands: *` / `allowed_operators: *`。
- 白名单场景必须证明允许命令成功、未允许命令被拒绝、未允许操作符被拒绝。
- `;` 等操作符拒绝的 suggestion 必须指向 `allowed_operators`，不得建议放进 `allowed_commands`。
- timeout/stall/background 场景结束后检查无 `sleep 300` 等残留进程。
- sandbox 不可用时记录真实 unavailable reason，不伪造 sandbox PASS。

## 配置合同交叉验证

修改 `agentloom-framework-skill`、配置文档或 runtime 配置语义时，必须同时查文档与代码。不要只根据 `docs/en` 改 skill，因为文档可能落后于实现。

最小检查：

```bash
rg -n "_WORKFLOW_OVERLAY_KEYS|_LLM_ONLY_TOP_LEVEL_KEYS|extract_workflow_overlay" src/config/config.py
rg -n "class RootSettings|class ToolAccessControlSettings|class LlmModelTypeSettings|extra_completion_params|supports_structured_output|supports_native_tool_calls|tool_choice" src/config src/runtimes/smolagents/models docs/en docs/cn agentloom-framework-skill
rg -n "agent_runtime|ModelTurnAdapter|schema-bound|openai_responses|anthropic_messages" src/runtimes/smolagents src/config tests docs/en docs/cn agentloom-framework-skill
rg -n "skills.paths|Duplicate skill name|hooks:" src/execution/skills src/execution/hooks src/app/definition.py docs/en agentloom-framework-skill
rg -n "mcp_servers|parse_mcp_servers_yaml_value" src tests docs/en agentloom-framework-skill
```

需要核对的事实：

- Agent YAML 白名单字段是否与 `_WORKFLOW_OVERLAY_KEYS` 一致。
- `model` / `llm` / `langfuse` 是否仍被 `_LLM_ONLY_TOP_LEVEL_KEYS` 过滤。
- `RootSettings`、`LLMConfig`、`LlmModelTypeSettings` 是否新增可配置字段。
- `supports_native_tool_calls` 是否仍只作为 removed-field 拒绝逻辑存在；不要在 skill/docs/example 里重新教用户配置它。
- `tool_choice` 是否仍只是模型请求透传参数；不要把它写成 native tool-call 能力探测开关。
- `tool_call` 模式是否仍只接受结构化 native/tool-call block；不要恢复自由文本猜测、fuzzy tool-name repair 或坏参数 `{}` 兜底。
- `skills.paths`、约定目录、同名覆盖以及 `SKILL.md` 禁止 `hooks` 是否与 `SkillCatalog` 一致。
- `hooks` 是否只通过顶层直接声明或显式 `HOOK.yaml` Bundle 编译，且保留三层来源顺序。
- `mcp_servers` 的 string/list/dict 形式和 `null` 空配置是否与共享 parser 一致。
- `docs/en/config-overview.md`、`agent_config.md`、`system_config.md` 如果和代码冲突，最终 skill 先写代码真相，并在交付里说明文档漂移。

## 多 Agent 验证

多 Agent Application 至少满足：

- `workflows/<app>_agent.yaml` 有 `worker_agents`，数量 >= 2。
- `workflows/worker_agents/*.yaml` 文件存在。
- Worker 使用默认空参数/文本契约，或有合法的 `input_schema` /
  `output_schema`；结构化输出所选 Runtime/Provider 必须支持。
- 结构扫描能列出 Worker Agents。
- README 写清 Supervisor/Worker 分工。

## 当前仓库验证基线（2026-06-10）

- `agentloom-framework-skill/scripts/*.py` 可 `py_compile`。
- `applications/feature_planner_demo` 是按本 Skill 创建的多 Agent 示例应用。
- `validate_application_yaml.py --app-root applications/feature_planner_demo` 通过：`valid=true`，`files_checked=3`，`error_count=0`。
- `scan_app_structure('applications/feature_planner_demo')` 证明它包含 1 个 Supervisor
  和 2 个显式引用的 Worker，并列出它们的原生输入/输出契约。
- `.venv/bin/loom create applications/feature_planner_demo/workflows/feature_planner_demo_agent.yaml -o /tmp/feature_planner_demo_generated_app.py` 通过，生成脚本可 `py_compile`。
- 真实运行验证在 120 秒上限内完成 Supervisor 启动和 `requirement_router` 调用，并进入 `implementation_blueprint`；未得到最终回答，记录为“运行路径部分通过，端到端输出未完成”。
- 运行时发现：如果纯规划 demo 不需要内置工具，应显式设置 Agent 级 `toolsets: []`；这也会隐藏 `skill` 工具与 catalogue。

## 架构评审维度

| 维度 | 看什么 |
|---|---|
| Workflow 流程 | 阶段职责、依赖、分支、输出约束 |
| Supervisor/Worker 协调 | 输入传递、Worker 去重、协调开销 |
| Agent/Tool 边界 | 确定性逻辑是否 Tool 化 |
| 韧性 | 错误隔离、断点、重试、并发、可观测 |

每个问题都写成：证据、判断、建议、是否阻断。
