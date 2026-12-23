/** AgentLoom permissions, output-cap intent and evidence around the native SDK stream. */
import { writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import { createHash, randomUUID } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import * as zlib from "node:zlib";
import { createAssistantMessageEventStream, type AssistantMessage, type Model, type Api } from "@earendil-works/pi-ai";
import type { AgentSession } from "@earendil-works/pi-coding-agent";
import { decodeJson, DuplicateJsonKeyError } from "./protocol.js";

type Obj = Record<string, any>;

const MAX_MODEL_CAPTURE_BYTES = 32 * 1024 * 1024;
export type SearchEvidence = {calls: {id: string; status: "completed"; action: Obj | null;
  action_url_sha256?: string}[];
  citations: {url: string; title: string}[]; serviceTier?: string};
async function readBounded(body: ReadableStream<Uint8Array> | null): Promise<Buffer> {
  if (!body) return Buffer.alloc(0);
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  while (true) {
    const {value, done} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_MODEL_CAPTURE_BYTES) {
      void reader.cancel().catch(() => {});
      throw new Error("Pi Model HTTP capture exceeds the 32 MiB limit");
    }
    chunks.push(value);
  }
  return Buffer.concat(chunks, size);
}

function searchEvidence(events: readonly unknown[]): SearchEvidence {
  const calls = new Map<string, SearchEvidence["calls"][number]>();
  const citations = new Map<string, string>();
  let serviceTier: string | undefined;
  const inspect = (value: unknown): void => {
    if (!value || typeof value !== "object") return;
    if (Array.isArray(value)) {for (const part of value) inspect(part); return;}
    const item = value as Obj;
    if (item.type === "web_search_call" && item.status === "completed") {
      const id = typeof item.id === "string" ? item.id : `search-${calls.size + 1}`;
      const action = item.action && typeof item.action === "object" && !Array.isArray(item.action)
        ? item.action as Obj : null;
      calls.set(id, {id, status: "completed", action,
        ...(typeof action?.url === "string" ? {action_url_sha256:
          createHash("sha256").update(action.url).digest("hex")} : {})});
    }
    if (item.type === "url_citation" && typeof item.url === "string") {
      try {
        const url = new URL(item.url);
        if (url.protocol === "https:" || url.protocol === "http:")
          citations.set(url.href, typeof item.title === "string" && item.title.trim()
            ? item.title.trim().replace(/[\r\n]/g, " ") : url.hostname);
      } catch { /* Ignore invalid provider citations. */ }
    }
    for (const part of Object.values(item)) inspect(part);
  };
  for (const event of events) {
    const value = event as Obj;
    if (value.type === "response.output_item.done") inspect(value.item);
    else if (["response.completed", "response.incomplete", "response.failed"].includes(value.type)) {
      inspect(value.response?.output);
      if (typeof value.response?.service_tier === "string") serviceTier = value.response.service_tier;
    } else if (value.type === "response.output_text.annotation.added") inspect(value.annotation);
  }
  return {calls: [...calls.values()], citations: [...citations].map(([url, title]) => ({url, title})),
    ...(serviceTier ? {serviceTier} : {})};
}

function failedStream(model: Model<Api>, interrupted: boolean, reason?: string, usage?: AssistantMessage["usage"]) {
  const stream = createAssistantMessageEventStream();
  const message: AssistantMessage = {role: "assistant", content: [], api: model.api, provider: model.provider,
    model: model.id, timestamp: Date.now(), stopReason: interrupted ? "aborted" : "error",
    errorMessage: interrupted ? "Pi model request interrupted" : reason || "Pi model request failed",
    usage: usage ?? {input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
      cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0}}};
  stream.push({type: "error", reason: message.stopReason as "error" | "aborted", error: message});
  stream.end(message);
  return stream;
}

