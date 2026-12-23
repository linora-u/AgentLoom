/** One SDK session per managed process. stdout is exclusively protocol JSONL. */
import { createInterface } from "node:readline";
import { createServer } from "node:net";
import { closeSync, readFileSync } from "node:fs";
import { isDeepStrictEqual } from "node:util";
import { Ajv2020 } from "ajv/dist/2020.js";
import type { ValidateFunction } from "ajv";
import { Agent, EnvHttpProxyAgent, setGlobalDispatcher } from "undici";
import type { AssistantMessage } from "@earendil-works/pi-ai";
import { configureModel, type SearchEvidence } from "./model.js";
import { providerError } from "./errors.js";
import { credentialGuard } from "./privacy.js";
import { memoryCredentials } from "./credentials.js";
import { decode } from "./protocol.js";
import { nativeTools } from "./tools.js";
import { restoreSession, SessionPersistence } from "./checkpoint.js";
import { enableInstructionOnlyTurns, runInstructionOnlyTurn } from "./session.js";
import { randomUUID } from "node:crypto";
import { dirname, join } from "node:path";
import {
  ModelRuntime, SettingsManager, SessionManager, DefaultResourceLoader,
  createAgentSession, type AgentSession,
} from "@earendil-works/pi-coding-agent";

type Obj = Record<string, any>;
type Frame = {version: 2; kind: string; instance_id: string; run_id: string | null; request_id: string; payload: Obj};
const sdkPackage = new URL("../package.json", import.meta.resolve("@earendil-works/pi-coding-agent"));
const sdkVersion = JSON.parse(readFileSync(sdkPackage, "utf8")).version as string;
const capabilities = {structured_tools: true, parallel_tools: true, checkpoint_resume: true, subagents: true, goal: true, stop_hooks: true, structured_output: true};
const agentDir = process.argv[2];
const piAuthPath = process.argv[3];
const privateAuthFd = process.argv[4];
const privateAuth = privateAuthFd ? JSON.parse(readFileSync(Number(privateAuthFd), "utf8")) : undefined;
if (privateAuthFd) closeSync(Number(privateAuthFd));
let instance: string | undefined;
let session: AgentSession | undefined;
let persistence: SessionPersistence | undefined;
let restoredPhase: string | undefined;
let current: {frame: Frame; abort: AbortController} | undefined;
let closing = false;
let nativeIncomplete = false;
let reportSearch: ((identity: Obj, attempt: number, result: SearchEvidence) => void) | undefined;
let reportTier: ((identity: Obj, attempt: number, tier: string) => void) | undefined;
let outputCorrection = false;
let terminalToolRecord: Obj | undefined;
let stepLimit = 80;
let completedSteps = 0;
let stepBudgetExhausted = false;
let httpIdleTimeoutMs: number | undefined;

// Provider request deadlines and socket idle timeouts are independent. Set
// both socket limits for the active Run while keeping the pool across Runs
// and preserving the fetch implementation used by the host and SDK.
const dispatcher = process.env.NODE_USE_ENV_PROXY === "1"
  ? new EnvHttpProxyAgent({allowH2: false, proxyTunnel: true})
  : new Agent({allowH2: false});
setGlobalDispatcher(dispatcher.compose(dispatch => (options, handler) => {
  const timeout = httpIdleTimeoutMs;
  return dispatch(timeout === undefined ? options : {
    ...options, headersTimeout: timeout, bodyTimeout: timeout,
  }, handler);
}));

const terminalSubmission = (): Obj | undefined => terminalToolRecord;
const seen = new Set<string>();
const callbacks = new Map<string, {runId: string | null; method: string; resolve: (value: Obj) => void; reject: (error: Error) => void}>();
const write = (value: unknown) => process.stdout.write(JSON.stringify(value) + "\n");
const response = (frame: Frame, payload: Obj) => write({version: 2, kind: "response", instance_id: frame.instance_id, run_id: frame.run_id, request_id: frame.request_id, payload, error: null});
const failure = (frame: Frame, category: string, message: string) => write({version: 2, kind: "response", instance_id: frame.instance_id, run_id: frame.run_id, request_id: frame.request_id, payload: null, error: {category, message, retryable: false}});

