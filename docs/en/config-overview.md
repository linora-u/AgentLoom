# AgentLoom Configuration System Overview

## 1. Where to edit settings

| Location | What it controls |
|---|---|
| Project `config/system.yaml` | Shared model profiles, runtime storage, permissions, logging, trace and defaults. |
| Application `config/system.yaml` | Optional overrides and named Worker routes with concurrency limits. |
| Agent `workflows/*.yaml` | Task, `agent_runtime`, `model_type`, prompt, tools, hooks and skills. Only a top-level Supervisor may enable [Goal Mode](goal_mode.md). |
| `config/model.local.yaml` in the project or Application | Git-ignored keys and private overrides for profiles defined at that level. |

See [Agent YAML](agent_config.md), [system settings](system_config.md) and [model settings](llm_config.md).
Inspect the effective settings and their sources without importing extension functions or calling a model.

```bash
loom config show applications/mixed_runtime_validation/workflows/smol_to_pi.yaml
```

## 2. Configuration Loading and Merging Hierarchy (Cascade)

AgentLoom uses `LayeredConfigBuilder` to implement immutable and validation-supporting deep configuration merging. The loading process accumulates from bottom to top, with each upper layer overriding the previous one.

### Override and Merge Rules
1. **Dictionary (Dict) deep merge**: For example, merging nested `tool_access_control` fields.
2. **Scalar and list complete replacement**: If an upper layer defines a list, it directly replaces the lower layer's list without concatenation.
3. **Node validation**: Each merged layer is validated through Pydantic (`RootSettings`).

### Hierarchy Overview

```mermaid
flowchart TD
  A["1. Framework defaults"] --> B["2. Global config/system.yaml"]
  B --> C["3. Application-level <app>/config/system.yaml (optional)"]
  C --> D["4. Agent YAML whitelisted field overrides"]
  D --> E["Effective Config"]
```

#### Level 1: Global Base Configuration
The system first locates the project root directory (`agent_root`) and loads `config/system.yaml` as the global foundation.

#### Level 2: Application-level Override (App Overlay)
When loading an Agent YAML, the system automatically searches upward for its parent `applications/<app>` directory. If a `config/system.yaml` exists in that application directory, it is deep-merged on top of the global configuration.

#### Level 3: Agent-level Override
In addition to defining its task and optional system prompt, an Agent YAML can override selected system configurations. The whitelisted fields that support override (`_WORKFLOW_OVERLAY_KEYS`) are:
- `system`, `runtime_options`, `context_engine`, `tool_access_control`, `tools`, `tool_metadata`, `tool_output_limits`, `skills`, `shell_settings`, `default_toolsets`, `toolsets`, `mcp_servers`, `self_learning`, `hooks`.

`context_engine` is intentionally small. It is enabled by the task runtime and uses the task-scoped checkpoint context store; normal overrides should only tune:

```yaml
context_engine:
  min_chars: 2000
  preview_max_chars: 3000
```

Do not add a second retrieval path or a disable switch around ContextEngine. Large tool/worker output should be restored through `loom_retrieve_context` and `ContextRef`.

### Runtime storage ownership

Application `config/system.yaml` may override `logging` and `trace` for that application. Runtime storage and retention remain project-only, preserving one task-discovery boundary per process. Agent YAML cannot override `runtime` or `logging`.

Isolated subprocesses may override the complete runtime home with `AGENTLOOM_RUNTIME_ROOT`; the override never moves self-learning alone.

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

Every attempt writes `.agentloom/runs/<application_id>/<run_id>/{manifest.json,logs,audit,artifacts}`. Completed attempts also retain `artifacts/result.txt`, `audit/task_tree.json`, and `audit/task_events.jsonl` when that evidence exists; `manifest.json` records their paths before a successful checkpoint is cleaned up. Resume creates a new `run_id` but keeps the logical task's `task_id`, `.agentloom/checkpoints/<application_id>/<task_id>/`, and `.agentloom/workspaces/agents/<application_id>/<agent_path>/tasks/<task_id>/`. Durable schedules use `.agentloom/schedules/` and move with the same root override. The Agent workspace and Application-owned `output_dir` remain separate storage domains.

File logging follows `logging.file_enabled` and is bounded by size/backup count. `loom run --no-file-log` disables only the current attempt's file log; it does not disable checkpoints or Shell audit. `loom clean-runtime` applies run retention within the canonical runtime home.

## 3. Models and extensions

Each level loads `model` from `system.yaml` and applies field overrides from its private `model.local.yaml`. An Application profile replaces the entire project profile of the same name, including its credentials. Other profiles and an unspecified `model.default_model_type` are inherited. Cross-Application Workers use their own Application's catalog. The Agent selects a profile with `model_type` and an execution engine with `agent_runtime`.

Declare Worker paths relative to the Application root. A role name identifies a Worker and its concurrency limit. This setting does not change the size of an input batch.

```yaml
# Application config/system.yaml
agents:
  review:
    path: workflows/worker_agents/pi_reader.yaml
    concurrency: 3
trace:
  backend: local
```

Tools and [hooks](hooks.md) can point directly to trusted, importable Python functions in the Agent YAML. A Run shares one trace recorder across its Agents. Choose `trace.backend: local` to record locally or `trace.backend: "off"` to disable tracing. To customize recording, replace the backend entry with a factory in project or Application `system.yaml`.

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

The example reproduces local recording. For other behavior, return a `TraceRecorder` subclass bound to the supplied context. The framework creates and closes it once per Run. Do not combine `backend` with a factory, declare `trace` alongside `runtime.trace` in the same file, or set trace policy in an Agent YAML.

## 4. Global C Singleton (Unified Access)

Regardless of how configurations are merged, both developers and the framework's underlying layers access configuration through a unique `C` singleton object. `C` encapsulates complex merging logic and provides a very simple API.

```python
from agentloom.config import C

# 1. Access system configuration
tools_list = C.get_nested("tools", "default", default=[])
context_preview_chars = C.get_nested("context_engine", "preview_max_chars", default=3000)

# 2. Access LLM configuration
api_key = C.llm_api_key                # Reads api_key from the default model type
temp = C.get_model_config("powerful", "temperature")  # Get parameters for specific model

# 3. Access raw merged dictionary
full_dict = C.raw
```

**How it works**:
1. **Lazy loading**: On first access to `C`, it triggers finding and merging all configuration file layers from the root directory.
2. **Global caching**: The parsed results are cached in `_ACTIVE_CONFIG`, ensuring configuration consistency throughout the lifecycle.
3. **Dual storage**: The `UnifiedConfig` object internally maintains both the merged `_raw` dictionary and an independent `_llm_config` (Pydantic object).

## 5. Goal Mode configuration boundary

Goal Mode is configured only in a top-level Supervisor Agent YAML. It is not a
global or Application `system.yaml` overlay, and Workers cannot configure it.
Goal task checkpoints add `goal.json`; every run manifest projects the same
structured state and terminal evidence is copied to `audit/goal.json`.
Interrupted Goals resume with the same `task_id`. See [Goal Mode](goal_mode.md)
for configuration, continuation, and schedule behavior.

## Installed package and project context

The Python package is `agentloom`; use `python -m agentloom` or the `loom`
console command. The former `src` package and module commands have been removed.
For an installed wheel launched outside a project, set `AGENTLOOM_PROJECT_ROOT`
to the directory containing `config/system.yaml`. Without
an explicit root, the existing project-ancestor discovery still applies.
Generated scripts record their project location relative to their output file
and accept the same environment override. Project tools remain in
`applications.*`; execution loads that namespace from the selected project
without adding the entire project to Python's framework import search path.
