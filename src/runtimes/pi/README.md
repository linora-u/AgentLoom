# Pi runtime (tickets 07, 09, 10)

This adapter runs real `@earendil-works/pi-coding-agent` **1.11.0** AgentSessions.
Python owns Application identity, receipts, Hook Run/Stop and resource cleanup;
Pi owns its in-memory conversation and native provider protocol. No smol model,
Tool, Todo, final_answer implementation or message format is required.

## Install and run

Node **22.19+** with npm is required. Environment-proxy mode requires Node
**22.21+ on the 22.x line, or 24+**. Use uv as the Python environment and
installation entry point:

```sh
uv run --locked loom runtime install pi
```

This downloads the published SDK using `npm ci --ignore-scripts`, then builds
AgentLoom's bridge and verifies its imports. `package.json` fixes the SDK at
**1.11.0**. `package-lock.json` fixes transitive versions and integrity hashes.
uv manages Python dependencies; npm installs this Node package. No SDK source
checkout, global Pi command, or manual npm build is needed.

The SDK is installed in `<python-prefix>/share/pi/bridge/node_modules/`.
Generated JavaScript lives in the adjacent `dist/` directory. Only our adapter/bridge
source and dependency declarations are committed. The repository-root `pi/`
reference checkout is not used by the production runtime or installer.

Repeated installation reuses a successful result unless the source, schema or
lock changes. Concurrent installers share a process lock; failures leave no
success marker and can be retried with the same command. Install before starting
Applications; Node/npm and network access are needed for the initial download.
The equivalent Python entry point is `python -m agentloom.runtimes.pi.install`.

Define profiles in `config/system.yaml`, keep API keys in `config/model.local.yaml`, and select Pi in the Agent YAML.

```yaml
name: direct_answer
agent_runtime: pi
description: Answer the user's question directly.
system_prompt: Give a concise answer.
task: Explain what AgentLoom Applications do.
tools: []
toolsets: []
```

Checkpoint is optional for this Application; enable it when task resume is
required. Run with the existing
`loom run applications/<app>/workflows/root.yaml` or `execute_app` entry.
Dependency installation is explicit; Application execution never runs npm.
Python packages include our bridge sources, schema and lock, not `node_modules`
or build artifacts. The same installer prepares the package's Pi directory.
Pi-only dependency profiles and final clean-install acceptance remain ticket 13.
The installer fingerprints every bridge TypeScript source, the schema and locks;
adding a helper file also invalidates an old build. The downloaded SDK stays in
the adapter's ignored dependency directory and is never vendored into Git.

## Selected tools and artifacts

Select official native tools explicitly with `tools: [{name: read}, {name: edit},
{name: write}, {name: bash}]`, or the `pi_read`, `pi_edit`, `pi_write`, `pi_bash`
toolsets. AgentLoom authorizes final Hook-adjusted arguments and rechecks them
immediately before the official SDK executor runs. Read an existing file first,
then wait for that result before editing or overwriting it. File history and
Shell command policies use the shared NativeToolHost; smol executors are not used.

When a model makes a structured call to an unselected tool, Pi's own agent loop
returns a `Tool <name> not found` error result to the model and continues. Repeated
unknown calls are bounded by `runtime_options.max_stop_attempts`. Textual DSML
tool-call markup has no Pi tool-call ID and is never executed. The bridge detects
that markup and returns feedback through the same Pi session so the model
can answer or explain the missing capability; repeated invalid output fails the
Run with `output_validation` instead of being reported as a successful answer.

Complete SDK results and first captured query output travel through private,
digest-checked files. Missing captures fail the Application. The public journal
persists the original before acknowledging a tool result; large results have a
bounded display and a ContextRef when context storage is available. Select
`loom_retrieve_context` when the agent needs to inspect those artifacts. Read
offset/limit remain the original query boundary, not a license to reread the file.

For Bash, the original **collected** stdout/stderr is preserved. The pinned SDK does
not expose pipe EOF and may close a quiet pipe inherited by a background process.
Its coverage is therefore `captured_stream`, completeness `unknown`, with an
explicit limitation; exit 0 never establishes complete output or trusted memory
evidence. Timeout, abort and missing exit status are uncertain, not success.
Cancellation cleans managed descendants using the instance's inherited process
token. This is not an OS sandbox; configurations requiring an unsupported sandbox
or protected Shell query mapping are rejected before execution.

## Model projection