function textualToolCallName(text: string): string | null {
  if (!/<[｜|]DSML[｜|]tool_calls>/.test(text)) return null;
  return /<[｜|]DSML[｜|]invoke\s+name="([A-Za-z_][\w.-]{0,79})"/.exec(text)?.[1] ?? null;
}

function invoke(payload: Obj): Promise<Obj> {
  const active = current;
  if (!active || active.abort.signal.aborted) return Promise.reject(new Error("Inactive Pi run"));
  const requestId = `pi:${randomUUID()}`;
  return new Promise((resolve, reject) => {
    callbacks.set(requestId, {runId: active.frame.run_id, method: payload.method, resolve, reject});
    write({version: 2, kind: "request", instance_id: instance, run_id: active.frame.run_id, request_id: requestId, payload});
  });
}

function rejectCallbacks() {
  for (const pending of callbacks.values()) pending.reject(new Error("Pi run interrupted"));
  callbacks.clear();
}

async function codexCallbackPortAvailable(): Promise<boolean> {
  const server = createServer();
  return new Promise(resolve => {
    server.once("error", () => resolve(false));
    server.listen(1455, "127.0.0.1", () => server.close(() => resolve(true)));
  });
}

async function ensureCodexLogin(runtime: ModelRuntime, model: NonNullable<ReturnType<ModelRuntime["getModel"]>>,
    event: (kind: string, payload: Obj) => void): Promise<void> {
  let auth;
  let reason = "missing";
  try {auth = await runtime.getAuth(model, {signal: current?.abort.signal});}
  catch {
    if (current?.abort.signal.aborted) throw new Error("Interrupted");
    reason = "refresh_failed";
  }
  if (auth?.source === "OAuth") return;
  event("run", {phase: "auth_login_required", reason});
  const browserLogin = Boolean(process.env.DISPLAY || process.env.WAYLAND_DISPLAY) &&
    await codexCallbackPortAvailable();
  const controller = new AbortController();
  const interrupted = () => controller.abort();
  current?.abort.signal.addEventListener("abort", interrupted, {once: true});
  if (current?.abort.signal.aborted) controller.abort();
  let timedOut = false;
  const timeout = setTimeout(() => {timedOut = true; controller.abort();}, 15 * 60_000);
  try {
    await runtime.login("openai-codex", "oauth", {
      signal: controller.signal,
      prompt: async prompt => {
        if (prompt.type === "select") return browserLogin ? "browser" : "device_code";
        if (prompt.type === "manual_code") {
          // The SDK races this prompt against its loopback callback. The
          // browser callback wins and aborts the unused manual prompt.
          return new Promise<string>((_resolve, reject) => {
            if (prompt.signal?.aborted) {reject(new Error("Login prompt cancelled")); return;}
            prompt.signal?.addEventListener("abort", () => reject(new Error("Login prompt cancelled")), {once: true});
          });
        }
        throw new Error("Unsupported Pi Codex login prompt");
      },
      notify: notice => {
        if (notice.type === "auth_url") event("run", {phase: "auth_open_browser", url: notice.url});
        if (notice.type === "device_code") event("run", {phase: "auth_device_code", url: notice.verificationUri, code: notice.userCode});
      },
    });
    auth = await runtime.getAuth(model, {signal: controller.signal});
    if (auth?.source !== "OAuth") throw new Error("Missing OAuth credential after login");
    event("run", {phase: "auth_login_completed"});
  } catch {
    throw new Error(timedOut ? "Pi Codex login timed out after 15 minutes" :
      "Pi Codex login was not completed; complete browser authorization and retry");
  } finally {
    clearTimeout(timeout);
    current?.abort.signal.removeEventListener("abort", interrupted);
  }
}

