"""Safe, inspectable diagnostics for WebUI generation failures.

Preserve exception chains and stack locations without serializing local variables,
request headers, or arbitrary request bodies. Provider error envelopes are
reported separately with known credentials redacted.
"""

from __future__ import annotations

import json
import traceback
from pathlib import Path

from .agent_runtime import RuntimeSafetyError
from .checkpoints import CheckpointTooLargeError
from .compaction import CompactionFailed, SummaryResponseError
from .provider_errors import (
    ModelToolCallError,
    ProviderStreamError,
    redact_provider_value,
    request_credentials,
)
from .provider_plugins.runtime import PluginError
from .virtual_channels import VirtualUnavailable

_KNOWN_SAFETY_REASONS = frozenset({
    "Authentication grant expired",
    "WebUI session expired or was signed out",
    "Tool is not enabled for the current Agent",
    "Memory tools are disabled",
    "Agent graph is no longer available",
    "Checkpoint Agent is no longer available",
    "Action execution requires a saved Agent",
    "Action is not bound to this Agent",
    "OAuth Action authorization was revoked before dispatch",
    "Assembled model context was blocked by content protection",
    "Summary context was blocked by content protection",
    "Generation actor lease expired or was replaced",
    "Web search is disabled for this conversation",
    "run_in_background was not enabled for this tool",
    "Background execution is disabled in this child context",
    "Agent session authorization has expired",
    "Agent generation has been cancelled",
    "Agent authorization is no longer available",
    "Agent no longer exists",
    "Subagent is not owned by the current principal",
    "Subagent or parent Agent is not owned by the current principal",
    "Conversation ownership is no longer valid",
    "Inherited conversation authorization is no longer valid",
    "Generation can no longer start tasks",
    "Generation was cancelled",
    "The generation that created this task has ended",
    "Durable task authorization was revoked",
    "Background tool requires an active owned parent run",
    "Background tool authorization scope is invalid",
    "Background task scope is not authorized",
    "Parent run is not owned by this conversation",
    "Background control run is not in the trusted parent scope",
    "Event source lease was revoked",
    "Native task does not belong to this conversation or is no longer active on the selected machine",
    "A tracked native task ID is required",
    "Approved tool checkpoint is missing persisted outcomes",
    "Handoff commands require an active StateGraph node",
})


def _classify(exc: BaseException) -> tuple[str, str]:
    kind = type(exc).__name__
    if isinstance(exc, RuntimeSafetyError):
        reason = str(exc) if str(exc) in _KNOWN_SAFETY_REASONS else "A runtime authorization or safety boundary rejected this operation"
        if reason in {"Authentication grant expired", "WebUI session expired or was signed out"}:
            headline = "WebUI authorization expired or was revoked. Sign in again to continue."
        else:
            headline = f"LSM stopped this operation: {reason}."
    elif isinstance(exc, CheckpointTooLargeError):
        reason = (f"Durable checkpoint state reached {exc.bytes} bytes, over the "
                  f"{exc.limit} byte limit, even after dropping replay-only tool payloads")
        headline = ("This turn produced more durable state than the checkpoint limit allows. "
                    "Start a new chat, or view fewer large images in one turn.")
    elif isinstance(exc, CompactionFailed):
        reason = "Context compaction did not complete; the original history is preserved"
        headline = "Context compaction failed. Model generation stopped; retry to continue."
    elif isinstance(exc, SummaryResponseError):
        reason = str(exc)
        headline = reason
    elif isinstance(exc, json.JSONDecodeError):
        # msg and pos are structural: the decoder never repeats the document.
        reason = f"The model emitted invalid JSON ({exc.msg} at position {exc.pos})"
        headline = "LSM could not parse JSON emitted by the model."
    elif isinstance(exc, ModelToolCallError):
        reason = str(exc)  # Structural message only; arguments are never included.
        headline = f"LSM could not use a model tool call: {reason}."
    elif isinstance(exc, ProviderStreamError):
        reason = str(exc)  # Credential-redacted code and event type only.
        headline = reason
    elif isinstance(exc, PluginError):
        reason = f"{exc} (plugin code: {exc.code})"
        headline = f"{exc}."
    elif isinstance(exc, VirtualUnavailable):
        reason = "No eligible virtual channel member is currently available"
        headline = f"{reason}."
    elif isinstance(exc, TimeoutError):
        reason = "The operation timed out"
        headline = "The model request or runtime operation timed out."
    elif kind in {"RemoteProtocolError", "ConnectError", "ReadError", "ReadTimeout", "APIConnectionError"}:
        reason = "The upstream connection failed"
        headline = "The model provider connection failed."
    elif kind in {"HTTPStatusError", "APIStatusError", "AuthenticationError", "BadRequestError",
                  "RateLimitError", "NotFoundError", "PermissionDeniedError", "UnprocessableEntityError",
                  "InternalServerError"}:
        reason = "The provider rejected or could not complete the request"
        headline = f"The model provider request failed ({kind})."
    else:
        reason = "An unexpected generation error occurred"
        headline = f"LSM could not finish this generation ({kind})."

    return headline, reason