| Profile setting | Pi behavior |
| --- | --- |
| `adapter: openai_chat` / `openai_responses` | Native OpenAI Completions / Responses SDK transport |
| `adapter: openai_chatgpt_responses` | Pi OpenAI subscription OAuth over the public Responses API |
| `adapter: openai_codex_responses` | Pi Codex OAuth through the ChatGPT subscription backend |
| `model` | Preserve the model ID, removing the legacy `openai/` or `gemini/` routing prefix |
| `base_url`, `api_key` | Selected endpoint and in-memory credentials; no user auth discovery |
| Effective request headers | Literal private headers; no Pi command/env interpolation |
| `temperature`, `max_output_tokens` | Native stream options. Final HTTP payload preserves an explicit cap unchanged; omitted/null Chat, Responses and Codex profiles send no cap. ChatGPT public subscription profiles reject explicit caps |
| `context_window`, `input_token_limit`, legacy `max_tokens` | Resolved window is applied before session creation. Legacy YAML `max_tokens` alone preserves its historical budgets and source |
| `input_token_reserve` | Independent local input planning; default compaction reserve follows it. Clearing a cap retains the reserve; native compaction settings override it |
| `max_model_output_tokens`, `model_output_capability_source` | Verified output capability only. Subscription catalog metadata remains native; custom unknown capability uses SDK-only `0`, never an HTTP cap or the context window |
| `timeout` | Converted from seconds to both the native provider timeout and the HTTP response-header and body-idle timeouts. Native `runtime_options.httpIdleTimeoutMs` can override the socket limits |
| `num_retries`, `retry_delay`, `max_retry_delay` | Mapped to native retry counts, `baseDelayMs`, `maxAgentDelayMs` and provider `maxRetryDelayMs`; the SDK owns retries and fallback |
| `requests_per_minute` | No Pi SDK equivalent; Pi does not implement an additional limiter |
| `context_cache` | Pi's native short/none cache hint; actual cache support is provider-dependent |
| `extra_body`, sampling parameters | Passed through native `samplingParams`; support depends on the provider |
| `top_p`, `seed`, `reasoning_effort` | Explicit provider parameters; Responses maps reasoning effort into `reasoning.effort` |
| `reasoning_summary: false` | For Responses profiles with an explicit `reasoning_effort`, omit the SDK's default `reasoning.summary` and send the configured effort. Leave unset to retain SDK defaults. `extra_body` still takes precedence. |
| `tool_choice`, `parallel_tool_calls` | Native sampling parameters for compatible providers |

Missing budget fields inherit in patches/overlays; explicit null clears a cap.
Caps must be strict positive integers. Extra aliases, including nested
`extra_body`, normalize only when they agree; conflicts fail before HTTP.
Pi chooses the compaction summary limit from the model's output capability
and available context. `compaction.reserveTokens` controls when to compact.
The ordinary profile output cap applies only to conversational turns.
Final HTTP traces include effective/wire cap, source and input reserve.
Provider length truncation is retryable `output_validation` with raw reason,
usage and budget evidence; retries do not silently raise the budget.

`runtime_options` passes directly to `SettingsManager.inMemory`, except
`max_steps` and `max_stop_attempts`, which belong to AgentLoom's execution and Stop gates. Native settings
override the mapped model-profile defaults. For example:

```yaml
runtime_options:
  compaction:
    enabled: true
    reserveTokens: 16384
    keepRecentTokens: 20000
  retry:
    maxRetries: 2
    baseDelayMs: 15000
    maxAgentDelayMs: 30000
    provider:
      timeoutMs: 900000
      maxRetries: 2
      maxRetryDelayMs: 30000
  transport: auto
```

The two native retry budgets apply at the provider and session layers; configure
them separately here when needed. The bridge does not validate SDK settings,
classify transient errors, retry requests, impose a context-token gate, force
SSE, or change private compaction state. Pi applies its own defaults and
validation. AgentLoom keeps its Application/Stop, tool authorization, output
contract and evidence interfaces. HTTP capture uses the SDK's `fetch` option;
search evidence uses `onProviderStreamEvent`, without waiting for a cloned
response stream to close.

Pi usage receipts preserve the SDK's reported reasoning token count across
model turns and Stop continuations, including truncated and failed runs.
Reasoning tokens are a subset of output, and cached input is a subset of input;
neither is added again to the total. Per-model normalized usage includes
`reasoning_tokens` when the SDK's original usage has `reasoning`, including an
explicit zero. The original `response_ref` remains the source for which SDK
fields were present. Aggregate zero is not proof that an unreported count was
zero. Pi's OpenAI parsers normalize a missing provider reasoning split
to zero when provider usage exists, so that upstream distinction is unavailable
at this boundary; AgentLoom does not infer it or reconstruct it from token totals.
Public Pi runtime usage events are cumulative snapshots for the entire runtime
invocation, including completed Stop continuations. Read the latest snapshot;
repeated bridge snapshots do not represent additional token use.

Both subscription adapters use Pi's own OAuth credentials. **OpenAI → Sign in
with ChatGPT** authorizes the public Responses API; **OpenAI Codex** authorizes
the native Codex backend. AgentLoom passes Pi's `auth.json` path into its
isolated process; Pi reads it and refreshes the selected credential. The
default path is `~/.pi/agent/auth.json`, or `PI_CODING_AGENT_DIR/auth.json` when
set in the parent environment. Keep subscription tokens in the Pi credential store. For
`openai_codex_responses`, a missing login or failed token refresh starts Pi's
subscription OAuth flow, opens the system browser, waits up to 15 minutes for
the callback, and then continues the same Run. A headless session uses Pi's
device-code flow and prints its URL and code. Concurrent Runs share one login
attempt; a cancelled or failed login leaves the Run failed without changing
providers. The public `openai_chatgpt_responses` adapter retains its own
separate login requirement.