async function createSession(p: Obj, event: (kind: string, payload: Obj) => void): Promise<AgentSession> {
  nativeIncomplete = false;
  outputCorrection = false;
  const s = p.model.settings;
  const privacy = credentialGuard(p.additional_args?.bound_private_values);
  const codex = p.model.protocol === "openai_codex_responses";
  const chatgpt = p.model.protocol === "openai_chatgpt_responses";
  const subscription = codex || chatgpt;
  if (subscription && !piAuthPath && privateAuth === undefined) throw new Error("Pi ChatGPT credential path is unavailable");
  const runtime = await ModelRuntime.create({
    ...(privateAuth !== undefined ? {credentials: memoryCredentials(privateAuth, privacy.remember)} :
      {authPath: subscription ? piAuthPath : join(agentDir, "auth.json")}),
    modelsPath: null, refreshOnCreate: false,
  });
  const api = codex ? "openai-codex-responses" :
    p.model.protocol === "openai_chat" ? "openai-completions" : "openai-responses";
  const modelId = subscription ? p.model.model_id : p.model.model_id.replace(/^(openai|gemini)\//, "");
  if (!subscription) {
    runtime.registerProvider("agentloom", {
      api, baseUrl: s.base_url || "https://api.openai.com/v1", apiKey: "agentloom-runtime-key",
      models: [{id: modelId, name: modelId, reasoning: Boolean(s.extra_completion_params?.reasoning_effort), input: ["text"],
        cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0}, contextWindow: s.context_window,
        maxTokens: s.max_model_output_tokens ?? 0, compat: {supportsDeveloperRole: false, supportsUsageInStreaming: true, maxTokensField: "max_tokens"}}],
    });
    await runtime.setRuntimeApiKey("agentloom", s.api_key || "no-key");
  }
  const providerId = codex ? "openai-codex" : chatgpt ? "openai" : "agentloom";
  if (subscription) {
    runtime.registerProvider(providerId, {
      models: runtime.getModels(providerId).map(model => model.id === modelId
        ? {...model, contextWindow: s.context_window,
          // Keep declarations in payload.tools so onPayload can expose the
          // public schemas and remove tools on final/correction turns.
          compat: {...model.compat, supportsAdditionalTools: false},
          ...(s.max_model_output_tokens != null ? {maxTokens: s.max_model_output_tokens} : {})} : model),
    });
  }
  const model = runtime.getModel(providerId, modelId);
  if (!model) throw new Error(`Pi ${codex ? "Codex model" : chatgpt ? "ChatGPT model" : "model"} ${modelId} is unavailable`);
  if (codex && privateAuth !== undefined) {
    const auth = await runtime.getAuth(model, {signal: current?.abort.signal});
    if (auth?.source !== "OAuth") throw new Error("Bound Pi subscription credential is unavailable");
  }
  else if (codex) await ensureCodexLogin(runtime, model, event);
  else if (subscription) {
    let auth;
    try {auth = await runtime.getAuth(model, {signal: current?.abort.signal});}
    catch {throw new Error(`Pi ${codex ? "Codex" : "ChatGPT"} credential refresh failed; check the connection or log in through Pi again`);}
    if (!auth) throw new Error(`Pi ${codex ? "Codex" : "ChatGPT"} login is missing; log in through Pi before running this Agent`);
    if (chatgpt && auth.source !== "OAuth")
      throw new Error("Pi ChatGPT subscription login is missing; authorize the OpenAI provider in Pi");
  }
  const {max_stop_attempts: _maxStopAttempts, max_steps: _maxSteps, ...nativeSettings} = p.runtime_options;
  const settings = SettingsManager.inMemory({
    httpIdleTimeoutMs: s.timeout * 1000,
    retry: {maxRetries: s.num_retries, baseDelayMs: s.retry_delay * 1000,
      maxAgentDelayMs: s.max_retry_delay * 1000,
      provider: {maxRetries: s.num_retries, timeoutMs: s.timeout * 1000,
        maxRetryDelayMs: s.max_retry_delay * 1000}},
    enableAnalytics: false, packages: [],
    ...nativeSettings,
    compaction: {reserveTokens: s.input_token_reserve, ...nativeSettings.compaction},
  });
  const restored = p.checkpoint ? restoreSession(agentDir, p.cwd, p.checkpoint) : undefined;
  const manager = restored?.manager ?? SessionManager.inMemory(p.cwd);
  restoredPhase = restored?.bundle.phase;
  persistence = new SessionPersistence(manager, agentDir, () => Boolean(current?.frame.payload.checkpoint_enabled),
    () => ({application_id: current!.frame.payload.application_id, task_id: current!.frame.payload.task_id,
      run_id: current!.frame.run_id, instance_id: instance}), invoke, restored?.bundle);
  let finalDelivery = false;
  const identity = (callId: string, nativeParentId?: string | null) => ({application_id: current!.frame.payload.application_id,
    task_id: current!.frame.payload.task_id, run_id: current!.frame.run_id, instance_id: instance, call_id: callId,
    native_session_id: manager.getSessionId(), native_parent_id: nativeParentId === undefined ? manager.getLeafId() : nativeParentId});
  const selected = nativeTools(p.tools, p.cwd, invoke, identity, () => !finalDelivery, p.serial_tools, agentDir, () => {nativeIncomplete = true; session?.agent.abort();}, persistence, privacy.enabled ? privacy.contains : undefined,
    record => {if (!terminalToolRecord || terminalToolRecord.status !== "completed") terminalToolRecord = record;});
  const extra = s.extra_completion_params || {};
  const searchMode = subscription ? (extra.web_search || "auto") : "off";
  const loader = new DefaultResourceLoader({cwd: p.cwd, agentDir, settingsManager: settings,
    noExtensions: true, noSkills: true, noPromptTemplates: true, noThemes: true, noContextFiles: true,
    // Register only the preflight catalogue: preserve AgentLoom precedence and
    // metadata without discovering ambient Pi skills or parsing manifests twice.
    skillsOverride: () => ({diagnostics: [], skills: (p.skills ?? []).map((skill: Obj) => ({
      name: skill.name, description: skill.description, filePath: skill.location,
      baseDir: dirname(skill.location), disableModelInvocation: false,
      sourceInfo: {path: skill.location, source: "agentloom", scope: "temporary", origin: "top-level"},
    }))}),
    systemPrompt: subscription && searchMode !== "off" ?
      `${p.instructions}\n\nNative web search is available. Use it for current information and cite the sources you use.` :
      p.tools.length ? p.instructions :
      `${p.instructions}\n\nNo tools are available in this run. Do not call or simulate tools. If the task needs unavailable information, explain the limitation.`,
    extensionFactories: [selected.extension]});
  await loader.reload();
  const {session: created} = await createAgentSession({cwd: p.cwd, agentDir, modelRuntime: runtime,
    model, thinkingLevel: extra.reasoning_effort, tools: selected.tools.map(tool => tool.name),
    noTools: "all", customTools: selected.tools,
    resourceLoader: loader, settingsManager: settings, sessionManager: manager});
  enableInstructionOnlyTurns(created);
  const finishTurn = created.agent.finishTurn;
  const prepareRequest = created.agent.prepareRequest;
  created.agent.prepareRequest = async (context, signal) => {
    // Conversational requests only: compaction has its own native model budget.
    // This also covers SDK retry/continuation paths that skip finishTurn's end.
    if (completedSteps >= stepLimit) {
      stepBudgetExhausted = true;
      throw new Error("PI runtime_options.max_steps exhausted before task completion");
    }
    return (await prepareRequest?.(context, signal)) || undefined;
  };
  created.agent.finishTurn = async (context, signal) => {
    const decision = await finishTurn?.(context, signal);
    // Settle the whole batch, including mixed/duplicate calls, before ending.
    // Do not abort a successfully committed tool or request a final model turn.
    if (terminalToolRecord) return {action: "end" as const};
    // A natural final answer (including one on the last step) is still success.
    // Preserve SDK error/length recovery and only end work that needs a next turn.
    if (decision?.action === "end" ||
        ["error", "aborted", "length"].includes(context.message.stopReason)) return decision || undefined;
    if (completedSteps >= stepLimit && (decision?.action === "continue" ||
        context.message.content.some(block => block.type === "toolCall") ||
        created.agent.hasQueuedMessages())) {
      stepBudgetExhausted = true;
      return {action: "end" as const};
    }
    return decision || undefined;
  };
  await created.bindExtensions({onError: () => created.agent.abort()});
  configureModel(created, s, p.model.request_headers, async () => {
    await persistence!.save();
    const requestIdentity = identity(`model:${randomUUID()}`);
    const permit = await invoke({method: "model_prepare", identity: requestIdentity});
    if (!isDeepStrictEqual(permit.identity, requestIdentity)) throw new Error("Invalid model permission identity");
    if (typeof permit.trace_enabled !== "boolean") throw new Error("Invalid model trace permission");
    finalDelivery = permit.state === "final";
    return {state: permit.state, agent_context: permit.agent_context, identity: requestIdentity,
      trace_enabled: permit.trace_enabled};
  }, agentDir, invoke, {codex, chatgpt},
  (identity, attempt, result) => reportSearch?.(identity, attempt, result),
  (identity, attempt, tier) => reportTier?.(identity, attempt, tier), privacy.contains);
  const nativePayload = created.agent.onPayload;
  created.agent.onPayload = async (payload, model) => {
    const result = {...(await nativePayload?.(payload, model) ?? payload) as Obj};
    const extra = s.extra_completion_params || {};
    const projected = result;
    // Subscription backends expose different native service-tier names.
    if (subscription && extra.service_tier !== undefined)
      projected.service_tier = codex && extra.service_tier === "fast" ? "priority" : extra.service_tier;
    const publicSchemas = new Map(p.tools.map((tool: Obj) => [tool.visible_name, tool.parameters]));
    if (Array.isArray(projected.tools)) projected.tools = projected.tools.map((tool: Obj) => {
      const name = tool.function?.name ?? tool.name;
      const parameters = publicSchemas.get(name);
      if (!parameters) return tool;
      // Pi's native schemas include optional fields. Codex rejects strict
      // function schemas unless every field is required; AgentLoom still
      // validates and authorizes the selected tool arguments before execution.
      const strict = subscription ? false : tool.strict;
      return tool.function
        ? {...tool, strict, function: {...tool.function, parameters}}
        : {...tool, strict, parameters};
    });
    if (finalDelivery || outputCorrection) {
      delete projected.tools;
      delete projected.tool_choice;
      delete projected.parallel_tool_calls;
    }
    if (subscription && searchMode !== "off") {
      projected.tools = [...(projected.tools || []), {type: "web_search"}];
      projected.include = [...new Set([...(projected.include || []), "web_search_call.action.sources"])];
      if (searchMode === "required") projected.tool_choice = {type: "web_search"};
    }
    if (p.output_contract) {
      if (api === "openai-responses" || codex) {
        projected.text = {...(projected.text || {}), format: {
          type: "json_schema", name: p.output_contract.name,
          schema: p.output_contract.schema, strict: true,
        }};
      } else {
        projected.response_format = {type: "json_schema", json_schema: {
          name: p.output_contract.name, schema: p.output_contract.schema,
          strict: true,
        }};
      }
    }
    return projected;
  };
  return created;
}

