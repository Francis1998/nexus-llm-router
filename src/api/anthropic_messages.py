"""Anthropic Messages API compatibility layer for ``POST /v1/messages``.

Translates the documented subset of the Anthropic Messages API (text, client
tool use, and mid-conversation system messages) into nexus router messages,
renders routed results as Anthropic ``message`` objects, and serializes
Anthropic's streaming event sequence. Client tools reuse the provider-neutral
tool-calling request of ``/v1/chat/completions`` (see :mod:`api.anthropic_tools`):
assistant ``tool_use`` blocks become ``tool_calls`` and user ``tool_result``
blocks become ``tool`` messages, with ids kept verbatim. Server tools, extended
thinking, structured outputs, and non-text content are rejected with an
Anthropic-style 400 instead of being silently dropped. ``stop_sequences`` are
enforced at the gateway because adapters cannot ask providers to stop at custom
strings.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from api.anthropic_tools import input_json_chunks, json_object, tool_use_block
from api.errors import ROUTING_ERRORS, GatewayError, routing_error
from api.schemas import (
    AnthropicMessage,
    AnthropicStopReason,
    AnthropicTextBlock,
    AnthropicToolUseBlock,
    AnthropicUsage,
    MessageCountTokensRequest,
    MessageCreateRequest,
    NexusRoutingMetadata,
)
from router.engine import RoutingFailedError
from router.schemas import (
    MIN_TOOL_OUTPUT_TOKENS,
    TOOL_ERROR_PREFIX,
    TOOL_NAME_PATTERN,
    ChatMessage,
    FinishReason,
    RouterResponse,
    ToolCall,
    ToolCallFunction,
    ToolConfig,
)

MESSAGES_PATH = "/v1/messages"
COUNT_TOKENS_PATH = "/v1/messages/count_tokens"

_TEXT_BLOCK_FIELDS = frozenset({"type", "text", "cache_control", "citations"})
# ``caller`` and ``toolset_name`` come back in SDK-replayed blocks; only their
# direct-call / null values are routable (see ``_check_tool_origin``).
_TOOL_USE_FIELDS = frozenset(
    {"type", "id", "name", "input", "cache_control", "caller", "toolset_name"}
)
_TOOL_RESULT_FIELDS = frozenset(
    {"type", "tool_use_id", "content", "is_error", "cache_control", "toolset_name"}
)
_OUTPUT_CONFIG_FIELDS = frozenset({"effort", "format"})
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
_THINKING_BLOCK_TYPES = ("thinking", "redacted_thinking")
_TOOL_CHANGE_BLOCK_TYPES = ("tool_addition", "tool_removal")
_TOOL_NAME = re.compile(TOOL_NAME_PATTERN)


def is_messages_path(path: str) -> bool:
    """Return whether ``path`` belongs to the Anthropic Messages API surface.

    Args:
        path: Request URL path.

    Returns:
        ``True`` for ``/v1/messages`` and every path below it.
    """
    return path == MESSAGES_PATH or path.startswith(f"{MESSAGES_PATH}/")


def _invalid(message: str) -> GatewayError:
    return GatewayError(400, message)


def reject_unsupported(payload: MessageCountTokensRequest) -> None:
    """Reject Messages API features nexus cannot honor.

    ``tools`` and ``tool_choice`` are checked by :func:`api.anthropic_tools.tool_config`.

    Args:
        payload: Parsed ``/v1/messages`` or ``/v1/messages/count_tokens`` body.

    Raises:
        GatewayError: 400 whose message starts with the offending field.
    """
    if payload.thinking is not None and payload.thinking.get("type") != "disabled":
        raise _invalid(
            "thinking: extended thinking is not supported by nexus /v1/messages; omit "
            '`thinking` or send {"type": "disabled"}.'
        )
    _check_output_config(payload.output_config)
    if isinstance(payload, MessageCreateRequest):
        _reject_unsupported_create(payload)


def _check_output_config(output_config: Mapping[str, Any] | None) -> None:
    if output_config is None:
        return
    for key in output_config:
        if key not in _OUTPUT_CONFIG_FIELDS:
            raise _invalid(f"output_config.{key}: Extra inputs are not permitted")
    if output_config.get("format") is not None:
        raise _invalid(
            "output_config.format: structured outputs are not supported by nexus "
            "/v1/messages; only plain-text output is routed."
        )
    effort = output_config.get("effort")
    if effort is not None and effort not in _EFFORT_LEVELS:
        raise _invalid(
            "output_config.effort: Input should be 'low', 'medium', 'high', 'xhigh' or 'max'"
        )


def _reject_unsupported_create(payload: MessageCreateRequest) -> None:
    if payload.container is not None:
        raise _invalid(
            "container: containers (code execution, skills) are not supported by nexus "
            "/v1/messages."
        )
    if payload.inference_geo is not None:
        raise _invalid(
            "inference_geo: nexus cannot pin where a routed provider runs inference; omit "
            "`inference_geo`."
        )
    for index, sequence in enumerate(payload.stop_sequences or ()):
        if not sequence.strip():
            raise _invalid(
                f"stop_sequences.{index}: each stop sequence must contain non-whitespace"
            )


def to_router_messages(
    payload: MessageCountTokensRequest, tools: ToolConfig | None = None
) -> list[ChatMessage]:
    """Translate ``system`` + ``messages`` into router chat messages.

    ``system`` becomes a leading system message and a mid-conversation
    ``role: "system"`` message a system message at its position. Consecutive
    ``user`` (or ``assistant``) entries form one turn, as the Anthropic API
    combines them. Text blocks of one turn (or of a block-list ``system``) are
    joined with newlines;
    ``cache_control`` and ``citations`` are accepted and ignored. Assistant
    ``tool_use`` blocks become ``tool_calls`` and user ``tool_result`` blocks
    become ``tool`` messages (followed by a ``user`` message for any text), so
    the router sees the same conversation as a ``/v1/chat/completions`` tool
    request.

    Args:
        payload: Parsed request body.
        tools: The request's tools (:func:`api.anthropic_tools.tool_config`).

    Returns:
        Router chat messages in conversation order.

    Raises:
        GatewayError: 400 for empty or unsupported content, tool blocks that do
            not pair up as the Anthropic API requires, a misplaced ``system``
            message, or a final turn that is not ``user`` (prefill is not
            supported). An empty ``messages`` list is rejected even with a
            ``system`` prompt, the Messages-format equivalent of the empty or
            system-only conversations ``api.errors.conversation_error`` rejects
            on the OpenAI endpoints.
    """
    messages: list[ChatMessage] = []
    system = _system_text(payload.system)
    if system.strip():
        messages.append(ChatMessage(role="system", content=system))
    if not payload.messages:
        raise _invalid("messages: at least one message is required")
    roles = [message.role for message in payload.messages]
    before, after = _neighbor_roles(roles)
    turns: list[_Turn] = []
    for index, message in enumerate(payload.messages):
        if message.role == "system":
            _check_system_placement(index, before[index], after[index])
        entries = _content_entries(message.content, f"messages.{index}.content")
        if message.role != "system" and turns and turns[-1].role == message.role:
            turns[-1].entries.extend(entries)
        else:
            turns.append(_Turn(role=message.role, index=index, entries=entries))
    conversation = _Conversation(tools_defined=tools is not None)
    for turn in turns:
        messages.extend(conversation.translate(turn))
    last = max(index for index, role in enumerate(roles) if role != "system")
    if roles[last] != "user":
        raise _invalid(
            f"messages.{last}.role: the final message must have role 'user'; nexus "
            "/v1/messages does not support assistant prefill (continuing a partial "
            "assistant turn)."
        )
    return messages


def _neighbor_roles(roles: Sequence[str]) -> tuple[list[str | None], list[str | None]]:
    """Return, per entry, the nearest non-``system`` role before it and after it.

    Two linear passes, so long runs of ``system`` messages never cost quadratic
    time (these checks run before authentication).
    """
    before: list[str | None] = []
    latest: str | None = None
    for role in roles:
        before.append(latest)
        if role != "system":
            latest = role
    after: list[str | None] = [None] * len(roles)
    upcoming: str | None = None
    for index in range(len(roles) - 1, -1, -1):
        after[index] = upcoming
        if roles[index] != "system":
            upcoming = roles[index]
    return before, after


def _check_system_placement(index: int, before: str | None, after: str | None) -> None:
    """Apply the Anthropic placement rules of a mid-conversation ``system`` message.

    It cannot open ``messages``, must follow a ``user`` turn (a ``tool_result``
    turn counts), and must end ``messages`` or precede an ``assistant`` turn;
    consecutive ``system`` messages are judged together (``before`` and
    ``after`` are the nearest non-``system`` roles around ``messages[index]``).
    """
    location = f"messages.{index}.role"
    if index == 0:
        raise _invalid(
            f"{location}: a `system` message cannot be the first entry in `messages`; send "
            "instructions that apply from the start in the top-level `system` field."
        )
    if before != "user" or after not in (None, "assistant"):
        raise _invalid(
            f"{location}: a mid-conversation `system` message must immediately follow a `user` "
            "turn and either end `messages` or be followed by an `assistant` turn."
        )


@dataclass
class _Turn:
    """``messages`` entries of one turn: one entry, or consecutive entries of one role.

    ``entries`` holds ``(location, block)`` pairs; a string ``content`` is one
    pre-validated text entry. ``index`` is the turn's first ``messages`` index.
    """

    role: str
    index: int
    entries: list[tuple[str, object]]


def _content_entries(content: object, location: str) -> list[tuple[str, object]]:
    """Return the ``(location, block)`` entries of one message's ``content``."""
    if isinstance(content, str):
        if not content.strip():
            raise _invalid(f"{location}: all messages must have non-empty content")
        return [(location, content)]
    if not isinstance(content, list):
        raise _invalid(f"{location}: Input should be a valid string or a list of content blocks")
    if not content:
        raise _invalid(f"{location}: all messages must have non-empty content")
    entries: list[tuple[str, object]] = []
    for position, block in enumerate(content):
        # Only a string ``content`` is text as is; list members must be block objects.
        if not isinstance(block, Mapping):
            raise _invalid(f"{location}.{position}: Input should be a valid content block object")
        entries.append((f"{location}.{position}", block))
    return entries