```yaml
model:
  codex_luna:
    adapter: openai_chatgpt_responses
    model: gpt-6-luna
    context_window: 272000
    # Public subscription route: leave max_output_tokens unset.
    timeout: 300
    num_retries: 0
    reasoning_effort: xhigh
    service_tier: default
    web_search: auto
```

Set `model_type: codex_luna` on only the Pi Agents that should use the
subscription. `web_search` is `off`, `auto`, or `required`. `required` requests
native provider `web_search` on every Model request. The bridge records the completed call and structured URL
citations in Model evidence and Run events, then appends clickable sources to a
plain-text answer when citations exist. It does not infer citations from answer
text. `reasoning_effort` is passed as the SDK thinking level; omitted values use
SDK defaults. For the public adapter, `service_tier: default` requests
Standard and `fast` requests Fast. This adapter uses
`https://api.openai.com/v1/responses`, rejects API keys and custom URLs, and
records the response tier as the effective tier. The current subscription
authorization rejects `fast` and completes `priority` requests at `default`.

For native Codex subscription Fast, select `adapter: openai_codex_responses`
and `service_tier: fast` in each Pi profile. Pi sends `priority`, the request
value used by Codex. Codex CLI `/fast` and `config.toml` do not configure Pi.
The bridge records the requested tier and raw response tier separately. OpenAI
says native Codex's response field is not a reliable end-to-end Fast indicator;
the Run event leaves `effective` null on this route. A completed `priority`
request proves the profile and wire path, while per-request Fast allocation
requires separate usage evidence. A bounded, interleaved subscription latency
probe in `docs/research/news_agent_pi_1_0_0_public_fast_20261003.md` found an
aggregate speed gain with two slow `priority` request outliers; latency does
not identify the server-side tier of an individual request.

For both subscription adapters, the bridge sets `supportsAdditionalTools: false`
on the selected model. This keeps function declarations in the top-level `tools`
array so the bridge can publish the configured schemas with optional fields
and remove functions during final delivery and output correction. The bridge
still validates and authorizes tool arguments before execution.

Other protocols/settings fail explicitly. `system_prompt_boundary` is unsupported.
Tool forcing/parallel tools are rejected. Provider error bodies are never exposed
in public errors because they may echo credentials or prompts.

## Lifecycle and limits

- `runtime_options.max_steps` is a strict positive integer, default 80. One
  completed assistant reply and all of its tool calls count as one step. Native
  `finishTurn` settles the current tool batch before ending at the limit;
  `prepareRequest` prevents another conversational request after exhaustion.
  A successful terminal tool or natural final answer on the last step remains
  success. Exhaustion before completion emits `max_steps_error` and raises a
  non-retryable `AgentRuntimeError(category="max_steps")`.
- Output corrections and blocked Stop continuations share the same invocation
  budget. A checkpoint resume retains the recorded assistant-step count.
  Separate Worker invocations have separate budgets. PI's native compaction
  requests do not consume conversational steps and auto compaction stays enabled
  unless explicitly disabled in the native settings.
- Selected native and platform tools, Worker, Goal and compatible same-runtime
  checkpoint resume are enabled. Unselected tools fail immediately. Native
  grep/find/ls and optional professional writes remain unsupported; no implicit
  Markdown tools are injected.
- No implicit local tools, extensions, skills, prompt templates, context files,
  user settings or saved sessions are discovered. A selected Codex profile uses
  Pi's saved OAuth credential file and its configured native web-search mode.
- Stop uses the invocation's AgentLoom Hook Run. A block continues the same native
  in-memory session with the reason/context. `runtime_options.max_stop_attempts`
  bounds terminal-delivery attempts (default 3), including structured-output
  corrections; persistent rejection fails the Application.
- Sequential workflow tasks may continue the current in-memory session.
  Persisted resume restores an SDK 1.11.0 session only for the same Application,
  task, selected definition, bridge/state version and workspace. A resumed
  attempt uses a new Run while preserving the original call identities.
  Older Pi checkpoints are rejected; start a new Task. `additional_args` is
  explicitly unsupported.
- Bridge stdout contains only validated v2 frames. Application/CLI stdout follows
  its existing output contract. Cancellation, EOF, invalid frames and close settle
  pending requests and clean up the owned process group.
- Model retries do not replay completed tools. Committed native and Worker
  results can be reconciled into the restored SDK session without invoking the
  tool again. Calls interrupted before dispatch become explicit not-executed
  results; executing or otherwise uncertain effects stop automatic resume.

## Verification

```sh
.venv/bin/python -m pytest tests/pi_test -q
cd .venv/share/pi/bridge && npm run typecheck
```

The tests use real Application assembly, registry, SDK and HTTP requests. Only
the remote model service is replaced by deterministic SSE fixtures. Process
failure tests corrupt/terminate actual child processes at the OS boundary.

`tests/pi_test/run_live_applications.py` is an opt-in live campaign. It loads the catalog
and private overrides in memory, runs 32 Applications
across eight named profiles, and records receipts/answers separately from secrets.
Never commit campaign private configurations or execution logs.