async function run(frame: Frame, abort: AbortController) {
  terminalToolRecord = undefined;
  const p = frame.payload;
  stepLimit = p.runtime_options.max_steps ?? 80;
  completedSteps = 0;
  stepBudgetExhausted = false;
  outputCorrection = false;
  let seq = 0;
  const event = (kind: string, payload: Obj) => write({version: 2, kind: "event", instance_id: frame.instance_id,
    run_id: frame.run_id, request_id: frame.request_id, sequence: ++seq, event: kind, payload});
  const sources = new Map<string, string>();
  reportSearch = (identity, attempt, result) => {
    for (const citation of result.citations) sources.set(citation.url, citation.title);
    event("model", {phase: "web_search", call_id: identity.call_id, attempt,
      completed_calls: result.calls, citations: result.citations});
  };
  reportTier = (identity, attempt, tier) => event("model", {phase: "provider_tier",
    call_id: identity.call_id, attempt, requested: p.model.settings.extra_completion_params?.service_tier || "default",
    response_tier: tier,
    // The public API documents this as the actual tier. Codex's subscription
    // backend does not expose an authoritative per-request tier in this field.
    effective: p.model.protocol === "openai_chatgpt_responses" ? tier : null});
  const usage = {input_tokens: 0, output_tokens: 0, total_tokens: 0, cached_input_tokens: 0, reasoning_tokens: 0};
  let unavailableTool = false;
  let unavailableToolTurns = 0;
  let outputBudgetExhausted = false;
  let terminalRejections = 0;
  let lastAssistant: AssistantMessage | undefined;
  let unsubscribe: (() => void) | undefined;
  let outputValidator: ValidateFunction | undefined;
  if (p.output_contract) {
    outputValidator = new Ajv2020({
      strict: true,
      strictNumbers: true,
      allErrors: false,
      validateFormats: false,
    }).compile(p.output_contract.schema);
  }
  try {
    if (p.checkpoint && session) throw new Error("Cannot restore into an active Pi session");
    if (!p.continue_session || !session) {
      session?.dispose();
      session = await createSession(p, event);
    }
    httpIdleTimeoutMs = session.settingsManager.getHttpIdleTimeoutMs();
    if (abort.signal.aborted) throw new Error("Interrupted");
    event("run", {phase: "started", resumed: Boolean(p.checkpoint)});
    unsubscribe = session.subscribe(e => {
      if (e.type === "compaction_start") event("checkpoint", {phase: "compaction_started"});
      if (e.type === "compaction_end") event("checkpoint", {phase: "compaction_ended", aborted: e.aborted});
      if (e.type === "auto_retry_start") event("model", {phase: "retry", attempt: e.attempt});
      if (e.type === "message_start" && e.message.role === "assistant") event("model", {phase: "started"});
      if (e.type === "message_end" && e.message.role === "assistant") {
        completedSteps += 1;
        lastAssistant = e.message;
        if (e.message.content.some(block => block.type === "toolCall" && !p.tools.some((tool: Obj) => tool.visible_name === block.name))) {
          unavailableToolTurns += 1;
          if (unavailableToolTurns >= (p.runtime_options.max_stop_attempts || 3)) {
            unavailableTool = true;
            session!.agent.abort();
          }
        }
        const u = e.message.usage;
        usage.input_tokens += u.input + u.cacheRead + u.cacheWrite;
        usage.output_tokens += u.output;
        usage.total_tokens += u.totalTokens;
        usage.cached_input_tokens += u.cacheRead;
        // SDK reasoning is an optional subset of output, never another total.
        usage.reasoning_tokens += u.reasoning ?? 0;
        event("model", {phase: "completed", stop_reason: e.message.stopReason, step: completedSteps});
      }
    });
    const trigger = async (content: string | null, correction = false) => {
      if (correction) {
        await session!.sendCustomMessage({
          customType: "agentloom_output_validation",
          display: false,
          content: content || "",
        }, {triggerTurn: true});
      } else if (content === null) {
        await runInstructionOnlyTurn(session!);
      } else {
        await session!.prompt(content, {expandPromptTemplates: false});
      }
    };
    if (p.checkpoint && !p.record_task) {
      if (restoredPhase !== "complete") await session.sendCustomMessage({
        customType: "agentloom_resume", display: false,
        content: "Resume the interrupted task from the restored conversation and committed tool results. Do not repeat completed work.",
      }, {triggerTurn: true});
    } else await trigger(p.task);
    const finalMessage = () => {
      const projected = session!.messages.at(-1);
      // Native overflow recovery may omit a truncated response even when it
      // cannot compact and retry. Preserve that observed outcome for validation.
      return projected?.role !== "assistant" && lastAssistant?.stopReason === "length"
        ? lastAssistant : projected;
    };
    let last = finalMessage();
    let outputValidationReason = "invalid structured output";
    const correctOutput = async (message: string, disableTools = true): Promise<boolean> => {
      if (completedSteps >= stepLimit) {
        stepBudgetExhausted = true;
        return false;
      }
      if (disableTools) outputCorrection = true;
      terminalRejections += 1;
      if (last?.role === "assistant" && (last.stopReason === "length" ||
          terminalRejections >= (p.runtime_options.max_stop_attempts || 3))) {
        outputBudgetExhausted = true;
        return false;
      }
      await trigger(message, true);
      last = finalMessage();
      return true;
    };
    while (!terminalToolRecord && !stepBudgetExhausted && last?.role === "assistant" && last.stopReason !== "error") {
      if (outputValidator && last.stopReason === "length") {
        outputBudgetExhausted = true;
        outputValidationReason = "model output token limit";
        break;
      }
      const text = last.content.filter((b: Obj) => b.type === "text").map((b: Obj) => b.text).join("");
      const textualTool = textualToolCallName(text);
      if (textualTool) {
        outputValidationReason = "textual tool call was not executed";
        const available = p.tools.map((tool: Obj) => tool.visible_name);
        const availability = available.length ? `Available tools: ${available.join(", ")}.` : "No tools are available.";
        const selected = available.includes(textualTool);
        if (!await correctOutput(
          `Your previous response contained a textual call to ${textualTool}, which was not executed. ` +
          `${selected ? "That tool requires a real structured call." : "That tool is not available in this run."} ${availability} ` +
          "Use only actual structured tool calls for available tools. Otherwise answer with the information you have or explain the limitation.",
          false,
        )) break;
        continue;
      }
      if (!outputValidator) break;
      outputValidationReason = "invalid structured output";
      let parsed: unknown;
      try {
        parsed = JSON.parse(text);
      } catch {
        if (!await correctOutput(
          "Your previous final output was not valid JSON. Return a corrected value matching the required JSON Schema.",
        )) break;
        continue;
      }
      if (!outputValidator(parsed)) {
        const detail = outputValidator.errors?.[0]?.message || "schema validation failed";
        if (!await correctOutput(
          `Your previous final output did not match the required JSON Schema: ${detail}. Return a corrected value.`,
        )) break;
        continue;
      }
      break;
    }
    if (last?.role === "assistant" && last.stopReason === "length") {
      outputBudgetExhausted = true;
      outputValidationReason = "model output token limit";
    }
    if (nativeIncomplete || unavailableTool || abort.signal.aborted ||
        (last?.role === "assistant" && last.stopReason === "aborted")) throw new Error("Interrupted");
    const submitted = terminalSubmission();
    const state = submitted ? (submitted.status === "completed" ? "success" : "failed") :
      stepBudgetExhausted ? "max_steps_error" :
      last?.role !== "assistant" || last.stopReason === "error" ? "failed" :
      outputBudgetExhausted ? "max_steps_error" :
      last.stopReason === "length" ? "max_steps_error" : "success";
    const outputText = last?.role === "assistant" ? last.content.filter((b: Obj) => b.type === "text").map((b: Obj) => b.text).join("") : "";
    const citedText = state === "success" && sources.size && !outputValidator ? outputText + "\n\nSources:\n" +
      [...sources].map(([url, title]) => `- [${title.replace(/[\[\]\r\n]/g, " ")}](<${url}>)`).join("\n") : outputText;
    const output = stepBudgetExhausted ? null : submitted?.status === "completed" ? submitted.output :
      outputValidator && state === "success" ? JSON.parse(outputText) : citedText;
    if (state === "success") await persistence!.save("complete");
    event("usage", usage);
    // Host emits the public terminal event only after its Stop gate.
    response(frame, {method: "run", state, terminal_rejections: terminalRejections,
      output, usage, artifacts: [], checkpoint: persistence?.latest ?? null,
      error: stepBudgetExhausted ? {category: "max_steps", message: "PI runtime_options.max_steps exhausted before task completion", retryable: false} :
        state === "failed" ? (submitted ? {category: "tool", message: submitted.error?.message || "Terminal tool failed", retryable: false}
        : providerError(last?.role === "assistant" ? last.errorMessage : undefined)) :
        outputBudgetExhausted ? {category: "output_validation", message: `Agent exhausted its execution budget after ${outputValidationReason}`, retryable: true} : null});
  } catch (error) {
    const interrupted = abort.signal.aborted;
    const detail = error instanceof Error ? error.message : "";
    const safeDetail = detail.startsWith("Pi Codex ") || detail.startsWith("Pi ChatGPT ") ||
      detail.startsWith("Incompatible Pi native checkpoint")
      ? detail.slice(0, 240) : "";
    response(frame, {method: "run", state: interrupted ? "interrupted" : stepBudgetExhausted ? "max_steps_error" : "failed", terminal_rejections: terminalRejections,
      output: null, usage, artifacts: [], checkpoint: persistence?.latest ?? null,
      error: {category: interrupted ? "interrupted" : stepBudgetExhausted ? "max_steps" : unavailableTool ? "output_validation" : nativeIncomplete ? "tool" : "provider", message: stepBudgetExhausted && !interrupted ? "PI runtime_options.max_steps exhausted before task completion" : unavailableTool ? "Pi model repeatedly requested an unavailable tool" : nativeIncomplete ? "Pi native execution could not be durably completed" : interrupted ? "Pi run interrupted" : safeDetail || "Pi model request failed", retryable: false}});
  } finally {
    rejectCallbacks();
    unsubscribe?.();
    httpIdleTimeoutMs = undefined;
    current = undefined;
    reportSearch = undefined;
    reportTier = undefined;
  }
}