def _entry_text(location: str, block: object) -> str:
    """Return the text of an entry: a string ``content`` or a ``text`` block."""
    return block if isinstance(block, str) else _block_text(block, location)


class _Conversation:
    """Translate turns in order while checking that ``tool_use`` and ``tool_result`` pair up.

    As in the Anthropic API, every ``tool_use`` of an assistant turn needs a
    ``tool_result`` in the very next (``user``) turn, results come before any
    other content of that turn and answer only calls of the previous turn, and
    ``tool_use`` ids are unique within their turn (Kimi numbers calls per
    answer, so ids may repeat in later turns). Error messages name indices,
    ids, and tool names, never inputs or results.
    """

    def __init__(self, *, tools_defined: bool) -> None:
        self._tools_defined = tools_defined
        self._pending: dict[str, None] = {}
        self._pending_index = 0

    def translate(self, turn: _Turn) -> list[ChatMessage]:
        """Return the router messages of one turn."""
        if self._pending and turn.role != "user":
            raise self._unanswered(list(self._pending))
        if turn.role == "system":
            text = "\n".join(_entry_text(location, block) for location, block in turn.entries)
            return [ChatMessage(role="system", content=text)]
        if turn.role == "assistant":
            return [self._assistant(turn)]
        return self._user(turn)

    def _assistant(self, turn: _Turn) -> ChatMessage:
        texts: list[str] = []
        calls: list[ToolCall] = []
        seen: set[str] = set()
        for location, block in turn.entries:
            if not (isinstance(block, Mapping) and block.get("type") == "tool_use"):
                texts.append(_entry_text(location, block))
                continue
            call = self._tool_use(block, location)
            if call.id in seen:
                raise _invalid(
                    f"{location}.id: `tool_use` ids must be unique within an assistant turn; "
                    f"'{call.id}' repeats."
                )
            seen.add(call.id)
            calls.append(call)
        self._pending = dict.fromkeys(call.id for call in calls)
        self._pending_index = turn.index
        return ChatMessage(role="assistant", content="\n".join(texts), tool_calls=calls or None)

    def _user(self, turn: _Turn) -> list[ChatMessage]:
        results: list[ChatMessage] = []
        texts: list[str] = []
        answered: set[str] = set()
        for block_location, block in turn.entries:
            if not (isinstance(block, Mapping) and block.get("type") == "tool_result"):
                texts.append(_entry_text(block_location, block))
                continue
            if texts:
                raise _invalid(
                    f"{block_location}: `tool_result` blocks must come before any other content "
                    "in a user message."
                )
            results.append(self._tool_result(block, block_location, answered))
        missing = [call_id for call_id in self._pending if call_id not in answered]
        if missing:
            raise self._unanswered(missing)
        self._pending = {}
        if texts:
            results.append(ChatMessage(role="user", content="\n".join(texts)))
        return results

    def _require_tools(self, location: str) -> None:
        if not self._tools_defined:
            raise _invalid(
                f"{location}: requests which include `tool_use` or `tool_result` blocks must "
                "define tools."
            )

    def _tool_use(self, block: Mapping[str, Any], location: str) -> ToolCall:
        self._require_tools(location)
        _check_fields(block, _TOOL_USE_FIELDS, location)
        _check_tool_origin(block, location)
        call_id = _required_string(block, "id", location)
        name = _required_string(block, "name", location)
        if not _TOOL_NAME.fullmatch(name):
            raise _invalid(f"{location}.name: String should match pattern '{TOOL_NAME_PATTERN}'")
        if "input" not in block:
            raise _invalid(f"{location}.input: Field required")
        tool_input = block["input"]
        if not isinstance(tool_input, Mapping):
            raise _invalid(f"{location}.input: Input should be a valid dictionary")
        try:
            arguments = json.dumps(dict(tool_input), allow_nan=False)
        except ValueError as error:
            raise _invalid(
                f"{location}.input: Input should be valid JSON; NaN and Infinity are not JSON "
                "numbers"
            ) from error
        return ToolCall(id=call_id, function=ToolCallFunction(name=name, arguments=arguments))

    def _tool_result(
        self, block: Mapping[str, Any], location: str, answered: set[str]
    ) -> ChatMessage:
        self._require_tools(location)
        _check_fields(block, _TOOL_RESULT_FIELDS, location)
        _check_tool_origin(block, location)
        call_id = _required_string(block, "tool_use_id", location)
        if call_id not in self._pending:
            raise _invalid(
                f"{location}: unexpected `tool_use_id` found in `tool_result` blocks: {call_id}. "
                "Each `tool_result` block must have a corresponding `tool_use` block in the "
                "previous message."
            )
        if call_id in answered:
            raise _invalid(
                f"{location}.tool_use_id: `tool_use` '{call_id}' already has a `tool_result` "
                "in this message."
            )
        answered.add(call_id)
        is_error = block.get("is_error")
        if is_error is not None and not isinstance(is_error, bool):
            raise _invalid(f"{location}.is_error: Input should be a valid boolean")
        text = _tool_result_text(block.get("content"), f"{location}.content")
        if is_error:
            text = f"{TOOL_ERROR_PREFIX}{text}" if text else TOOL_ERROR_PREFIX.rstrip(": ")
        return ChatMessage(role="tool", tool_call_id=call_id, content=text)

    def _unanswered(self, missing: Sequence[str]) -> GatewayError:
        return _invalid(
            f"messages.{self._pending_index}: `tool_use` ids were found without `tool_result` "
            f"blocks immediately after: {', '.join(missing)}. Each `tool_use` block must have a "
            "corresponding `tool_result` block in the next message."
        )


