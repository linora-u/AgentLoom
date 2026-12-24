"""Required, Task-scoped execution evidence and its Python inspection API."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import threading
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from agentloom.execution.context import RuntimeContext
from agentloom.execution.storage import SecureDirectory
from agentloom.execution.tool_protocol import ToolCallRecord
from agentloom.execution.trace import capture_explicit_execution_context
from agentloom.execution.trace_export import (
    AsyncTraceExport,
    TraceExporter,
    record_export_diagnostic,
)
from agentloom.self_learning.redaction import redact_value

_CURRENT_RECORDER: ContextVar[TraceRecorder | None] = ContextVar(
    "agentloom_trace_recorder", default=None
)
_UNSET = object()
_TRACE_REF_RE = re.compile(r"^(?:payload_[0-9a-f]{32}|ctx_[0-9a-f]{32})$")
_CONTEXT_REF_RE = re.compile(r"\[ContextRef (ctx_[0-9a-f]{32})\b")
_RUN_DIR_RE = re.compile(r"^run_[A-Za-z0-9_-]+$")
_VERIFY_CHUNK_BYTES = 1024 * 1024
_COMPRESS_PAYLOAD_THRESHOLD = 4096
MAX_DURABLE_CONTEXT_PAGE_BYTES = 65536


def _utf8_chunks(pieces: Iterable[str]) -> Iterator[bytes]:
    """Bound the temporary encoded buffer even for one huge JSON string."""

    for piece in pieces:
        for start in range(0, len(piece), 65536):
            yield piece[start:start + 65536].encode("utf-8")


class TraceStorageError(RuntimeError):
    """Required local evidence could not be written or verified."""


class RunWithTrace(Protocol):
    run_id: str
    trace_dir: Path | None


class TraceRecorder:
    """Persist one Run's facts in its logical Task's immutable content store."""

    def __init__(self, context: RuntimeContext, *, exporter: TraceExporter | None = None) -> None:
        self.context = context
        self.storage = SecureDirectory(context.prepare_trace())
        self._lock = threading.RLock()
        self._run_steps: dict[tuple[str, int, int], int] = {}
        self._agent_segments: dict[str, int] = {}
        self._model_steps: dict[str, int | None] = {}
        self._model_input_limits: dict[str, int] = {}
        self._next_run_step = 1
        self._presenter: Any | None = None
        self._export: AsyncTraceExport | None = None
        if exporter is not None:
            self.attach_exporter(exporter)

    def attach_exporter(self, exporter: TraceExporter) -> None:
        """Optionally deliver copies after the recorder commits each event."""
        if self._export is not None:
            raise ValueError("A Trace exporter is already attached to this Run")
        try:
            self._export = AsyncTraceExport(exporter, self.storage)
        except Exception as exc:
            record_export_diagnostic(self.storage, "start_failed", None, str(exc))

    def attach_presenter(self, presenter: Any) -> None:
        """Attach the run's human-readable projection after its logger exists."""

        self._presenter = presenter

    @property
    def has_presenter(self) -> bool:
        return self._presenter is not None

    def close(self) -> None:
        if self._export is not None:
            self._export.close()
        self.storage.close()

    def _payload(
        self, value: Any, *, content_type: str, prefix: str = "payload",
        metadata: dict[str, Any] | None = None,
        redacted: bool = False,
    ) -> str:
        safe = value if redacted else redact_value(value)
        if content_type == "application/json":
            pieces = json.JSONEncoder(
                ensure_ascii=False, separators=(",", ":"), default=str
            ).iterencode(safe)
        else:
            pieces = iter((str(safe),))
        byte_pieces = iter(_utf8_chunks(pieces))
        prefix_buffer = bytearray()
        exhausted = False
        while len(prefix_buffer) <= _COMPRESS_PAYLOAD_THRESHOLD:
            try:
                prefix_buffer.extend(next(byte_pieces))
            except StopIteration:
                exhausted = True
                break
        if exhausted:
            data = bytes(prefix_buffer)
            digest, size = self.storage.write_content_addressed(
                "payloads", iter((data,))
            )
            reference = f"{prefix}_{uuid4().hex}"
            self.storage.atomic_write_json(
                f"refs/{reference}.json",
                {
                    "sha256": digest,
                    "size": size,
                    "content_type": content_type,
                    "chunk_size": _VERIFY_CHUNK_BYTES,
                    "chunk_sha256": [
                        hashlib.sha256(data[start:start + _VERIFY_CHUNK_BYTES]).hexdigest()
                        for start in range(0, len(data), _VERIFY_CHUNK_BYTES)
                    ],
                    **(metadata or {}),
                },
            )
            return reference
        logical_checksum = hashlib.sha256()
        logical_size = 0
        compressed_chunks: list[dict[str, Any]] = []

        def encoded_chunks() -> Iterator[bytes]:
            nonlocal logical_size
            raw = bytearray()
            storage_offset = 0
            for piece in itertools.chain((bytes(prefix_buffer),), byte_pieces):
                cursor = 0
                while cursor < len(piece):
                    take = min(len(piece) - cursor, _VERIFY_CHUNK_BYTES - len(raw))
                    raw.extend(piece[cursor:cursor + take])
                    cursor += take
                    if len(raw) == _VERIFY_CHUNK_BYTES:
                        data = bytes(raw)
                        compressed = zlib.compress(data)
                        logical_checksum.update(data)
                        compressed_chunks.append({
                            "raw_offset": logical_size,
                            "raw_size": len(data),
                            "raw_sha256": hashlib.sha256(data).hexdigest(),
                            "storage_offset": storage_offset,
                            "storage_size": len(compressed),
                            "storage_sha256": hashlib.sha256(compressed).hexdigest(),
                        })
                        logical_size += len(data)
                        storage_offset += len(compressed)
                        raw.clear()
                        yield compressed
            if raw or not compressed_chunks:
                data = bytes(raw)
                compressed = zlib.compress(data)
                logical_checksum.update(data)
                compressed_chunks.append({
                    "raw_offset": logical_size,
                    "raw_size": len(data),
                    "raw_sha256": hashlib.sha256(data).hexdigest(),
                    "storage_offset": storage_offset,
                    "storage_size": len(compressed),
                    "storage_sha256": hashlib.sha256(compressed).hexdigest(),
                })
                logical_size += len(data)
                yield compressed

        storage_digest, storage_size = self.storage.write_content_addressed(
            "payloads", encoded_chunks()
        )
        digest = logical_checksum.hexdigest()
        reference = f"{prefix}_{uuid4().hex}"
        self.storage.atomic_write_json(
            f"refs/{reference}.json",
            {"sha256": digest, "size": logical_size, "content_type": content_type,
             "encoding": "zlib-chunks-v1",
             "storage_sha256": storage_digest, "storage_size": storage_size,
             "chunk_size": _VERIFY_CHUNK_BYTES,
             "chunk_sha256": [chunk["raw_sha256"] for chunk in compressed_chunks],
             "compressed_chunks": compressed_chunks,
             **(metadata or {})},
        )
        return reference

    def context_page_byte_limit(self) -> int:
        """Reserve model input space while keeping durable retrieval bounded."""

        execution = capture_explicit_execution_context()
        with self._lock:
            input_limit = self._model_input_limits.get(execution.local_run_id or "")
        if input_limit is None:
            return MAX_DURABLE_CONTEXT_PAGE_BYTES
        # One byte can cost one token; leave at least half the input budget and
        # enough room for the page header and surrounding conversation.
        return max(4, min(MAX_DURABLE_CONTEXT_PAGE_BYTES, input_limit // 2 - 256))

    def project_tool_result(self, text: str, *, tool_name: str, source: str, call_id: str) -> str:
        """Make a durable, bounded Model projection for a large text result."""

        from agentloom.execution.context_engine.runtime import get_active_context_engine

        safe_text = str(redact_value(text))
        if tool_name == "loom_retrieve_context":
            return safe_text
        engine = get_active_context_engine()
        threshold = min(engine.config.min_chars if engine is not None else 32768, 131072)
        preview_limit = min(engine.config.preview_max_chars if engine is not None else 2048, 16384)
        execution = capture_explicit_execution_context()
        with self._lock:
            input_limit = self._model_input_limits.get(execution.local_run_id or "")
        if input_limit is not None:
            # Reserve most of the input window for instructions and prior turns.
            threshold = min(threshold, max(1, input_limit // 4))
        size = sum(len(chunk) for chunk in _utf8_chunks(iter((safe_text,))))
        if size < threshold:
            return safe_text
        try:
            reference = self._payload(
                safe_text, content_type="text/plain", prefix="ctx", redacted=True,
                metadata={
                    "tool_name": tool_name, "source": source, "call_id": call_id,
                    "agent_path": execution.runtime_agent_path,
                    "producing_run_id": self.context.run_id,
                },
            )
        except Exception as exc:
            raise TraceStorageError(f"Could not persist large Tool result for {call_id}: {exc}") from exc
        heading = (
            f"[ContextRef {reference} source={tool_name} size_bytes={size}]\n"
            f'Use loom_retrieve_context(ref="{reference}") to read up to '
            f'{self.context_page_byte_limit()} bytes. '
            "If next_offset is not none, pass offset=next_offset to read the next page.\n\n"
        )
        preview = safe_text[:max(1, preview_limit)]
        if input_limit is not None:
            budget = max(1, input_limit // 4)
            if len(heading.encode("utf-8")) > budget:
                heading = f"[ContextRef {reference} size_bytes={size}]\n"
            if len(heading.encode("utf-8")) > budget:
                raise TraceStorageError("Model input budget is too small for a Tool result reference")
            preview_budget = budget - len(heading.encode("utf-8"))
            preview = preview.encode("utf-8")[:preview_budget].decode("utf-8", errors="ignore")
        return heading + preview

    def _append(self, event: dict[str, Any]) -> None:
        with self._lock:
            with self.storage.advisory_file_lock("sequence.lock", create=True):
                try:
                    current = json.loads(self.storage.read_bytes("sequence.json"))
                    sequence = int(current["last"]) + 1
                except FileNotFoundError:
                    sequence = 1
                self.storage.atomic_write_json("sequence.json", {"last": sequence})
                event["sequence"] = sequence
                event["event_id"] = f"{self.context.run_id}:{sequence}"
                event["schema_version"] = 1
                event["recorded_at"] = datetime.now(UTC).isoformat()
                event["run_id"] = self.context.run_id
                event["task_id"] = self.context.task_id
                event["application_id"] = self.context.application_id
                self.storage.atomic_write_json(
                    f"events/{self.context.run_id}/{sequence:012d}.json", event
                )
            if self._presenter is not None:
                self._presenter.consume(event)
            if self._export is not None:
                try:
                    self._export.enqueue(event)
                except Exception as exc:
                    record_export_diagnostic(self.storage, "enqueue_failed", event.get("event_id"), str(exc))

    def _run_step_number(
        self, agent_id: str | None, agent_step_number: int | None, *, create: bool = False,
    ) -> int | None:
        if not agent_id or not isinstance(agent_step_number, int) or agent_step_number < 1:
            return None
        with self._lock:
            key = (agent_id, self._agent_segments.get(agent_id, 0), agent_step_number)
            if key not in self._run_steps and create:
                self._run_steps[key] = self._next_run_step
                self._next_run_step += 1
            return self._run_steps.get(key)

    def record_agent_start(self, *, task: str | None, agent_name: str, runtime: str,
                           input_token_limit: int | None = None) -> None:
        """Mark one Agent invocation before its runtime starts its first turn."""

        execution = capture_explicit_execution_context()
        agent_id = execution.local_run_id
        if agent_id is not None:
            with self._lock:
                self._agent_segments[agent_id] = self._agent_segments.get(agent_id, 0) + 1
        if isinstance(input_token_limit, int) and not isinstance(input_token_limit, bool) and input_token_limit > 0:
            with self._lock:
                self._model_input_limits[agent_id or ""] = input_token_limit
        try:
            task_ref = self._payload(task or "", content_type="text/plain")
            self._append({
                "kind": "agent_start",
                "agent_id": agent_id,
                "parent_agent_id": execution.hook_run.parent.local_run_id
                if execution.hook_run is not None and execution.hook_run.parent is not None else None,
                "agent_name": agent_name,
                "runtime": runtime,
                "task_ref": task_ref,
            })
        except Exception as exc:
            raise TraceStorageError(f"Could not persist Agent start trace: {exc}") from exc

    def record_agent_end(self, *, state: str, error: BaseException | None = None) -> None:
        execution = capture_explicit_execution_context()
        agent_step = execution.hook_run.step_number if execution.hook_run is not None else None
        try:
            self._append({
                "kind": "agent_end",
                "agent_id": execution.local_run_id,
                "step_number": agent_step,
                "run_step_number": self._run_step_number(execution.local_run_id, agent_step),
                "state": state,
                "error": str(redact_value(str(error))) if error is not None else None,
            })
        except Exception as exc:
            raise TraceStorageError(f"Could not persist Agent end trace: {exc}") from exc

    def record_final_answer(self, output: Any) -> None:
        """Record the accepted Application result after Run finalization."""

        try:
            rendered = output if isinstance(output, str) else json.dumps(
                redact_value(output), ensure_ascii=False, indent=2, default=str
            )
            answer_ref = self._payload(rendered, content_type="text/plain")
            self._append({"kind": "final_answer", "answer_ref": answer_ref})
        except Exception as exc:
            raise TraceStorageError(f"Could not persist final answer trace: {exc}") from exc

    def record_task_item_end(
        self, *, item_index: int, item_count: int, output: Any,
        commit_id: str | None = None, answer_present: bool = True,
    ) -> None:
        """Keep each configured user turn's actual result, including null."""

        execution = capture_explicit_execution_context()
        try:
            output_ref = self._payload(output, content_type="application/json")
            answer_ref = None
            if answer_present:
                rendered = output if isinstance(output, str) else json.dumps(
                    redact_value(output), ensure_ascii=False, indent=2, default=str
                )
                answer_ref = self._payload(rendered, content_type="text/plain")
            self._append({
                "kind": "task_item_end",
                "agent_id": execution.local_run_id,
                "root_agent": execution.hook_run is not None and execution.hook_run.parent is None,
                "item_index": item_index,
                "item_count": item_count,
                "state": "committed" if commit_id is not None else "observed",
                "commit_id": commit_id,
                "output_ref": output_ref,
                "answer_ref": answer_ref,
            })
        except Exception as exc:
            raise TraceStorageError(f"Could not persist task item result: {exc}") from exc

    def has_task_item_commit(self, commit_id: str) -> bool:
        """Find a prior Run's committed item before reconciling a resume gap."""

        events_dir = self.storage.path / "events"
        if not events_dir.is_dir():
            return False
        try:
            for run_dir in sorted(events_dir.iterdir()):
                if not run_dir.is_dir() or not _RUN_DIR_RE.fullmatch(run_dir.name):
                    continue
                for event_path in sorted(run_dir.glob("*.json")):
                    event = json.loads(self.storage.read_bytes(
                        f"events/{run_dir.name}/{event_path.name}"
                    ))
                    if event.get("kind") == "task_item_end" and event.get("commit_id") == commit_id:
                        return True
        except Exception as exc:
            raise TraceStorageError(f"Could not inspect committed task item trace: {exc}") from exc
        return False

    def record_tool(self, record: ToolCallRecord, *, original_output: Any = _UNSET) -> None:
        execution = capture_explicit_execution_context()
        agent_step = execution.hook_run.step_number if execution.hook_run is not None else None
        try:
            input_ref = self._payload(record.input, content_type="application/json")
            output_ref = (
                self._payload(
                    record.output if original_output is _UNSET else original_output,
                    content_type="application/json",
                )
                if record.status == "completed" or original_output is not _UNSET else None
            )
            model_ref = self._payload(record.model_content(), content_type="text/plain", redacted=True)
            self._append({
                "kind": "tool",
                "call_id": record.call_id,
                "tool_name": record.tool_name,
                "status": record.status,
                "agent_id": execution.local_run_id,
                "parent_agent_id": execution.hook_run.parent.local_run_id
                if execution.hook_run is not None and execution.hook_run.parent is not None else None,
                "step_number": agent_step,
                "run_step_number": self._run_step_number(execution.local_run_id, agent_step),
                "started_at": record.started_at,
                "ended_at": record.ended_at,
                "error": redact_value(asdict(record.error)) if record.error is not None else None,
                "input_ref": input_ref,
                "output_ref": output_ref,
                "model_ref": model_ref,
            })
        except Exception as exc:
            raise TraceStorageError(
                f"Could not persist Tool trace for call {record.call_id}: {exc}"
            ) from exc

    def record_hook_decision(
        self, *, event: str, subject: str, input_value: Any,
        decision: Any, call_id: str | None = None,
    ) -> None:
        execution = capture_explicit_execution_context()
        agent_step = execution.hook_run.step_number if execution.hook_run is not None else None
        try:
            decision_ref = self._payload(
                {"input": input_value, "result": asdict(decision)},
                content_type="application/json",
            )
            self._append({
                "kind": "hook_decision",
                "event": event,
                "subject": subject,
                "call_id": call_id,
                "agent_id": execution.local_run_id,
                "parent_agent_id": execution.hook_run.parent.local_run_id
                if execution.hook_run is not None and execution.hook_run.parent is not None else None,
                "step_number": agent_step,
                "run_step_number": self._run_step_number(execution.local_run_id, agent_step),
                "decision_ref": decision_ref,
            })
        except Exception as exc:
            raise TraceStorageError(f"Could not persist {event} Hook decision: {exc}") from exc

    def record_model_request(
        self, request: Any, *, runtime: str, boundary: str, attempt: int | None = None,
        provider_request_complete: bool = False, turn_id: str | None = None,
    ) -> str:
        execution = capture_explicit_execution_context()
        agent_step = execution.hook_run.step_number if execution.hook_run is not None else None
        turn_id = turn_id or f"model_{uuid4().hex}"
        try:
            run_step = self._run_step_number(execution.local_run_id, agent_step, create=True)
            with self._lock:
                self._model_steps[turn_id] = run_step
            # Transport authentication is not execution evidence. Exclude it
            # before the optional content-redaction policy is applied.
            if isinstance(request, dict):
                request = dict(request)
                if runtime == "smolagents":
                    credential_keys = {"api_key", "azure_ad_token", "aws_access_key_id", "aws_secret_access_key", "aws_session_token", "client"}
                    request = {key: value for key, value in request.items() if key not in credential_keys}
                    if isinstance(request.get("kwargs"), dict):
                        request["kwargs"] = {key: value for key, value in request["kwargs"].items()
                                             if key not in credential_keys}
                for container in (request, request.get("kwargs")):
                    if not isinstance(container, dict):
                        continue
                    for header_key in ("headers", "extra_headers"):
                        if isinstance(container.get(header_key), dict):
                            container[header_key] = {key: value for key, value in container[header_key].items()
                                if str(key).casefold() not in {"authorization", "cookie", "set-cookie", "proxy-authorization", "chatgpt-account-id", "x-api-key", "api-key"}}
            request_ref = self._payload(request, content_type="application/json")
            self._append({
                "kind": "model_request",
                "runtime": runtime,
                "boundary": boundary,
                "provider_request_complete": provider_request_complete,
                "model_turn_id": turn_id,
                "attempt": attempt,
                "agent_id": execution.local_run_id,
                "parent_agent_id": execution.hook_run.parent.local_run_id
                if execution.hook_run is not None and execution.hook_run.parent is not None else None,
                "step_number": agent_step,
                "run_step_number": run_step,
                "request_ref": request_ref,
            })
        except Exception as exc:
            raise TraceStorageError(f"Could not persist Model request trace: {exc}") from exc
        return turn_id

    def record_model_response(
        self, turn_id: str, response: Any = _UNSET, *, runtime: str,
        error: BaseException | None = None, attempt: int | None = None,
    ) -> None:
        execution = capture_explicit_execution_context()
        agent_step = execution.hook_run.step_number if execution.hook_run is not None else None
        try:
            response_ref = self._payload(response, content_type="application/json") if response is not _UNSET else None
            usage = None
            if isinstance(response, dict) and isinstance(response.get("usage"), dict):
                raw_usage = response["usage"]
                if runtime == "pi":
                    usage = {
                        "input_tokens": sum(int(raw_usage.get(key) or 0) for key in ("input", "cacheRead", "cacheWrite")),
                        "output_tokens": int(raw_usage.get("output") or 0),
                    }
                    if raw_usage.get("reasoning") is not None:
                        usage["reasoning_tokens"] = int(raw_usage["reasoning"])
                else:
                    usage = {
                        "input_tokens": int(raw_usage.get("prompt_tokens") or raw_usage.get("input_tokens") or 0),
                        "output_tokens": int(raw_usage.get("completion_tokens") or raw_usage.get("output_tokens") or 0),
                    }
            self._append({
                "kind": "model_response",
                "runtime": runtime,
                "model_turn_id": turn_id,
                "attempt": attempt,
                "agent_id": execution.local_run_id,
                "step_number": agent_step,
                "run_step_number": self._model_steps.get(turn_id),
                "status": "error" if error is not None else "completed",
                "response_ref": response_ref,
                "usage": usage,
                "error": str(redact_value(str(error))) if error is not None else None,
            })
        except Exception as exc:
            raise TraceStorageError(f"Could not persist Model response trace: {exc}") from exc


@contextmanager
def bind_trace_recorder(
    context: RuntimeContext | None, *, exporter: TraceExporter | None = None,
    factory: Callable[[RuntimeContext], TraceRecorder] = TraceRecorder,
) -> Iterator[TraceRecorder | None]:
    """Own a single recorder per Run, explicitly masking an outer recorder when off."""
    recorder = factory(context) if context is not None else None
    if context is not None and not isinstance(recorder, TraceRecorder):
        raise TypeError("Trace backend factory must return a TraceRecorder for the current Run")
    token = _CURRENT_RECORDER.set(recorder)
    try:
        if recorder is not None:
            if recorder.context is not context:
                raise ValueError("Trace backend belongs to another Run")
            if exporter is not None:
                recorder.attach_exporter(exporter)
        yield recorder
    finally:
        _CURRENT_RECORDER.reset(token)
        if recorder is not None:
            recorder.close()


def get_current_trace_recorder() -> TraceRecorder | None:
    return _CURRENT_RECORDER.get()


@dataclass(slots=True)
class TracePage:
    data: bytes
    next_offset: int | None
    total_bytes: int
    content_type: str


@dataclass(slots=True)
class TraceSearchPage:
    matches: list[tuple[int, str]]
    next_offset: int | None
    total_bytes: int


@dataclass(slots=True)
class RunTrace:
    """Read one Run's metadata and integrity-checked retained content."""

    storage: SecureDirectory
    run_id: str

    def close(self) -> None:
        self.storage.close()

    def __enter__(self) -> RunTrace:
        return self

    def __exit__(self, _type: Any, _value: Any, _traceback: Any) -> None:
        self.close()

    def events(self) -> list[dict[str, Any]]:
        directory = self.storage.path / "events" / self.run_id
        if not directory.is_dir():
            return []
        return [
            json.loads(self.storage.read_bytes(f"events/{self.run_id}/{path.name}"))
            for path in sorted(directory.glob("*.json"))
        ]

    def verify_committed_context_refs(self) -> None:
        """Reject a resume if a previously committed Tool reference is broken."""

        events_dir = self.storage.path / "events"
        if not events_dir.is_dir():
            return
        verified: set[str] = set()
        for run_dir in sorted(events_dir.iterdir()):
            if not run_dir.is_dir() or not _RUN_DIR_RE.fullmatch(run_dir.name):
                continue
            for event_path in sorted(run_dir.glob("*.json")):
                event = json.loads(self.storage.read_bytes(f"events/{run_dir.name}/{event_path.name}"))
                if event.get("kind") != "tool" or event.get("status") != "completed":
                    continue
                model_ref = event.get("model_ref")
                if not isinstance(model_ref, str):
                    continue
                for reference in _CONTEXT_REF_RE.findall(self.read_text(model_ref)):
                    if reference in verified:
                        continue
                    self.verify_context_reference(reference)
                    verified.add(reference)

    def verify_context_reference(self, reference: str) -> None:
        """Verify a committed Model-visible Tool reference before recovery."""

        if not reference.startswith("ctx_"):
            raise ValueError("Expected a Tool context reference")
        try:
            self._verify_full(reference)
        except (OSError, ValueError, KeyError) as exc:
            raise TraceStorageError(f"Committed Tool reference is unavailable: {reference}") from exc

    def verify_model_content_refs(self, content: str) -> None:
        """Verify all durable Tool references found in one recovered result."""

        for reference in set(_CONTEXT_REF_RE.findall(content)):
            self.verify_context_reference(reference)

    def inspect_step(
        self, run_step_number: int, *, max_inline_bytes: int = 65536,
    ) -> dict[str, Any]:
        """Expand one Run Step, leaving large bodies available through read_page."""

        if run_step_number < 1 or max_inline_bytes < 0:
            raise ValueError("Step inspection requires a positive Run Step and byte limit")
        selected = [
            event for event in self.events()
            if event.get("run_step_number") == run_step_number
        ]
        if not selected:
            raise KeyError(f"No retained Run Step {run_step_number}")
        agent_id = next((event["agent_id"] for event in selected if event.get("agent_id")), None)
        references = {
            value for event in selected for key, value in event.items()
            if key.endswith("_ref") and isinstance(value, str)
        }
        sizes = sorted(
            (self._metadata(reference)["size"], reference) for reference in references
        )
        remaining = max_inline_bytes
        payloads: dict[str, str] = {}
        for size, reference in sizes:
            if size > remaining:
                continue
            payloads[reference] = self.read_text(reference)
            remaining -= size
        return {
            "agent_id": agent_id,
            "run_step_number": run_step_number,
            "events": selected,
            "payload_refs": sorted(references),
            "payloads": payloads,
        }

    def _metadata(self, reference: str) -> dict[str, Any]:
        if not _TRACE_REF_RE.fullmatch(reference):
            raise ValueError("Invalid trace payload reference")
        metadata = json.loads(self.storage.read_bytes(f"refs/{reference}.json"))
        digest = metadata["sha256"]
        if not isinstance(digest, str) or len(digest) != 64:
            raise TraceStorageError("Invalid trace payload digest")
        if metadata.get("encoding") == "zlib-chunks-v1":
            storage_digest = metadata.get("storage_sha256")
            if not isinstance(storage_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", storage_digest):
                raise TraceStorageError("Invalid compressed trace payload digest")
        return metadata

    def reference_metadata(self, reference: str) -> dict[str, Any]:
        """Return validated metadata for an opaque retained payload reference."""

        return dict(self._metadata(reference))

    def _verify_full(self, reference: str) -> None:
        """Verify every byte of a committed reference before resuming execution."""

        metadata = self._metadata(reference)
        if metadata.get("encoding") == "zlib-chunks-v1":
            self._read_compressed_window(
                metadata, 0, metadata["size"], reference, verify_storage=True
            )
            return
        checksum = hashlib.sha256()
        size = 0
        with self.storage.open_binary_reader(f"payloads/{metadata['sha256']}.blob") as stream:
            while chunk := stream.read(_VERIFY_CHUNK_BYTES):
                checksum.update(chunk)
                size += len(chunk)
        if size != metadata["size"] or checksum.hexdigest() != metadata["sha256"]:
            raise TraceStorageError(f"Trace payload integrity check failed: {reference}")

    def _read_compressed_window(
        self, metadata: dict[str, Any], start: int, end: int, reference: str,
        *, verify_storage: bool = False,
    ) -> bytes:
        """Read and verify the compressed chunks overlapping one logical byte range."""

        total = metadata.get("size")
        chunks = metadata.get("compressed_chunks")
        storage_size = metadata.get("storage_size")
        if (
            not isinstance(total, int) or total < 0
            or not isinstance(storage_size, int) or storage_size < 0
            or not isinstance(chunks, list) or not chunks
            or start < 0 or end < start or end > total
        ):
            raise TraceStorageError(f"Invalid compressed trace payload metadata: {reference}")
        storage_digest = metadata["storage_sha256"]
        logical = hashlib.sha256() if start == 0 and end == total else None
        stored = hashlib.sha256() if verify_storage else None
        selected = bytearray()
        expected_raw_offset = 0
        expected_storage_offset = 0
        with self.storage.open_binary_reader(f"payloads/{storage_digest}.blob") as stream:
            if os.fstat(stream.fileno()).st_size != storage_size:
                raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
            for chunk in chunks:
                values = (
                    chunk.get("raw_offset"), chunk.get("raw_size"),
                    chunk.get("storage_offset"), chunk.get("storage_size"),
                ) if isinstance(chunk, dict) else ()
                if (
                    len(values) != 4
                    or any(not isinstance(value, int) or value < 0 for value in values)
                    or values[0] != expected_raw_offset
                    or values[2] != expected_storage_offset
                    or not isinstance(chunk.get("raw_sha256"), str)
                    or not isinstance(chunk.get("storage_sha256"), str)
                ):
                    raise TraceStorageError(f"Invalid compressed trace payload metadata: {reference}")
                raw_offset, raw_size, compressed_offset, compressed_size = values
                overlap_start = max(start, raw_offset)
                overlap_end = min(end, raw_offset + raw_size)
                if overlap_start < overlap_end or logical is not None or stored is not None:
                    stream.seek(compressed_offset)
                    compressed = stream.read(compressed_size)
                    if (
                        len(compressed) != compressed_size
                        or hashlib.sha256(compressed).hexdigest() != chunk["storage_sha256"]
                    ):
                        raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
                    if stored is not None:
                        stored.update(compressed)
                    try:
                        raw = zlib.decompress(compressed)
                    except zlib.error as exc:
                        raise TraceStorageError(
                            f"Trace payload integrity check failed: {reference}"
                        ) from exc
                    if (
                        len(raw) != raw_size
                        or hashlib.sha256(raw).hexdigest() != chunk["raw_sha256"]
                    ):
                        raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
                    if logical is not None:
                        logical.update(raw)
                    if overlap_start < overlap_end:
                        selected.extend(
                            raw[overlap_start - raw_offset:overlap_end - raw_offset]
                        )
                expected_raw_offset += raw_size
                expected_storage_offset += compressed_size
        if expected_raw_offset != total or expected_storage_offset != storage_size:
            raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
        if logical is not None and logical.hexdigest() != metadata["sha256"]:
            raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
        if stored is not None and stored.hexdigest() != storage_digest:
            raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
        return bytes(selected)

    @staticmethod
    def _verify_window(stream: Any, metadata: dict[str, Any], start: int, end: int,
                       reference: str) -> int:
        """Verify only the indexed chunks touched by a bounded read."""

        total = os.fstat(stream.fileno()).st_size
        if total != metadata["size"]:
            raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
        hashes = metadata.get("chunk_sha256")
        chunk_size = metadata.get("chunk_size")
        if hashes is None:
            # Retained references created before chunk indexes still need a
            # full verification. New references use bounded chunk reads.
            checksum = hashlib.sha256()
            stream.seek(0)
            while chunk := stream.read(_VERIFY_CHUNK_BYTES):
                checksum.update(chunk)
            if checksum.hexdigest() != metadata["sha256"]:
                raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
            return total
        if (chunk_size != _VERIFY_CHUNK_BYTES or not isinstance(hashes, list)
                or len(hashes) != (total + chunk_size - 1) // chunk_size
                or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                       for value in hashes)):
            raise TraceStorageError(f"Invalid trace payload chunk index: {reference}")
        if start < end:
            first = start // chunk_size
            last = (end - 1) // chunk_size
            for index in range(first, last + 1):
                stream.seek(index * chunk_size)
                data = stream.read(min(chunk_size, total - index * chunk_size))
                if hashlib.sha256(data).hexdigest() != hashes[index]:
                    raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
        return total

    def read_text(self, reference: str) -> str:
        metadata = self._metadata(reference)
        if metadata.get("encoding") == "zlib-chunks-v1":
            return self._read_compressed_window(
                metadata, 0, metadata["size"], reference, verify_storage=True
            ).decode("utf-8")
        digest = metadata["sha256"]
        data = self.storage.read_bytes(f"payloads/{digest}.blob")
        if len(data) != metadata["size"] or hashlib.sha256(data).hexdigest() != digest:
            raise TraceStorageError(f"Trace payload integrity check failed: {reference}")
        return data.decode("utf-8")

    def read_page(self, reference: str, *, offset: int = 0, limit: int = 8192) -> TracePage:
        """Read at most 64 KiB by byte offset, verifying the touched chunks."""

        if offset < 0 or not 1 <= limit <= 65536:
            raise ValueError("Trace page requires offset >= 0 and 1 <= limit <= 65536")
        metadata = self._metadata(reference)
        if metadata.get("encoding") == "zlib-chunks-v1":
            total = metadata["size"]
            end = min(total, offset + limit)
            data = self._read_compressed_window(metadata, min(offset, total), end, reference)
            next_offset = offset + len(data)
            return TracePage(
                data=data,
                next_offset=next_offset if next_offset < total else None,
                total_bytes=total,
                content_type=str(metadata["content_type"]),
            )
        digest = metadata["sha256"]
        with self.storage.open_binary_reader(f"payloads/{digest}.blob") as stream:
            total = self._verify_window(stream, metadata, offset, min(metadata["size"], offset + limit), reference)
            stream.seek(offset)
            data = stream.read(limit)
        next_offset = offset + len(data)
        return TracePage(
            data=data,
            next_offset=next_offset if next_offset < total else None,
            total_bytes=total,
            content_type=str(metadata["content_type"]),
        )

    def search_page(
        self, reference: str, query: str, *, offset: int = 0, limit: int = 5,
    ) -> TraceSearchPage:
        """Search at most 1 MiB of one retained payload, using byte offsets."""

        needle = query.encode("utf-8")
        if not 1 <= len(needle) <= 256 or offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Trace search requires a short query, byte offset and 1..100 matches")
        metadata = self._metadata(reference)
        if metadata.get("encoding") == "zlib-chunks-v1":
            total = metadata["size"]
            if offset >= total:
                self._read_compressed_window(metadata, 0, 0, reference)
                return TraceSearchPage([], None, total)
            scan_end = min(total, offset + 1024 * 1024)
            window = self._read_compressed_window(
                metadata, offset, min(total, scan_end + len(needle) - 1), reference
            )
            matches: list[tuple[int, str]] = []
            cursor = 0
            while len(matches) < limit:
                found = window.find(needle, cursor)
                if found < 0 or offset + found >= scan_end:
                    break
                position = offset + found
                start = max(0, position - 128)
                end = min(total, position + len(needle) + 256)
                excerpt = self._read_compressed_window(metadata, start, end, reference)
                before = excerpt.rfind(b"\n", 0, position - start)
                if before >= 0:
                    excerpt = excerpt[before + 1:]
                after = excerpt.find(b"\n", position - start - before - 1 + len(needle))
                if after >= 0:
                    excerpt = excerpt[:after]
                matches.append((position, excerpt.decode("utf-8", errors="replace")))
                cursor = found + len(needle)
            next_offset = offset + cursor if len(matches) == limit else scan_end
            return TraceSearchPage(
                matches,
                next_offset if next_offset < total else None,
                total,
            )
        digest = metadata["sha256"]
        with self.storage.open_binary_reader(f"payloads/{digest}.blob") as stream:
            total = metadata["size"]
            if offset >= total:
                self._verify_window(stream, metadata, 0, 0, reference)
                return TraceSearchPage([], None, total)

            scan_end = min(total, offset + 1024 * 1024)
            self._verify_window(
                stream, metadata, max(0, offset - 128),
                min(total, scan_end + len(needle) + 256), reference,
            )
            stream.seek(offset)
            window = stream.read(scan_end - offset + len(needle) - 1)
            matches: list[tuple[int, str]] = []
            cursor = 0
            while len(matches) < limit:
                found = window.find(needle, cursor)
                if found < 0 or offset + found >= scan_end:
                    break
                position = offset + found
                start = max(0, position - 128)
                end = min(total, position + len(needle) + 256)
                stream.seek(start)
                excerpt = stream.read(end - start)
                before = excerpt.rfind(b"\n", 0, position - start)
                if before >= 0:
                    excerpt = excerpt[before + 1:]
                    start += before + 1
                after = excerpt.find(b"\n", position - start + len(needle))
                if after >= 0:
                    excerpt = excerpt[:after]
                matches.append((position, excerpt.decode("utf-8", errors="replace")))
                cursor = found + len(needle)
            next_offset = offset + cursor if len(matches) == limit else scan_end
            return TraceSearchPage(
                matches,
                next_offset if next_offset < total else None,
                total,
            )


def inspect_run(run: RunWithTrace) -> RunTrace:
    """Open retained evidence for one public Application Run receipt."""

    if run.trace_dir is None:
        raise ValueError("Run does not expose a trace directory")
    return RunTrace(SecureDirectory(run.trace_dir, create=False), run.run_id)