function safeUsage(usage: AssistantMessage["usage"]): AssistantMessage["usage"] {
  const number = (value: unknown) => typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : 0;
  return {input: number(usage.input), output: number(usage.output), cacheRead: number(usage.cacheRead),
    cacheWrite: number(usage.cacheWrite), totalTokens: number(usage.totalTokens),
    ...(typeof usage.reasoning === "number" ? {reasoning: number(usage.reasoning)} : {}),
    cost: {input: number(usage.cost.input), output: number(usage.cost.output),
      cacheRead: number(usage.cost.cacheRead), cacheWrite: number(usage.cost.cacheWrite), total: number(usage.cost.total)}};
}

export function configureModel(session: AgentSession, settings: Obj, headers: Obj,
    prepare: () => Promise<{state: "work" | "final" | "denied"; agent_context: string[];
      identity: Obj; trace_enabled?: boolean}>,
    agentDir: string, invoke: (payload: Obj) => Promise<Obj>,
    provider: {codex: boolean; chatgpt: boolean} = {codex: false, chatgpt: false},
    reportSearch?: (identity: Obj, attempt: number, evidence: SearchEvidence) => void,
    reportTier?: (identity: Obj, attempt: number, tier: string) => void,
    containsPrivate: (value: unknown) => boolean = () => false) {
  const {codex, chatgpt} = provider;
  const subscription = codex || chatgpt;
  const nativeStream = session.agent.streamFunction;
  const capture = async (identity: Obj, attempt: number, phase: "request" | "response", value: unknown,
      boundary?: "openai_http_request") => {
    const captureId = randomUUID().replaceAll("-", "");
    let inspectedBytes = 0;
    const serialized = JSON.stringify(value, (key, item) => {
      inspectedBytes += Buffer.byteLength(key);
      if (typeof item === "string") inspectedBytes += Buffer.byteLength(item);
      if (inspectedBytes > MAX_MODEL_CAPTURE_BYTES)
        throw new Error("Pi Model trace exceeds the 32 MiB capture limit");
      return item;
    });
    if (serialized === undefined || Buffer.byteLength(serialized) > MAX_MODEL_CAPTURE_BYTES)
      throw new Error("Pi Model trace exceeds the 32 MiB capture limit");
    await writeFile(resolve(agentDir, `model-${captureId}.json`), serialized, {mode: 0o600, flag: "wx"});
    const receipt = await invoke({method: "model_trace", identity, attempt, phase, ...(boundary ? {boundary} : {}),
      capture_id: captureId, sha256: createHash("sha256").update(serialized).digest("hex")});
    if (receipt.method !== "model_trace" || !receipt.accepted || receipt.phase !== phase || receipt.attempt !== attempt)
      throw new Error("Invalid Pi Model trace acknowledgement");
  };
  session.agent.streamFunction = async (model, context, options) => {
    let requestCaptured = false;
    let responseAttempted = false;
    let identity: Obj | undefined;
    const attempt = session.retryAttempt;
    try {
      const permit = await prepare();
      identity = permit.identity;
      const traceEnabled = permit.trace_enabled !== false;
      if (permit.state === "denied") return failedStream(model, false);
      const selectedContext = {...context,
        messages: permit.agent_context.length ? [...context.messages,
          {role: "user" as const, content: permit.agent_context.join("\n"), timestamp: Date.now()}] : context.messages};
      const events: unknown[] = [];
      // Pi now resolves summary limits inside the provider, after streamFunction.
      // An omitted maxTokens during compaction must stay under SDK control.
      const nativeBudget = session.isCompacting || options?.maxTokens != null;
      const effectiveCap = nativeBudget ? options?.maxTokens : settings.max_output_tokens;
      const budgetSource = nativeBudget ? "native_internal_budget" : settings.output_cap_source || "omitted";
      const budget = {effective_cap: effectiveCap ?? null, wire_cap: effectiveCap ?? null,
        source: budgetSource, input_token_reserve: settings.input_token_reserve ?? null,
        input_reserve_source: settings.input_reserve_source ?? null};
      let rawReason: string | undefined;
      let argumentError: string | undefined;
      const checkArguments = (value: unknown) => {
        if (argumentError || typeof value !== "string") return;
        try {decodeJson(value);} catch (error) {
          if (error instanceof DuplicateJsonKeyError)
            argumentError = containsPrivate(error.message) ? "Duplicate JSON key in tool arguments" : error.message;
        }
      };
      const checkToolItem = (item: Obj | undefined) => {
        if (item?.type === "function_call") checkArguments(item.arguments);
      };
      const {reasoning_effort: reasoningEffort, reasoning_summary: reasoningSummary,
        web_search: _search, service_tier: _tier,
        extra_body: extraBody, ...samplingParams} = settings.extra_completion_params || {};
      // Responses-compatible providers can reject the SDK's default summary field.
      const reasoningParams = model.api === "openai-responses" && reasoningSummary === false
          && reasoningEffort !== undefined ? {reasoning: {effort: reasoningEffort}} : {};
      const fetch = options?.fetch ?? globalThis.fetch;
      const stream = await nativeStream(model, selectedContext, {...options,
        temperature: subscription ? undefined : settings.temperature,
        ...(effectiveCap != null ? {maxTokens: effectiveCap} : {}), headers,
        cacheRetention: settings.context_cache ? "short" : "none",
        samplingParams: {...samplingParams, ...reasoningParams, ...extraBody},
        fetch: async (input, init) => {
          const request = new Request(input, init);
          const baseUrl = codex ? "https://chatgpt.com/backend-api" : settings.base_url || "https://api.openai.com/v1";
          if (traceEnabled && request.url.startsWith(baseUrl.replace(/\/$/, "") + "/") &&
              /\/(?:chat\/completions|responses)$/.test(new URL(request.url).pathname)) {
            let encoded = await readBounded(request.clone().body);
            if (request.headers.get("content-encoding") === "zstd") encoded = zlib.zstdDecompressSync(encoded);
            const safeHeaders = Object.fromEntries([...request.headers].filter(([name]) =>
              !["authorization", "cookie", "set-cookie", "chatgpt-account-id", "proxy-authorization"]
                .includes(name.toLowerCase())));
            await capture(permit.identity, attempt, "request", {method: request.method,
              url: request.url, headers: safeHeaders, body: JSON.parse(encoded.toString("utf8")), output_budget: budget},
              "openai_http_request");
          }
          return fetch(input, init);
        },
        onPayload: async (payload, selectedModel) => {
          const outgoing = {...(await options?.onPayload?.(payload, selectedModel) ?? payload) as Obj};
          const capField = model.api === "openai-completions"
            ? ("max_completion_tokens" in outgoing ? "max_completion_tokens" : "max_tokens") : "max_output_tokens";
          if (nativeBudget) {
            budget.effective_cap = budget.wire_cap = outgoing[capField] ?? null;
          } else {
            // Reapply the profile's explicit cap or omission after SDK defaults and clamps.
            for (const alias of ["max_tokens", "max_completion_tokens", "max_output_tokens"]) delete outgoing[alias];
            if (effectiveCap != null) outgoing[capField] = effectiveCap;
          }
          if (traceEnabled) {
            await capture(permit.identity, attempt, "request", outgoing);
            requestCaptured = true;
          }
          return outgoing;
        },
        onProviderStreamEvent: async (data, selectedModel) => {
          const raw = data as Obj;
          if (raw.type === "response.function_call_arguments.done") checkArguments(raw.arguments);
          else if (raw.type === "response.output_item.done") checkToolItem(raw.item);
          else if (["response.completed", "response.incomplete", "response.failed"].includes(raw.type))
            for (const item of raw.response?.output || []) checkToolItem(item);
          const reason = raw.response?.incomplete_details?.reason ?? raw.choices?.[0]?.finish_reason;
          if (typeof reason === "string") rawReason = reason;
          if (subscription && ["response.output_item.done", "response.completed",
              "response.incomplete", "response.failed", "response.output_text.annotation.added"]
              .includes((data as Obj).type)) events.push(data);
          if (!containsPrivate(data)) await options?.onProviderStreamEvent?.(data, selectedModel);
        },
      });
      const message = await stream.result();
      // The SDK has decoded tool arguments, but its stream has not reached the
      // Agent yet. Reject duplicate raw JSON keys before any tool can execute.
      if (argumentError) {
        const rejected = failedStream(model, false, argumentError, safeUsage(message.usage));
        if (requestCaptured) {
          responseAttempted = true;
          await capture(permit.identity, attempt, "response", await rejected.result());
        }
        return rejected;
      }
      const evidence = subscription ? searchEvidence(events) : undefined;
      // This wrapper has not returned its stream to the SDK yet. Reject before
      // model traces, tools, search evidence and native session persistence.
      const generated = Object.entries(message).filter(([key, value]) => !(
        (key === "model" && value === model.id) || (key === "responseModel" && value === model.id) ||
        (key === "provider" && value === model.provider) || (key === "api" && value === model.api) ||
        (key === "role" && value === "assistant") || (key === "stopReason" &&
          ["stop", "length", "toolUse", "error", "aborted"].includes(value))
      )).map(([key, value]) => key === "content"
        ? message.content.map(block => Object.entries(block).filter(([field]) => field !== "type").map(([, part]) => part))
        : key === "usage" ? Object.values(message.usage).map(part =>
          part && typeof part === "object" ? Object.values(part) : part) : value);
      if (containsPrivate([generated, evidence])) {
        const rejected = failedStream(model, false, "Model response contained a bound credential", safeUsage(message.usage));
        if (requestCaptured) {
          responseAttempted = true;
          await capture(permit.identity, attempt, "response", await rejected.result());
        }
        return rejected;
      }
      const normalized = message as AssistantMessage & Obj;
      if (["length", "max_output_tokens"].includes(rawReason || "") || message.stopReason === "length") {
        normalized.stopReason = "length";
        delete normalized.errorMessage;
        normalized.provider_finish_reason = rawReason || "length";
      }
      normalized.output_budget = budget;
      if (evidence) {
        if (settings.extra_completion_params?.web_search !== "off")
          reportSearch?.(permit.identity, attempt, evidence);
        if (evidence.serviceTier) reportTier?.(permit.identity, attempt, evidence.serviceTier);
      }
      if (requestCaptured) {
        responseAttempted = true;
        await capture(permit.identity, attempt, "response", evidence
          ? {...message, ...(settings.extra_completion_params?.web_search !== "off" ? {native_search: {
            calls: evidence.calls, citations: evidence.citations}} : {}),
            ...(evidence.serviceTier ? {native_service_tier: evidence.serviceTier} : {})}
          : message);
      }
      const toolCalls = ["error", "aborted"].includes(message.stopReason) ? []
        : message.content.filter(part => part.type === "toolCall")
          .map(part => ({id: part.id, name: part.name}));
      const receipt = await invoke({method: "model_response", identity: permit.identity,
        attempt, tool_calls: toolCalls});
      if (receipt.method !== "model_response" || !receipt.accepted || receipt.attempt !== attempt
          || !isDeepStrictEqual(receipt.identity, permit.identity))
        throw new Error("Invalid Pi Model response acknowledgement");
      return stream;
    } catch (error) {
      if (requestCaptured && !responseAttempted && identity) {
        await capture(identity, attempt, "response", {
          stopReason: options?.signal?.aborted ? "aborted" : "error",
          errorMessage: error instanceof Error && !containsPrivate(error.message)
            ? error.message : "Pi model transport failed",
        });
      }
      // SDK stream contract for an adapter/receipt failure, never a retry policy.
      return failedStream(model, options?.signal?.aborted ?? false);
    }
  };
}
