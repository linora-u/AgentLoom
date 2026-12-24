# Application 生成规范

## 标准目录

```
applications/<app_name>/
├── README.md
├── <app_name>_app.py                 # 可选：需要预处理、后处理或批处理时创建
├── extensions/
│   └── <tool_module>.py
├── skills/
│   └── <skill_name>/
│       └── SKILL.md
├── hooks/
│   └── <hook_name>/
│       ├── HOOK.yaml
│       └── scripts/
├── config/
│   ├── system.yaml                    # 应用模型、Worker 路由、Trace 与系统覆盖
│   ├── model.local.yaml               # 可选，私有凭据，Git 忽略
│   └── prompts/                       # 可选，较长的提示词
└── workflows/
    ├── <app_name>_agent.yaml
    └── worker_agents/
        └── <worker>.yaml
```

`workflows/` 是 Application 标识；`extensions/` 按需放置 Python 工具、Hook 和 Trace 工厂；`skills/` 只存放应用私有 Skill；`hooks/` 只存放显式引用的独立 Hook Bundle；`config/` 在需要应用级系统或模型配置时创建。

模型路由、温度、重试、限流等写在项目或所属应用的 `config/system.yaml`，密钥和私有请求头写在同级 `config/model.local.yaml`，Agent 通过 `model_type` 选择。框架自动按模型名整条覆盖；应用未覆盖的项目模型仍可使用。

创建目录前先执行 [`reuse-first.md`](reuse-first.md) 的复用门禁。Application 入口默认调用公开接口，不创建 `YamlConfiguredAgent` 子类、不覆盖 Tool Gateway、不包装 PI/smolagents Runtime，也不维护第二套 YAML 或模型配置加载。

## 文件生成顺序

1. `workflows/<app_name>_agent.yaml`
2. `workflows/worker_agents/*.yaml`

如果用户要求长期自动推进目标，可在第 1 个顶层 Supervisor YAML 配置 Goal Mode。
使用 `goal: true` 或 `goal: {enabled: true}`。Goal 持续推进直到显式完成、中断或错误。
Worker YAML 一律不写 `goal`。
3. `skills/<skill_name>/SKILL.md` 与必要资源
4. `hooks/<hook_name>/HOOK.yaml` 与脚本（仅使用 Bundle 时）
5. `extensions/*.py`
6. `config/system.yaml`
7. `<app_name>_app.py`（可选；只有需要预处理、后处理或批处理时创建）
8. `README.md`

没有对应需求时不要创建空目录。应用专属 Skill 与 Hook Bundle 分别放在 Application 的 `skills/`、`hooks/` 下，并在配置中分别启用。

## 入口脚本模板

默认优先使用直接 YAML 入口：

```bash
.venv/bin/loom run applications/<app_name>/workflows/<app_name>_agent.yaml
```

`<app_name>_app.py` 不是 Application 必需文件。只有当应用需要预处理/后处理、批量循环或 `file_logging`/`resume` 包装时，才创建入口脚本。任务只由 Agent YAML 的 `task` 提供。

需要程序传入结构化 Worker 数据时，入口使用 `Application.open()` 与 Worker `invoke/map`。入口负责业务输入和结果，不负责创建 Agent、加载 YAML Tool、发送模型请求或实现运行生命周期：

```python
from agentloom.app.application import Application
from agentloom.execution.concurrency.batch_models import WorkItem

with Application.open("applications/<app_name>") as app:
    worker = app.worker("workflows/worker_agents/<worker>.yaml")
    outcome = worker.invoke(WorkItem("item-1", {"request": "..."}))
```

```python
#!/usr/bin/env python3
from __future__ import annotations

import os
import sys

import fire

project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from agentloom.app.runner import run_app


def main(file_logging: bool | None = None, resume: str | None = None):
    result = run_app(
        "applications/<app_name>/workflows/<app_name>_agent.yaml",
        file_logging=file_logging,
        resume_task_id=resume,
    )
    print(result)
    return result


if __name__ == "__main__":
    fire.Fire(main)
```

`file_logging=None` 表示遵循全局 `logging.file_enabled`，`False` 表示仅关闭当前 attempt 的文件 runtime log；checkpoint 和 Shell audit 不受影响。不要保留旧 `log_to_file` 参数兼容。

## Tool 生成原则

- Tool 是普通 Python 函数，不需要装饰器。
- 函数名就是 YAML 中的 `function`。
- docstring 是工具说明来源，必须写清输入输出。
- 不要让 LLM 做文件遍历、CSV 解析、JSON 校验、批量循环、缓存写入这类确定性工作。
- 普通函数的固定 Schema 用 `module/function`。Schema 需要依据本次 Worker 输入生成时，使用 YAML Tool factory 返回 `ToolBinding`，通过 `current_tool_factory_context()` 读取输入；不要为此创建 Agent 子类或覆盖 `_build_tool_gateway()`。
- Tool 成功后应立即结束当前 Agent 时，设置 `ToolBinding.terminal_on_success=True`；不要用 Application 自定义 Gateway 改写终结语义。
- Tool factory 只生成本次调用的定义和绑定。模型调用、错误投影、重试预算、PI 会话和运行收尾仍由 AgentLoom 管理。

## Skill 生成原则

- Skill 包使用 `skills/<skill_name>/SKILL.md`，文件名按 `SKILL.md` 书写。
- `SKILL.md` frontmatter 至少写 `name` 和 `description`；可选字段只有 `license`、`compatibility`、`metadata`。
- 参考资料放 `references/`，脚本放 `scripts/`，模板或静态素材放 `assets/`。
- 约定目录会自动发现；额外目录只用 `skills.paths` 配置。
- Skill 只提供说明，不授予脚本、网络或工具权限；需要执行时使用 Agent 已有工具和权限。
- 如果某个 skill 只服务当前 Application，放在 `applications/<app_name>/skills/`；确实跨应用复用时，再考虑全局 runtime skill。
- `SKILL.md` 不得包含 `hooks`；在 Agent YAML 的 `hooks` 中用 `module` 和 `function` 声明 Python Hook，也可直接指定 Shell 命令或显式引用 Bundle。

## 应用级 config/system.yaml 原则

应用需要声明自己的模型、Worker 角色、Trace 或其他系统行为时创建该文件。

```yaml
hooks:
  bundles:
    my-hook:
      path: hooks/my-hook
toolsets: []   # 纯规划 Agent 可显式关闭内置工具
tool_access_control:
  path_validation:
    - tools: ["read_file", "grep_search", "shell_tool"]
      include_paths: ["/absolute/allowed/path"]
shell_settings:
  allowed_commands: "*"
  allowed_operators: "*"
  audit_log:
    enabled: true
    log_policy_snapshot: true
    log_success: false
mcp_servers:
  path: "config/.mcp.json"
```

列表是整体替换，不是追加；写 Agent 级 `toolsets`、`skills` 这类列表时要表达完整意图。完整配置面见 `configuration-surface.md`。

`allowed_commands: "*"` 与 `allowed_operators: "*"` 是全放开，只适合可信开发环境或先观察 audit 的探索阶段。用户不确定权限时，先运行真实 workflow，读取当前 run 的 `manifest.json` 和 `audit/shell.jsonl`，再根据 `[POLICY_SNAPSHOT]` 与拦截事件收敛命令、操作符、路径或 sandbox 配置。

## README 必写内容

- 这个 Application 解决什么问题。
- 输入参数是什么。
- 输出是什么。
- Supervisor/Worker/Tool 分工。
- 如何运行。
- 验证命令和当前验证结果。
- 已知问题和未执行的验证。
