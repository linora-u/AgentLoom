# AgentLoom 配置体系总览

## 1. 配置写在哪里

| 文件 | 职责 |
|---|---|
| 项目 `config/system.yaml` | 共享模型、运行目录、权限、日志、Trace 和默认值。 |
| 应用 `config/system.yaml` | 按需覆盖项目配置，声明 Worker 路径和并发数。 |
| Agent `workflows/*.yaml` | 任务、`agent_runtime`、`model_type`、提示词、工具、Hook 和 Skill。仅顶层 Supervisor 可启用 [Goal Mode](goal_mode.md)。 |
| 项目或应用的 `config/model.local.yaml` | 同级模型的密钥和私有覆盖项，由 Git 忽略。 |

详见 [Agent 配置](agent_config.md)、[系统配置](system_config.md) 和 [模型配置](llm_config.md)。
下面的命令显示生效配置和来源文件，不导入扩展函数，也不调用模型。

```bash
loom config show applications/mixed_runtime_validation/workflows/smol_to_pi.yaml
```

## 2. 配置加载与合并层级 (Cascade)

AgentLoom 采用 `LayeredConfigBuilder` 来实现不可变且支持校验的配置深度合并。加载过程从底向上叠加，后一层会覆盖前一层。

### 覆盖与合并规则
1. **字典（Dict）深度合并**：例如 `tool_access_control` 的嵌套字段合并。
2. **标量与列表完全替换**：如果上层定义了列表，会直接替换下层的列表，而不会拼接。
3. **节点校验**：每层合并后都会通过 Pydantic (`RootSettings`) 进行校验。

### 层级一览

```mermaid
flowchart TD
  A["1. 框架默认值 defaults"] --> B["2. 全局 config/system.yaml"]
  B --> C["3. 应用级 <app>/config/system.yaml (可选)"]
  C --> D["4. Agent YAML 白名单字段覆盖"]
  D --> E["最终生效配置 (Effective Config)"]
```

#### Level 1: 全局基础配置
系统首先定位项目根目录（`agent_root`），加载 `config/system.yaml` 作为全局地基。

#### Level 2: 应用级覆盖 (App Overlay)
系统在加载 Agent YAML 时，会自动向上查找其所在的 `applications/<app>` 目录。如果该应用目录下存在 `config/system.yaml`，则将其深度合并到全局配置之上。

#### Level 3: Agent 级覆盖
单个 Agent 的 YAML 文件除了定义 task 与可选 system_prompt 外，还可以覆盖系统的部分配置。支持覆盖的白名单字段（`_WORKFLOW_OVERLAY_KEYS`）包含：
- `system`, `runtime_options`, `context_engine`, `tool_access_control`, `tools`, `tool_metadata`, `tool_output_limits`, `skills`, `shell_settings`, `default_toolsets`, `toolsets`, `mcp_servers`, `self_learning`, `hooks`。

### Runtime 存储归属

Application 级 `config/system.yaml` 可覆盖当前应用的 `logging` 和 `trace`。存储根与保留策略仍只允许写在项目级配置，一个进程保持同一套任务发现边界。Agent YAML 不允许覆盖 `runtime` 或 `logging`。

隔离子进程可用 `AGENTLOOM_RUNTIME_ROOT` 覆盖整套 runtime home；该覆盖不会只移动 self-learning。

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

每次 attempt 写入 `.agentloom/runs/<application_id>/<run_id>/{manifest.json,logs,audit,artifacts}`。完成的 attempt 在存在对应证据时还会保留 `artifacts/result.txt`、`audit/task_tree.json` 与 `audit/task_events.jsonl`；成功清理 checkpoint 前，`manifest.json` 会先记录这些路径。Resume 会创建新的 `run_id`，但保持逻辑任务的 `task_id`、`.agentloom/checkpoints/<application_id>/<task_id>/` 和 `.agentloom/workspaces/agents/<application_id>/<agent_path>/tasks/<task_id>/` 不变。持久 Schedule 使用 `.agentloom/schedules/`，并随同一个 root 覆盖一起移动。Agent 工作区与 Application 自有 `output_dir` 仍属于独立存储域。

