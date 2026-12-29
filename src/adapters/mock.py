"""Deterministic provider adapter for tests and demos."""

import json
import math
from collections.abc import AsyncIterator
from datetime import datetime

from adapters.base import BaseProviderAdapter, ProviderError
from adapters.tool_calls import JsonObject, request_seed, stable_call_id
from router.response_format import ResponseFormat
from router.schemas import ChatMessage, ProviderResponse, ToolCall, ToolCallFunction, ToolConfig

_RESULT_PREVIEW_CHARS = 120
_MAX_EXAMPLE_NODES = 2_000
_FORMAT_EXAMPLES = {
    "date": "2026-01-01",
    "date-time": "2026-01-01T00:00:00Z",
    "email": "mock@example.com",
    "time": "00:00:00Z",
    "uri": "https://example.com/mock",
    "uuid": "00000000-0000-4000-8000-000000000000",
}


class MockProviderAdapter(BaseProviderAdapter):
    """In-memory provider adapter with configurable failures.

    Tool calling is emulated deterministically, so tests and demos run the
    whole round trip offline. When tools are offered and ``tool_choice`` is
    not ``"none"``, the mock calls the function a named ``tool_choice`` forces,
    otherwise the first declared tool, with arguments built from its JSON
    Schema (see :func:`schema_example_arguments`). With ``tool_choice: "auto"``
    a conversation that ends with tool results gets a text answer quoting them
    instead (system messages after the results, and text sent in the same turn
    as them, do not change that). Like every adapter, the mock never executes a
    tool.

    A text answer to a request with a ``response_format`` is JSON: an example
    built from the schema (see :func:`schema_example`), or a small object for
    ``json_object``. Its length sets the reported output tokens, and a smaller
    ``max_tokens`` cuts it short, as at a real provider. The mock named ``anthropic`` offers no
    ``json_object``, like the real one.
    """

    def __init__(self, provider_name: str, fail: bool = False, output_tokens: int = 16) -> None:
        """Initialize mock adapter.

        Args:
            provider_name: Provider name returned by the adapter.
            fail: Whether calls should fail.
            output_tokens: Length of the mock answer in tokens; a smaller
                ``max_tokens`` truncates it and reports ``finish_reason="length"``.
        """
        self.provider_name = provider_name
        self._fail = fail
        self._output_tokens = output_tokens

    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        """Return a deterministic mock completion (or tool call)."""
        if self._fail:
            raise ProviderError(f"mock provider failed: {self.provider_name}")
        prompt = "\n".join(message.content for message in messages)
        input_tokens = max(1, len(prompt) // 4)
        output_tokens = min(max_tokens, self._output_tokens)
        truncated = max_tokens < self._output_tokens
        tool_calls = _emulated_tool_calls(model, messages, tool_config)
        if tool_calls:
            return ProviderResponse(
                content="",
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=self.estimate_cost(model, input_tokens, output_tokens),
                finish_reason="length" if truncated else "tool_calls",
                tool_calls=tool_calls,
            )
        content = _mock_answer(model, messages)
        if response_format is not None:
            content = _mock_json(content, response_format)
            needed_tokens = math.ceil(len(content) / 4)
            truncated = max_tokens < needed_tokens
            output_tokens = min(max_tokens, needed_tokens)
            content = content[: output_tokens * 4]
        return ProviderResponse(
            content=content,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=self.estimate_cost(model, input_tokens, output_tokens),
            finish_reason="length" if truncated else "stop",
        )

    async def stream(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> AsyncIterator[str | ProviderResponse]:
        """Stream deterministic mock chunks, then the final response."""
        response = await self._complete_once(
            model, messages, max_tokens, tool_config, response_format
        )
        # Split into a few chunks so SSE clients exercise multi-frame parsing.
        words = response.content.split(" ")
        for index, word in enumerate(words):
            suffix = " " if index < len(words) - 1 else ""
            yield f"{word}{suffix}"
        yield response

    def supports_response_format(self, model: str, format_type: str) -> bool:
        """Return whether the provider this mock stands in for offers the format."""
        del model
        if format_type == "json_object":
            return self.provider_name != "anthropic"
        return format_type == "json_schema"

    def estimate_cost(
        self, model: str, input_tokens: int, output_tokens: int, *, at: datetime | None = None
    ) -> float:
        """Estimate mock completion cost: one flat rate for every model and instant."""
        return ((input_tokens + output_tokens) / 1000.0) * 0.001

    async def health_check(self) -> bool:
        """Return mock provider health."""
        return not self._fail


def _emulated_tool_calls(
    model: str, messages: list[ChatMessage], tool_config: ToolConfig | None
) -> list[ToolCall]:
    """Return the single tool call the mock makes for this turn (none for a text answer)."""
    if tool_config is None or tool_config.tool_choice == "none":
        return []
    must_call = tool_config.tool_choice == "required" or tool_config.forced_function is not None
    if not must_call and _trailing_tool_results(messages):
        return []
    name = tool_config.forced_function or tool_config.tools[0].function.name
    function = next(tool.function for tool in tool_config.tools if tool.function.name == name)
    arguments = json.dumps(schema_example_arguments(function.parameters_schema()))
    seed = request_seed(
        {"model": model, "messages": [message.model_dump(mode="json") for message in messages]}
    )
    return [
        ToolCall(
            id=stable_call_id(seed, 0, name, arguments),
            function=ToolCallFunction(name=name, arguments=arguments),
        )
    ]


def schema_example_arguments(schema: JsonObject) -> JsonObject:
    """Build deterministic example arguments for an object JSON Schema.

    Every ``required`` property is filled (every declared property when the
    schema lists none as required) with the first of its ``const``, ``enum``,
    ``default``, or ``examples`` values, else a placeholder for its ``type``:
    ``"mock-<name>"`` for strings, the ``minimum`` (or 1) for numbers, ``true``,
    ``[]``, or a nested object.

    Args:
        schema: ``tools[].function.parameters``.

    Returns:
        Arguments object.
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    required = schema.get("required")
    names = (
        [name for name in required if name in properties]
        if isinstance(required, list) and required
        else list(properties)
    )
    return {str(name): _example_value(str(name), properties[name]) for name in names}


def _example_value(name: str, schema: object) -> object:
    """Return a deterministic example value for one property schema."""
    if not isinstance(schema, dict):
        return f"mock-{name}"
    if "const" in schema:
        return schema["const"]
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    if "default" in schema:
        return schema["default"]
    examples = schema.get("examples")
    if isinstance(examples, list) and examples:
        return examples[0]
    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        schema_type = next((kind for kind in schema_type if kind != "null"), None)
    if schema_type in {"integer", "number"}:
        minimum = schema.get("minimum")
        return minimum if isinstance(minimum, int | float) else 1
    if schema_type == "boolean":
        return True
    if schema_type == "array":
        return []
    if schema_type == "object":
        return schema_example_arguments(schema)
    if schema_type == "null":
        return None
    return f"mock-{name}"


def _mock_json(answer: str, response_format: ResponseFormat) -> str:
    """Return the mock's JSON answer for a response format."""
    if response_format.json_schema is None:
        return json.dumps({"answer": answer})
    return json.dumps(schema_example(response_format.json_schema.definition))


def schema_example(schema: JsonObject) -> object:
    """Build a deterministic value that fits a simple response schema.

    Unlike :func:`schema_example_arguments` it follows local ``$ref``, takes the
    first non-null ``anyOf`` / ``oneOf`` branch, fills ``minItems``, and respects
    inclusive and exclusive number bounds, which covers what pydantic and zod
    generate for ordinary models. It ignores ``pattern`` and string lengths.

    Args:
        schema: Root JSON Schema.

    Returns:
        A JSON-serializable value.
    """
    return _SchemaExample(schema).value("answer", schema, ())


class _SchemaExample:
    """Example generation with the root schema (for ``$ref``) and a size budget."""

    def __init__(self, root: JsonObject) -> None:
        self._root = root
        self._nodes_left = _MAX_EXAMPLE_NODES

    def value(self, name: str, node: object, open_refs: tuple[str, ...]) -> object:
        """Return an example of ``node``; ``null`` where a recursive schema has to stop."""
        self._nodes_left -= 1
        if self._nodes_left < 0:
            return None
        if not isinstance(node, dict):
            return f"mock-{name}"
        ref = node.get("$ref")
        if isinstance(ref, str):
            target = self._target(ref)
            if target is None or ref in open_refs:
                return None
            return self.value(name, target, (*open_refs, ref))
        branch = _first_branch(node, open_refs)
        if branch is not None:
            return self.value(name, branch, open_refs)
        if not {"const", "enum", "default", "examples"}.isdisjoint(node):
            return _example_value(name, node)
        kind = node.get("type")
        if isinstance(kind, list):
            kind = next((entry for entry in kind if entry != "null"), "null")
        if kind == "object" or "properties" in node:
            return self._object(node, open_refs)
        if kind == "array":
            count = node.get("minItems")
            count = count if isinstance(count, int) else 1
            items = node.get("items")
            if not count or self._recurses(items, open_refs):
                return []
            return [
                self.value(name, items, open_refs) for _ in range(min(count, self._nodes_left + 1))
            ]
        if kind in {"integer", "number"}:
            return _example_number(node, integer=kind == "integer")
        if kind == "string" and node.get("format") in _FORMAT_EXAMPLES:
            return _FORMAT_EXAMPLES[str(node["format"])]
        return _example_value(name, {"type": kind})

    def _object(self, node: JsonObject, open_refs: tuple[str, ...]) -> JsonObject:
        properties = node.get("properties")
        if not isinstance(properties, dict):
            return {}
        required = node.get("required")
        names = required if isinstance(required, list) and required else list(properties)
        return {
            str(name): self.value(str(name), properties[name], open_refs)
            for name in properties
            if name in names
        }

    def _target(self, ref: str) -> object:
        """Return the schema a local ``#/...`` reference points at (``None`` if missing)."""
        if not ref.startswith("#"):
            return None
        node: object = self._root
        for part in ref.removeprefix("#").split("/")[1:]:
            node = (
                node.get(part.replace("~1", "/").replace("~0", "~"))
                if isinstance(node, dict)
                else None
            )
        return node

    @staticmethod
    def _recurses(items: object, open_refs: tuple[str, ...]) -> bool:
        return isinstance(items, dict) and items.get("$ref") in open_refs


def _first_branch(node: JsonObject, open_refs: tuple[str, ...]) -> object:
    """Return the ``anyOf`` / ``oneOf`` / single ``allOf`` branch to follow, if any."""
    for keyword in ("anyOf", "oneOf", "allOf"):
        branches = node.get(keyword)
        if not isinstance(branches, list) or not branches:
            continue
        for branch in branches:
            if not isinstance(branch, dict):
                continue
            if branch.get("type") != "null" and branch.get("$ref") not in open_refs:
                return branch
        return branches[-1]
    return None


def _example_number(node: JsonObject, *, integer: bool) -> int | float:
    """Return a number inside the node's inclusive and exclusive bounds."""

    def bound(keyword: str) -> int | float | None:
        value = node.get(keyword)
        return value if isinstance(value, int | float) else None

    minimum, above = bound("minimum"), bound("exclusiveMinimum")
    maximum, below = bound("maximum"), bound("exclusiveMaximum")
    if integer:
        minimum = None if minimum is None else math.ceil(minimum)
        above = None if above is None else math.floor(above)
        maximum = None if maximum is None else math.floor(maximum)
        below = None if below is None else math.ceil(below)
    lows = [value for value in (minimum, above) if value is not None]
    highs = [value for value in (maximum, below) if value is not None]
    if not lows:
        return min(1, min(highs) - 1) if highs else 1
    low = max(lows)
    if low != above:
        return low
    if integer or not highs:
        return low + 1
    return (low + min(highs)) / 2


def _mock_answer(model: str, messages: list[ChatMessage]) -> str:
    """Return the mock text answer, quoting the tool results the conversation ends with."""
    results = _trailing_tool_results(messages)
    if not results:
        return f"[{model}] routed response"
    summary = "; ".join(f"{name} returned {preview}" for name, preview in results)
    return f"[{model}] answer from tool results: {summary}"


def _trailing_tool_results(messages: list[ChatMessage]) -> list[tuple[str, str]]:
    """Return ``(function name, result preview)`` for the tool messages ending the conversation.

    System messages after the results (reminders a client such as Claude Code
    appends after a ``tool_result`` turn) do not hide them, nor does one user
    message right after them: an Anthropic user turn that carries
    ``tool_result`` blocks and then text arrives as tool messages plus that text.
    """
    names_by_id = {
        call.id: call.function.name for message in messages for call in message.tool_calls or ()
    }
    end = len(messages)
    while end and messages[end - 1].role == "system":
        end -= 1
    if end >= 2 and messages[end - 1].role == "user" and messages[end - 2].role == "tool":
        end -= 1
    results: list[tuple[str, str]] = []
    for message in reversed(messages[:end]):
        if message.role != "tool":
            break
        preview = " ".join(message.content.split())
        if len(preview) > _RESULT_PREVIEW_CHARS:
            preview = preview[: _RESULT_PREVIEW_CHARS - 3] + "..."
        results.append((names_by_id.get(message.tool_call_id or "", "tool"), preview))
    return results[::-1]