async function accept(frame: Frame) {
  if (frame.kind === "response") {
    const pending = callbacks.get(frame.request_id);
    if (!pending || frame.instance_id !== instance || frame.run_id !== pending.runId ||
        (frame.payload && frame.payload.method !== pending.method)) throw new Error();
    callbacks.delete(frame.request_id);
    if ((frame as any).error) pending.reject(new Error("AgentLoom callback failed"));
    else pending.resolve(frame.payload);
    return;
  }
  if (frame.version !== 2 || frame.kind !== "request" || !frame.request_id?.startsWith("host:") ||
      !frame.instance_id || seen.has(frame.request_id)) throw new Error();
  if (instance && instance !== frame.instance_id) {
    // A pooled process may switch logical Agents only between complete Runs.
    // Continuations and outstanding callbacks retain their original identity.
    if (current || callbacks.size || frame.payload?.method !== "run" || frame.payload.continue_session !== false)
      throw new Error();
    instance = frame.instance_id;
  }
  if (closing) throw new Error();
  seen.add(frame.request_id);
  const p = frame.payload;
  if (p.method === "handshake") {
    if (instance || p.protocol_version !== 2 || p.bridge_version !== 1 || p.native_tool_contract !== 1) throw new Error();
    instance = frame.instance_id;
    const [major, minor] = process.versions.node.split(".").map(Number);
    if (major < 22 || (major === 22 && minor < 19)) throw new Error();
    response(frame, {method: "handshake", runtime_id: "pi", protocol_version: 2, bridge_version: 1, sdk_version: sdkVersion,
      node_version: process.versions.node, native_tool_contract: 1, capabilities});
    return;
  }
  if (!instance) throw new Error();
  if (p.method === "run") {
    if (current || !frame.run_id || !Array.isArray(p.tools)) throw new Error();
    current = {frame, abort: new AbortController()};
    void run(frame, current.abort);
  } else if (p.method === "cancel") {
    const target = current?.frame;
    const accepted = target?.request_id === p.target_request_id && target?.run_id === frame.run_id;
    if (accepted) {current!.abort.abort(); rejectCallbacks(); session?.abortCompaction(); void session?.abort();}
    response(frame, {method: "cancel", accepted});
  } else if (p.method === "snapshot") {
    response(frame, {method: "snapshot", checkpoint: persistence?.latest ?? null});
  } else if (p.method === "close") {
    closing = true;
    current?.abort.abort();
    rejectCallbacks();
    session?.abortCompaction();
    await session?.abort();
    session?.dispose();
    response(frame, {method: "close", accepted: true});
    process.stdout.write("", () => process.exit(0));
  } else failure(frame, "unsupported_capability", "Unsupported Pi method");
}

const input = createInterface({input: process.stdin, crlfDelay: Infinity});
input.on("line", line => {
  try {
    if (Buffer.byteLength(line) > 8 * 1024 * 1024) throw new Error();
    void accept(decode(line) as Frame).catch(() => process.exit(2));
  } catch {process.exit(2);}
});
input.on("close", () => {current?.abort.abort(); session?.abortCompaction(); void session?.abort().finally(() => process.exit(0)); if (!session) process.exit(0);});