def _http_status(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None) if response is not None else getattr(exc, "status_code", None)
    return status if type(status) is int and 100 <= status <= 599 else None


def _provider_details(exc: BaseException, credentials: tuple[str, ...]) -> list[str]:
    response = getattr(exc, "response", None)
    if response is None or _http_status(exc) is None:
        return []
    try:
        payload = response.json()
    except (ValueError, AttributeError, RuntimeError):
        return []
    if not isinstance(payload, dict):
        return []
    envelope = payload.get("error", payload)
    if not isinstance(envelope, dict):
        return []
    secrets = request_credentials(response, credentials)
    return [f"Provider {key}: {redact_provider_value(str(envelope[key]), secrets)}"
            for key in ("type", "code", "status", "param", "message", "request_id")
            if isinstance(envelope.get(key), (str, int))]


def _exception_details(exc: BaseException, credentials: tuple[str, ...]) -> list[str]:
    _, reason = _classify(exc)
    if isinstance(exc, ProviderStreamError):
        reason = redact_provider_value(reason, credentials)
    lines = [f"Exception: {type(exc).__name__}", f"Reason: {reason}"]
    if isinstance(exc, (SummaryResponseError, ModelToolCallError)):
        lines.extend(exc.diagnostics)
    if isinstance(exc, ProviderStreamError):
        lines.extend(f"Provider {key}: {redact_provider_value(value, credentials)}"
                     for key, value in exc.fields.items())
    status = _http_status(exc)
    if status is not None:
        lines.append(f"HTTP status: {status}")
        lines.extend(_provider_details(exc, credentials))
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        lines.append("Stack (most recent call last):")
        lines.extend(f"  at {Path(f.filename).name}:{f.lineno} in {f.name}" for f in frames)
    return lines


def generation_failure(exc: Exception, run_id: str, *, credentials: tuple[str, ...] = ()) -> str:
    """Serialize the visible exception chain, including each cause's own stack."""
    headline, _ = _classify(exc)
    if isinstance(exc, ProviderStreamError):
        headline = redact_provider_value(headline, credentials)
    lines = [f"Run: {run_id}"]
    current: BaseException | None = exc
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        lines.extend(_exception_details(current, credentials))
        if isinstance(current, CompactionFailed):
            lines.extend(current.diagnostics)
        previous = getattr(current, "summary_attempts", ())
        if previous:
            lines.append("Earlier summary attempts:")
            for attempt in previous:
                lines.extend(_exception_details(attempt, credentials))
        if current.__cause__ is not None:
            current = current.__cause__
            label = "Caused by:"
        elif not current.__suppress_context__:
            current = current.__context__
            label = "During handling of:"
        else:
            current = None
        if current is not None and id(current) not in seen:
            lines.extend(("", label))
    return json.dumps({
        "type": "lsm_generation_error",
        "message": headline,
        "exception": type(exc).__name__,
        "runId": run_id,
        "details": "\n".join(lines),
    }, ensure_ascii=False)