def _check_fields(block: Mapping[str, Any], allowed: frozenset[str], location: str) -> None:
    for key in block:
        if key not in allowed:
            raise _invalid(f"{location}.{key}: Extra inputs are not permitted")


def _check_tool_origin(block: Mapping[str, Any], location: str) -> None:
    """Refuse tool blocks of server-side tool runs (programmatic calls, MCP toolsets)."""
    caller = block.get("caller")
    if caller is not None and not (isinstance(caller, Mapping) and caller.get("type") == "direct"):
        raise _invalid(
            f"{location}.caller: only direct tool calls are routed; calls made by server-side "
            "code execution (programmatic tool calling) are not supported by nexus /v1/messages."
        )
    if block.get("toolset_name") is not None:
        raise _invalid(
            f"{location}.toolset_name: MCP toolsets are not supported by nexus /v1/messages."
        )


def _required_string(block: Mapping[str, Any], key: str, location: str) -> str:
    value = block.get(key)
    if value is None:
        raise _invalid(f"{location}.{key}: Field required")
    if not isinstance(value, str):
        raise _invalid(f"{location}.{key}: Input should be a valid string")
    if not value:
        raise _invalid(f"{location}.{key}: String should have at least 1 character")
    return value


def _tool_result_text(content: object, location: str) -> str:
    """Return the text of a ``tool_result`` ``content``: a string or a list of text blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise _invalid(f"{location}: Input should be a valid string or a list of content blocks")
    return "\n".join(
        _block_text(block, f"{location}.{index}") for index, block in enumerate(content)
    )


def check_tool_max_tokens(max_tokens: int, uses_tools: bool) -> None:
    """Require ``MIN_TOOL_OUTPUT_TOKENS`` output tokens for a request that uses tools.

    The same floor as on ``/v1/chat/completions`` (the OpenAI Responses API
    minimum, applied to every provider), so the limit and the budget estimate
    never depend on the routed model.

    Args:
        max_tokens: Client ``max_tokens``.
        uses_tools: Whether the request offers tools or replays tool blocks.

    Raises:
        GatewayError: 400 naming ``max_tokens``.
    """
    if uses_tools and max_tokens < MIN_TOOL_OUTPUT_TOKENS:
        raise _invalid(
            f"max_tokens: requests that use tools need at least {MIN_TOOL_OUTPUT_TOKENS} output "
            f"tokens (the OpenAI Responses API minimum, applied to every provider); got "
            f"{max_tokens}."
        )


def _system_text(system: object) -> str:
    if system is None or isinstance(system, str):
        return system or ""
    if not isinstance(system, list):
        raise _invalid("system: Input should be a valid string or a list of text blocks")
    return "\n".join(_block_text(block, f"system.{index}") for index, block in enumerate(system))


def _block_text(block: object, location: str) -> str:
    """Return the text of one ``text`` block; any other block type here is a 400."""
    if not isinstance(block, Mapping):
        raise _invalid(f"{location}: Input should be a valid content block object")
    block_type = block.get("type")
    if block_type is None:
        raise _invalid(f"{location}.type: Field required")
    if block_type != "text":
        raise _unsupported_block(block_type, location)
    for key in block:
        if key not in _TEXT_BLOCK_FIELDS:
            raise _invalid(f"{location}.{key}: Extra inputs are not permitted")
    text = block.get("text")
    if not isinstance(text, str):
        raise _invalid(f"{location}.text: Input should be a valid string")
    if not text.strip():
        raise _invalid(f"{location}.text: text content blocks must contain non-whitespace text")
    return text


def _unsupported_block(block_type: object, location: str) -> GatewayError:
    """Return the 400 for a content block nexus cannot route at ``location``."""
    if block_type in ("tool_use", "tool_result"):
        owner = "assistant" if block_type == "tool_use" else "user"
        return _invalid(
            f"{location}.type: '{block_type}' blocks are only allowed in {owner} messages."
        )
    if block_type in _TOOL_CHANGE_BLOCK_TYPES:
        reason = "mid-conversation tool changes are not supported; send the tools in `tools`"
    elif isinstance(block_type, str) and ("tool" in block_type or block_type.startswith("mcp_")):
        reason = "server tools are not supported; nexus routes client tools only"
    elif block_type in _THINKING_BLOCK_TYPES:
        reason = "nexus does not return or replay extended thinking"
    else:
        reason = "this endpoint routes text only"
    return _invalid(
        f"{location}.type: '{block_type}' content blocks are not supported by nexus "
        f"/v1/messages ({reason}); send 'text' blocks."
    )


def validation_error(errors: Sequence[Any]) -> GatewayError:
    """Convert FastAPI request-validation errors into an Anthropic-style 400.

    Args:
        errors: ``RequestValidationError.errors()`` entries.

    Returns:
        Gateway error whose message starts with the dotted path of the first
        invalid field, like the Anthropic API (``max_tokens: Field required``).
    """
    first = errors[0] if errors and isinstance(errors[0], Mapping) else {}
    if first.get("type") == "json_invalid":
        return _invalid("The request body is not valid JSON.")
    location = list(first.get("loc", ()))
    if location[:1] == ["body"]:
        location = location[1:]
    detail = str(first.get("msg", "invalid request"))
    if not location:
        return _invalid(f"Invalid request body: {detail}")
    return _invalid(f"{'.'.join(str(part) for part in location)}: {detail}")


def _find_stop_sequence(text: str, sequences: Sequence[str], start: int) -> tuple[int, str] | None:
    """Return ``(start index, sequence)`` of the stop sequence that ends first."""
    best: tuple[int, int, str] | None = None
    for sequence in sequences:
        index = text.find(sequence, start)
        if index >= 0 and (best is None or (index + len(sequence), index) < best[:2]):
            best = (index + len(sequence), index, sequence)
    return None if best is None else (best[1], best[2])


class StopSequenceFilter:
    """Enforce ``stop_sequences`` at the gateway for whole texts and streams.

    Adapters cannot ask a provider to stop at custom strings, so nexus cuts the
    output before the stop sequence that the model generated first (the one
    that ends first, as when generation stops). Streamed text is held back by
    ``len(longest stop sequence) - 1`` characters until it can no longer start
    a stop sequence, so clients never receive text that is cut later.
    """

    def __init__(self, stop_sequences: Sequence[str]) -> None:
        """Initialize the filter.

        Args:
            stop_sequences: Client ``stop_sequences`` (may be empty).
        """
        self._sequences = tuple(stop_sequences)
        self._holdback = max((len(sequence) for sequence in self._sequences), default=1) - 1
        self._text = ""
        self._sent = 0
        self.matched: str | None = None

    def feed(self, delta: str) -> str:
        """Add generated text and return the part that is now safe to emit.

        Args:
            delta: Next chunk of generated text.

        Returns:
            Text to emit; empty once a stop sequence matched.
        """
        if self.matched is not None:
            return ""
        self._text += delta
        match = _find_stop_sequence(self._text, self._sequences, self._sent)
        if match is None:
            end = len(self._text) - self._holdback
        else:
            end, self.matched = match
        if end <= self._sent:
            return ""
        visible = self._text[self._sent : end]
        self._sent = end
        return visible

    def flush(self) -> str:
        """Return the held-back text once generation ended without a match.

        Returns:
            Remaining text to emit (empty after a match).
        """
        if self.matched is not None:
            return ""
        visible = self._text[self._sent :]
        self._sent = len(self._text)
        return visible


def apply_stop_sequences(text: str, stop_sequences: Sequence[str]) -> tuple[str, str | None]:
    """Cut a complete output at its first stop sequence.

    Args:
        text: Full routed output.
        stop_sequences: Client ``stop_sequences``.

    Returns:
        ``(visible text, matched stop sequence or None)``.
    """
    stopper = StopSequenceFilter(stop_sequences)
    visible = stopper.feed(text) + stopper.flush()
    return visible, stopper.matched


def stop_reason(
    finish_reason: FinishReason, matched: str | None, called_tools: bool = False
) -> AnthropicStopReason:
    """Map the router finish reason (and a gateway stop-sequence match) to Anthropic.

    Args:
        finish_reason: Normalized provider stop reason.
        matched: Stop sequence that cut the output, if any.
        called_tools: Whether the answer carries ``tool_use`` blocks.

    Returns:
        ``stop_sequence``, ``max_tokens`` (provider hit the cap, even mid tool
        call), ``tool_use`` (the model stopped to call tools), or ``end_turn``.
    """
    if matched is not None:
        return "stop_sequence"
    if finish_reason == "length":
        return "max_tokens"
    return "tool_use" if called_tools else "end_turn"


def new_message_id() -> str:
    """Return a new ``msg_`` identifier."""
    return f"msg_{uuid4().hex}"


def complete_message(
    message_id: str, router_response: RouterResponse, stop_sequences: Sequence[str]
) -> AnthropicMessage:
    """Render a routed completion as an Anthropic ``message``.

    Text comes first, as one ``text`` block (kept even when empty if the model
    called no tool; omitted when only whitespace stands beside calls, so the
    turn replays unchanged), then one ``tool_use`` block per tool call with
    the provider's id. A stop sequence in the text ends the answer there, so
    the calls the model wrote after it are dropped, as a provider stopping at
    the sequence would never have written them.

    Args:
        message_id: ``msg_`` identifier.
        router_response: Routed completion (possibly from the response cache).
        stop_sequences: Client ``stop_sequences`` enforced on the output.

    Returns:
        Message with text and ``tool_use`` blocks, provider-reported usage, and
        the ``nexus`` routing block.

    Raises:
        GatewayError: 502 when a call the model finished has arguments that
            are not a JSON object (see :func:`decodable_tool_calls`).
    """
    text, matched = apply_stop_sequences(router_response.content, stop_sequences)
    calls = [] if matched is not None else router_response.tool_calls
    if not decodable_tool_calls(router_response.model_copy(update={"tool_calls": calls})):
        # Named by position: ids and names come from the model, and a guardrail may block them.
        broken = [json_object(call.function.arguments) is None for call in calls].index(True)
        raise GatewayError(
            502,
            f"the routed model returned a tool call (number {broken + 1} of {len(calls)}) whose "
            "arguments are not a JSON object; nexus does not turn it into a tool_use block. "
            "Retry the request.",
            error_type="server_error",
            code="invalid_tool_arguments",
        )
    content: list[AnthropicTextBlock | AnthropicToolUseBlock] = []
    if text.strip() or not calls:
        content.append(AnthropicTextBlock(text=text))
    content.extend(tool_use_block(call) for call in calls)
    return AnthropicMessage(
        id=message_id,
        model=router_response.model_used,
        content=content,
        stop_reason=stop_reason(router_response.finish_reason, matched, bool(calls)),
        stop_sequence=matched,
        usage=AnthropicUsage.from_router_response(router_response),
        nexus=NexusRoutingMetadata.from_router_response(router_response),
    )


def renders(router_response: RouterResponse, stop_sequences: Sequence[str]) -> bool:
    """Return whether :func:`complete_message` can render ``router_response``.

    A stop sequence in the text drops the answer's calls, so an answer whose
    text matches one renders whatever its calls' arguments are; otherwise every
    call must be decodable (:func:`decodable_tool_calls`).

    Args:
        router_response: Routed completion, possibly from the response cache.
        stop_sequences: The request's ``stop_sequences``.

    Returns:
        ``True`` when rendering it raises no ``invalid_tool_arguments`` error.
    """
    _, matched = apply_stop_sequences(router_response.content, stop_sequences)
    return matched is not None or decodable_tool_calls(router_response)


def decodable_tool_calls(router_response: RouterResponse) -> bool:
    """Return whether every tool call of a routed answer can become a ``tool_use`` block.

    ``input`` must be an object, so a call the model finished with arguments
    that are not a JSON object (including ``NaN`` / ``Infinity`` numbers) is
    undecodable: forwarding ``{}`` would run the tool with other input. A call
    cut off at ``max_tokens`` keeps an empty ``input`` next to
    ``stop_reason: "max_tokens"``.

    Args:
        router_response: Routed completion.

    Returns:
        ``False`` when an undecodable call would reach the client.
    """
    if router_response.finish_reason == "length":
        return True
    return all(
        json_object(call.function.arguments) is not None for call in router_response.tool_calls
    )


def tool_message_events(
    message_id: str, router_response: RouterResponse, stop_sequences: Sequence[str]
) -> list[str]:
    """Render a finished tool-use completion as Anthropic's streaming event sequence.

    The provider call is not streamed: nexus waits for the complete answer,
    then sends ``message_start``, each content block (``content_block_start``,
    deltas, ``content_block_stop``; a ``ping`` follows the first start), then
    ``message_delta`` (stop reason, provider-reported usage, ``nexus`` block)
    and ``message_stop``. A text block streams as one ``text_delta``; a
    ``tool_use`` block starts with an empty ``input`` and carries its input as
    ``input_json_delta`` ``partial_json`` fragments that concatenate to the
    input's JSON.

    Args:
        message_id: ``msg_`` identifier.
        router_response: Completed router response.
        stop_sequences: Client ``stop_sequences`` enforced on the text.

    Returns:
        ``event:``/``data:`` SSE frames.
    """
    message = complete_message(message_id, router_response, stop_sequences)
    start = message.model_copy(
        update={
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": message.usage.model_copy(update={"output_tokens": 0}),
        }
    )
    frames = [
        _sse(
            "message_start",
            {"type": "message_start", "message": start.model_dump(mode="json", exclude={"nexus"})},
        )
    ]
    for index, block in enumerate(message.content):
        if isinstance(block, AnthropicTextBlock):
            opened: dict[str, object] = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": block.text}] if block.text else []
        else:
            opened = {"type": "tool_use", "id": block.id, "name": block.name, "input": {}}
            deltas = [
                {"type": "input_json_delta", "partial_json": fragment}
                for fragment in input_json_chunks(block.input)
            ]
        frames.append(
            _sse(
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": opened},
            )
        )
        if index == 0:
            frames.append(_sse("ping", {"type": "ping"}))
        frames.extend(
            _sse("content_block_delta", {"type": "content_block_delta", "index": index, "delta": d})
            for d in deltas
        )
        frames.append(_sse("content_block_stop", {"type": "content_block_stop", "index": index}))
    delta = {"stop_reason": message.stop_reason, "stop_sequence": message.stop_sequence}
    routing = NexusRoutingMetadata.from_router_response(router_response).model_dump(mode="json")
    frames.append(
        _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": delta,
                "usage": message.usage.model_dump(mode="json"),
                "nexus": routing,
            },
        )
    )
    frames.append(_sse("message_stop", {"type": "message_stop"}))
    return frames


def _sse(event: str, payload: Mapping[str, object]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def _text_delta(text: str) -> str:
    delta = {"type": "text_delta", "text": text}
    return _sse("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta})


async def stream_message_events(
    *,
    message_id: str,
    model: str,
    input_tokens: int,
    first_chunk: tuple[str, str] | None,
    chunks: AsyncGenerator[tuple[str, str], None],
    completed: Sequence[RouterResponse],
    stop_sequences: Sequence[str],
) -> AsyncIterator[str]:
    """Yield Anthropic's streaming event sequence for a routed stream.

    ``message_start`` → ``content_block_start`` → ``ping`` →
    ``content_block_delta``\\* → ``content_block_stop`` → ``message_delta`` →
    ``message_stop``. The caller pulls chunks until the first non-empty one
    before the HTTP response starts, so failures before any output stay real
    HTTP errors; a failure after that ends the stream with one ``error`` event.

    Args:
        message_id: ``msg_`` identifier.
        model: Requested model, reported only if routing never named one.
        input_tokens: Router prompt estimate for ``message_start`` when the
            provider has not reported its count yet; ``message_delta`` carries it.
        first_chunk: First non-empty ``(model, text)`` pair, an empty-text pair
            when the stream finished without text, or ``None``.
        chunks: Remaining router stream; drained fully even after a stop
            sequence matched so usage and spend are recorded.
        completed: Filled by ``NexusRouter.complete_stream(on_complete=...)``.
        stop_sequences: Client ``stop_sequences`` enforced on the stream.

    Yields:
        ``event:``/``data:`` SSE frames.
    """
    usage = AnthropicUsage(input_tokens=input_tokens, output_tokens=0)
    if completed:
        # The router already has the provider's counts for an answer it received whole.
        model = completed[-1].model_used
        usage = AnthropicUsage.from_router_response(completed[-1])
        usage.output_tokens = 0
    elif first_chunk is not None:
        model = first_chunk[0]
    stopper = StopSequenceFilter(stop_sequences)
    start = AnthropicMessage(id=message_id, model=model, usage=usage)
    try:
        message = start.model_dump(mode="json", exclude={"nexus"})
        yield _sse("message_start", {"type": "message_start", "message": message})
        block = AnthropicTextBlock(text="").model_dump(mode="json")
        yield _sse(
            "content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": block},
        )
        yield _sse("ping", {"type": "ping"})
        try:
            if first_chunk is not None and (text := stopper.feed(first_chunk[1])):
                yield _text_delta(text)
            async for _, delta in chunks:
                if text := stopper.feed(delta):
                    yield _text_delta(text)
            if not completed:
                raise RoutingFailedError("stream ended without a routed response")
        except ROUTING_ERRORS as exception:
            yield _sse("error", routing_error(exception).to_anthropic_body())
            return
        if text := stopper.flush():
            yield _text_delta(text)
        final = completed[-1]
        yield _sse("content_block_stop", {"type": "content_block_stop", "index": 0})
        yield _sse(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": stop_reason(final.finish_reason, stopper.matched),
                    "stop_sequence": stopper.matched,
                },
                "usage": AnthropicUsage.from_router_response(final).model_dump(mode="json"),
                "nexus": NexusRoutingMetadata.from_router_response(final).model_dump(mode="json"),
            },
        )
        yield _sse("message_stop", {"type": "message_stop"})
    finally:
        await chunks.aclose()