文件日志由 `logging.file_enabled` 控制，并按大小和备份数有界轮转。`loom run --no-file-log` 只关闭本次 attempt 的文件日志，不会关闭 checkpoint 或 Shell audit。`loom clean-runtime` 在 canonical runtime home 内应用 run retention。

## 3. 模型与扩展

每一级先读取 `system.yaml` 的 `model`，再用同级私有 `model.local.yaml` 覆盖指定字段。应用同名模型会整条替换项目模型，包括凭据。其他模型和未指定的 `model.default_model_type` 继续继承。跨应用 Worker 使用自身所属应用的模型目录。Agent 通过 `model_type` 选模型，通过 `agent_runtime` 选执行引擎。

应用可以给 Worker 起一个角色名，指定相对应用根目录的路径和并发数。并发数不改变每批输入的数据量。

```yaml
# Application config/system.yaml
agents:
  review:
    path: workflows/worker_agents/pi_reader.yaml
    concurrency: 3
trace:
  backend: local
```

工具和 [Hook](hooks.md) 可以在 Agent YAML 中直接引用可信、可导入的 Python 函数。一次 Run 的所有 Agent 共用一个 Trace 记录器。`trace.backend: local` 将记录保存在本地，`trace.backend: "off"` 关闭记录。要自定义记录方式，在项目或应用 `system.yaml` 里将 `backend` 换成工厂函数。

```yaml
trace:
  module: my_app.extensions.trace
  function: create_trace_backend
```

```python
# my_app/extensions/trace.py
from agentloom.execution.observability import TraceRecorder

def create_trace_backend(context):
    return TraceRecorder(context)
```

示例复现本地记录行为。要改变记录方式，可返回使用传入上下文的 `TraceRecorder` 子类实例。框架每次 Run 创建并关闭一次记录器。`backend` 和工厂函数只能选一个，同一文件不能同时定义 `trace` 和 `runtime.trace`，Agent YAML 也不能单独配置 Trace。

## 4. 全局 C 单例 (Unified Access)

无论配置如何合并，开发者和框架底层都通过唯一的 `C` 单例对象来访问配置。`C` 封装了复杂的合并逻辑，提供了极其简洁的 API。

```python
from agentloom.config import C

# 1. 访问系统配置
tools_list = C.get_nested("tools", "default", default=[])
context_preview_chars = C.get_nested("context_engine", "preview_max_chars", default=3000)

# 2. 访问 LLM 配置
api_key = C.llm_api_key                # 读取默认模型类型的 api_key
temp = C.get_model_config("powerful", "temperature")  # 获取 specific 模型的参数

# 3. 访问原始合并字典
full_dict = C.raw
```

**工作原理**：
1. **懒加载 (Lazy Load)**：首次访问 `C` 时，触发从根目录寻找并合并所有层级的配置文件。
2. **全局缓存**：解析结果被缓存在 `_ACTIVE_CONFIG` 中，保证全生命周期配置一致。
3. **双轨存储**：`UnifiedConfig` 对象内部同时维护了合并后的 `_raw` 字典以及独立的 `_llm_config` (Pydantic 对象)。

## 5. Goal Mode 的配置边界

Goal Mode 只能配置在顶层 Supervisor Agent YAML，不属于全局或 Application
`system.yaml` overlay，Worker 也不能配置。Goal task checkpoint 额外包含
`goal.json`；每个 run manifest 暴露相同的结构化状态，终态复制到
`audit/goal.json`。中断后沿用同一 `task_id` resume。完整字段、continuation 和调度语义见
[Goal Mode](goal_mode.md)。

## 安装后的包与项目路径

Python 包统一为 `agentloom`，使用 `python -m agentloom` 或 `loom` 命令。
原有 `src` 包和模块命令已移除。安装 wheel 后从项目外启动时，将
`AGENTLOOM_PROJECT_ROOT` 设置为包含 `config/system.yaml`
的项目目录；没有显式配置时，继续沿父目录发现项目。生成的脚本记录相对输出
文件的项目位置，也接受该环境变量覆盖。项目工具仍使用 `applications.*`，
运行时从选定项目加载，不将整个项目加入框架的模块搜索路径。
