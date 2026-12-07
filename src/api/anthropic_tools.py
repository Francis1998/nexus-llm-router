"""Anthropic Messages tool use on ``POST /v1/messages``: tool definitions and output blocks.

Client tools (``tools`` and ``tool_choice``) are translated into the
provider-neutral :class:`router.schemas.ToolConfig` that ``/v1/chat/completions``
routes, so every adapter, the capability gate, and the audit trail work
unchanged; :mod:`api.anthropic_messages` translates the ``tool_use`` and
``tool_result`` blocks of the conversation. Routed tool calls come back as
``tool_use`` content blocks carrying the provider's ids, which clients echo
verbatim (a Gemini id may carry a thought signature). Nexus never executes a
tool. Errors are Anthropic-style 400s whose messages name indices, ids, and tool
names, never tool inputs or results.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from api.errors import GatewayError
from api.schemas import AnthropicToolUseBlock, MessageCountTokensRequest
from router.schemas import (
    MAX_TOOLS,
    TOOL_NAME_PATTERN,
    NamedToolChoice,
    ToolCall,
    ToolChoice,
    ToolChoiceFunction,
    ToolConfig,
    ToolDefinition,
)

_TOOL_NAME = re.compile(TOOL_NAME_PATTERN)
# ``cache_control`` and ``eager_input_streaming`` are delivery hints: accepted and ignored.
_TOOL_FIELDS = frozenset(
    {"type", "name", "description", "input_schema", "cache_control", "eager_input_streaming"}
)
# Anthropic tool fields nexus cannot honor, accepted only at their default values.
_DEFAULT_ONLY_TOOL_FIELDS: dict[str, tuple[object, ...]] = {
    "strict": (None, False),
    "defer_loading": (None, False),
    "input_examples": (None,),
    "allowed_callers": (None, ["direct"]),
}
_CHOICE_FIELDS = {
    "auto": frozenset({"type", "disable_parallel_tool_use"}),
    "any": frozenset({"type", "disable_parallel_tool_use"}),
    "tool": frozenset({"type", "name", "disable_parallel_tool_use"}),
    "none": frozenset({"type"}),
}
_ROUTER_CHOICES: dict[str, ToolChoice] = {"auto": "auto", "any": "required", "none": "none"}
# Server (Anthropic-hosted) tool families, matched on the versioned ``type`` prefix.
_SERVER_TOOL_KINDS = (
    ("web_search", "web search"),
    ("web_fetch", "web fetch"),
    ("code_execution", "code execution"),
    ("computer", "computer use"),
    ("bash", "bash"),
    ("text_editor", "text editor"),
    ("memory", "memory"),
    ("tool_search", "tool search"),
    ("mcp", "MCP toolset"),
)
INPUT_JSON_CHUNK_CHARS = 64
"""Largest ``partial_json`` fragment of a synthesized ``input_json_delta`` event."""


def _invalid(message: str) -> GatewayError:
    return GatewayError(400, message)


def server_tool_kind(tool_type: str) -> str:
    """Return a readable name for an Anthropic server tool ``type`` such as ``web_search_20250305``.

    Args:
        tool_type: ``tools[].type`` value other than ``custom``.

    Returns:
        The tool family (``web search``, ``code execution``, ...) or ``server tool``.
    """
    for prefix, kind in _SERVER_TOOL_KINDS:
        if tool_type.startswith(prefix):
            return kind
    return "server tool"


def tool_config(payload: MessageCountTokensRequest) -> ToolConfig | None:
    """Validate ``tools`` and ``tool_choice`` and translate them for the router.

    Only client (``custom``) tools are routed: server tools (web search, code
    execution, computer use, bash, text editor, ...) are rejected, with
    Anthropic's ``Input tag '<type>'`` wording so clients that drop a rejected
    tool type and retry (Claude Code does) recognize it. ``tool_choice``
    ``auto`` / ``none`` without tools is accepted and has no effect, as before.

    Args:
        payload: Parsed ``/v1/messages`` or ``/v1/messages/count_tokens`` body.

    Returns:
        The router tool settings, or ``None`` when the request offers no tools.

    Raises:
        GatewayError: 400 whose message starts with the offending field.
    """
    tools = [_tool_definition(tool, index) for index, tool in enumerate(payload.tools or ())]
    if len(tools) > MAX_TOOLS:
        raise _invalid(f"tools: nexus accepts at most {MAX_TOOLS} tools; got {len(tools)}.")
    names = [tool.function.name for tool in tools]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise _invalid(f"tools: Tool names must be unique; duplicated: {', '.join(duplicates)}.")
    choice, parallel = _tool_choice(payload.tool_choice, names)
    if not tools:
        return None
    return ToolConfig(tools=tuple(tools), tool_choice=choice, parallel_tool_calls=parallel)


def _tool_definition(tool: Mapping[str, Any], index: int) -> ToolDefinition:
    """Validate one ``tools`` entry and return it as a router function tool."""
    location = f"tools.{index}"
    # The Anthropic SDK's ToolParam.type is nullable: null means a client tool.
    tool_type = tool.get("type")
    if tool_type is None:
        tool_type = "custom"
    if not isinstance(tool_type, str):
        raise _invalid(f"{location}.type: Input should be a valid string")
    if tool_type != "custom":
        raise _invalid(
            f"{location}.type: Input tag '{tool_type}' found using 'type' does not match any of "
            f"the expected tags: 'custom'. '{tool_type}' is an Anthropic server tool "
            f"({server_tool_kind(tool_type)}); nexus /v1/messages routes client tools only, so "
            "server tools (web search, web fetch, code execution, computer use, bash, text "
            "editor, memory, tool search, MCP toolsets) are not supported."
        )
    for key, value in tool.items():
        if key in _DEFAULT_ONLY_TOOL_FIELDS:
            if value not in _DEFAULT_ONLY_TOOL_FIELDS[key]:
                raise _invalid(
                    f"{location}.{key}: `{key}` is not supported by nexus /v1/messages (strict "
                    "tool use, tool search, input examples, and programmatic tool calling are "
                    "not routed); omit it."
                )
        elif key not in _TOOL_FIELDS:
            raise _invalid(f"{location}.{key}: Extra inputs are not permitted")
    name = tool.get("name")
    if name is None:
        raise _invalid(f"{location}.name: Field required")
    if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
        raise _invalid(f"{location}.name: String should match pattern '{TOOL_NAME_PATTERN}'")
    description = tool.get("description")
    if description is not None and not isinstance(description, str):
        raise _invalid(f"{location}.description: Input should be a valid string")
    schema = tool.get("input_schema")
    if schema is None:
        raise _invalid(f"{location}.input_schema: Field required")
    if not isinstance(schema, Mapping):
        raise _invalid(f"{location}.input_schema: Input should be a valid dictionary")
    if schema.get("type") != "object":
        raise _invalid(f"{location}.input_schema.type: Input should be 'object'")
    function = {"name": name, "description": description, "parameters": dict(schema)}
    return ToolDefinition.model_validate({"type": "function", "function": function})


def _tool_choice(
    choice: Mapping[str, Any] | None, names: list[str]
) -> tuple[ToolChoice | None, bool | None]:
    """Return the router ``tool_choice`` and ``parallel_tool_calls`` for Anthropic ``tool_choice``.

    ``any`` becomes ``required`` and ``{"type": "tool", "name": ...}`` a named
    choice; ``disable_parallel_tool_use: true`` becomes ``parallel_tool_calls:
    false`` (``false`` or absent keeps the provider default, which allows
    parallel calls).
    """
    if choice is None:
        return None, None
    choice_type = choice.get("type")
    if choice_type is None:
        raise _invalid("tool_choice.type: Field required")
    if not isinstance(choice_type, str) or choice_type not in _CHOICE_FIELDS:
        raise _invalid(
            f"tool_choice: Input tag '{choice_type}' found using 'type' does not match any of "
            "the expected tags: 'auto', 'any', 'tool', 'none'"
        )
    for key in choice:
        if key not in _CHOICE_FIELDS[choice_type]:
            raise _invalid(f"tool_choice.{key}: Extra inputs are not permitted")
    disable_parallel = choice.get("disable_parallel_tool_use")
    if disable_parallel is not None and not isinstance(disable_parallel, bool):
        raise _invalid("tool_choice.disable_parallel_tool_use: Input should be a valid boolean")
    router_choice: ToolChoice
    if choice_type == "tool":
        name = choice.get("name")
        if name is None:
            raise _invalid("tool_choice.name: Field required")
        if not isinstance(name, str) or name not in names:
            raise _invalid(f"tool_choice.name: tool '{name}' is not defined in `tools`.")
        router_choice = NamedToolChoice(function=ToolChoiceFunction(name=name))
    else:
        if choice_type == "any" and not names:
            raise _invalid(
                "tool_choice.type: 'any' requires at least one tool in `tools`; send tools or "
                "drop `tool_choice`."
            )
        router_choice = _ROUTER_CHOICES[choice_type]
    return router_choice, (False if disable_parallel else None)


def json_object(text: str) -> dict[str, Any] | None:
    """Decode ``text`` as a JSON object (RFC 8259), or return ``None``.

    Stricter than ``json.loads``: ``NaN``, ``Infinity``, and numbers that
    overflow to infinity are not JSON, so they make the document invalid instead
    of becoming floats that serialize as ``null`` or as invalid JSON.

    Args:
        text: JSON-encoded tool arguments.

    Returns:
        The decoded object, or ``None`` when ``text`` is not a JSON object.
    """
    try:
        decoded = json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _reject_constant(name: str) -> float:
    raise ValueError(f"{name} is not a JSON number")


def _finite_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError(f"{literal} is out of range")
    return value


def tool_use_block(call: ToolCall) -> AnthropicToolUseBlock:
    """Render a routed tool call as an Anthropic ``tool_use`` content block.

    Args:
        call: Tool call from the routed response; its id is returned verbatim.

    Returns:
        The block, with ``input`` decoded from the call's JSON arguments
        (``{}`` when a call cut off at ``max_tokens`` left them incomplete or
        not a JSON object; finished calls are checked by
        :func:`api.anthropic_messages.decodable_tool_calls` first).
    """
    decoded = json_object(call.function.arguments)
    return AnthropicToolUseBlock(
        id=call.id, name=call.function.name, input={} if decoded is None else decoded
    )


def input_json_chunks(tool_input: Mapping[str, object]) -> list[str]:
    """Split a tool input into the ``partial_json`` fragments of ``input_json_delta`` events.

    Fragments hold at most ``INPUT_JSON_CHUNK_CHARS`` characters and never split
    an escape sequence, so every prefix a client accumulates is valid partial JSON.

    Args:
        tool_input: Decoded ``tool_use`` input.

    Returns:
        Fragments whose concatenation is the input's JSON encoding.
    """
    text = json.dumps(tool_input, ensure_ascii=False)
    unsafe: set[int] = set()
    position = 0
    while position < len(text):
        if text[position] == "\\":
            end = position + (6 if text[position + 1 : position + 2] == "u" else 2)
            unsafe.update(range(position + 1, end))
            position = end
        else:
            position += 1
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + INPUT_JSON_CHUNK_CHARS, len(text))
        while end in unsafe:
            end += 1
        chunks.append(text[start:end])
        start = end
    return chunks
