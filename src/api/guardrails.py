"""Apply the operator's guardrail rules to the HTTP endpoints.

``safety.guardrails`` decides which rules match; this module collects the texts of a
request or answer, records every hit, and turns a blocking one into the API error.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from time import time
from typing import Any

from pydantic import BaseModel

from api.errors import GatewayError
from observability.logging import get_logger
from observability.metrics import guardrail_hits_total
from router.response_format import ResponseFormat
from router.schemas import ChatMessage, ToolConfig
from safety.budget_alerts import iso_timestamp
from safety.guardrails import GuardrailHit, Guardrails, TextSegment

GUARDRAIL_BLOCKED = "guardrail_blocked"
"""Error code of a request or answer that a ``block`` rule stopped (HTTP 400)."""

_logger = get_logger(__name__)


def input_segments(
    messages: Sequence[ChatMessage],
    tool_config: ToolConfig | None = None,
    response_format: ResponseFormat | None = None,
) -> list[TextSegment]:
    """Return every text nexus would send to a provider for a chat request.

    Tool definitions and a response schema count as ``system`` text and the tool calls
    of earlier turns as ``assistant`` text. Only what the client wrote is included, not
    the field names and defaults around it.

    Args:
        messages: Router messages, after a registered prompt was rendered.
        tool_config: Tools the request offers.
        response_format: Requested JSON format.

    Returns:
        The texts in request order.
    """
    segments: list[TextSegment] = []
    for tool in tool_config.tools if tool_config is not None else ():
        function = tool.function
        segments += _definition(function.name, function.description, function.parameters)
    if response_format is not None and response_format.json_schema is not None:
        schema = response_format.json_schema
        segments += _definition(schema.name, schema.description, schema.definition)
    for message in messages:
        segments.append(TextSegment(message.role, message.content))
        if message.tool_call_id is not None:
            segments.append(TextSegment(message.role, message.tool_call_id))
        for call in message.tool_calls or ():
            for text in (call.id, call.function.name, call.function.arguments):
                segments.append(TextSegment("assistant", text))
    return segments


def _definition(
    name: str, description: str | None, schema: Mapping[str, Any] | None
) -> list[TextSegment]:
    """Return the texts of one tool or response schema."""
    texts = [name, description, None if schema is None else json.dumps(schema, ensure_ascii=False)]
    return [TextSegment("system", text) for text in texts if text]


def output_segments(body: Mapping[str, Any]) -> list[TextSegment]:
    """Return the model-written texts of a response body, whichever API it belongs to.

    Fresh, cached, and stored (``Idempotency-Key``) answers all pass through here in
    the form the client receives.

    Args:
        body: ``chat.completion``, ``response``, or Anthropic ``message`` object.

    Returns:
        Text, refusals, and the ids, names, and arguments of tool calls.

    Raises:
        ValueError: If the body is none of the three.
    """
    return [TextSegment("assistant", text) for text in _output_texts(body) if text]


def _output_texts(body: Mapping[str, Any]) -> Iterator[str | None]:
    if body.get("object") == "chat.completion":
        for choice in body["choices"]:
            message = choice["message"]
            yield message.get("content")
            yield message.get("refusal")
            for call in message.get("tool_calls") or ():
                yield call["id"]
                yield call["function"]["name"]
                yield call["function"]["arguments"]
    elif body.get("object") == "response":
        for item in body["output"]:
            for part in item["content"]:
                yield part["text"]
    elif body.get("type") == "message":
        for block in body["content"]:
            if block["type"] == "tool_use":
                yield block["id"]
                yield block["name"]
                yield json.dumps(block["input"], ensure_ascii=False)
            else:
                yield block["text"]
    else:
        raise ValueError("unknown response body")


@dataclass(frozen=True, slots=True)
class RequestGuard:
    """The guardrails of one admitted request.

    Attributes:
        rules: Operator rules, or ``None`` when guardrails are off.
        audit: Appends one event to the audit log.
        endpoint: Request path, for the audit log.
        request_id: Id the request is routed under.
        api_key_id: Caller's key fingerprint or virtual-key id.
        tenant_id: Caller's tenant, if any.
    """

    rules: Guardrails | None
    audit: Callable[[Mapping[str, object]], None]
    endpoint: str
    request_id: str
    api_key_id: str
    tenant_id: str | None

    @property
    def blocks_output(self) -> bool:
        """Return whether an answer must be complete and checked before any of it is sent."""
        return self.rules is not None and self.rules.has("output", "block")

    def check_input(self, segments: Callable[[], Sequence[TextSegment]]) -> None:
        """Check a request before anything is looked up, reserved, or sent for it.

        Args:
            segments: Returns the request's texts; called only when input rules exist.

        Raises:
            GatewayError: 400 ``guardrail_blocked`` when a ``block`` rule matched or
                could not be checked.
        """
        if self.rules is not None and self.rules.has("input"):
            self._apply(self.rules.check("input", segments), self.request_id, "Request")

    def check_output(self, answer: Callable[[], BaseModel | Mapping[str, Any]]) -> None:
        """Check an answer in the form the client would receive.

        Args:
            answer: Returns the response body; called only when output rules exist.

        Raises:
            GatewayError: 400 ``guardrail_blocked`` when a ``block`` rule matched or
                could not be checked.
        """
        if self.rules is None or not self.rules.has("output"):
            return
        rendered = answer()
        body = rendered.model_dump(mode="json") if isinstance(rendered, BaseModel) else rendered
        routed = body.get("router") or body.get("nexus") or {}
        # A replayed or cached answer keeps the id of the request that produced it.
        request_id = routed.get("request_id") or self.request_id
        hits = self.rules.check("output", lambda: output_segments(body))
        self._apply(hits, request_id, "Response")

    def _apply(self, hits: Sequence[GuardrailHit], request_id: str, subject: str) -> None:
        """Record every hit, then raise for the first blocking one."""
        for hit in hits:
            self._record(hit, request_id)
        blocking = next((hit for hit in hits if hit.action == "block"), None)
        if blocking is None:
            return
        reason = "" if blocking.error is None else ": the check could not be completed"
        raise GatewayError(
            400,
            f"{subject} blocked by guardrail '{blocking.rule}'{reason}.",
            code=GUARDRAIL_BLOCKED,
        )

    def _record(self, hit: GuardrailHit, request_id: str) -> None:
        """Write one hit to the metric, the log, and the audit log, without its text."""
        guardrail_hits_total.labels(hit.rule, hit.stage, hit.action).inc()
        event: dict[str, object] = {
            "request_id": request_id,
            "endpoint": self.endpoint,
            "rule": hit.rule,
            "check": hit.check,
            "stage": hit.stage,
            "action": hit.action,
            "detail": list(hit.detail),
            "check_error": hit.error,
        }
        log = _logger.warning if hit.action == "block" else _logger.info
        log("guardrail_hit", **event)
        try:
            self.audit(
                {
                    "record_type": "guardrail",
                    **event,
                    "api_key_id": self.api_key_id,
                    "tenant_id": self.tenant_id,
                    "created_at": iso_timestamp(time()),
                }
            )
        except OSError as error:
            _logger.warning("audit_log_write_failed", request_id=request_id, error=str(error))
