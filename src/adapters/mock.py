"""Deterministic provider adapter for tests and demos."""

import hashlib
import json
import math
import re
from collections.abc import AsyncIterator, Sequence
from datetime import datetime

from adapters.base import BaseProviderAdapter, IndexedVector, ProviderEmbeddings, ProviderError
from adapters.tool_calls import JsonObject, request_seed, stable_call_id
from router.response_format import ResponseFormat
from router.schemas import ChatMessage, ProviderResponse, ToolCall, ToolCallFunction, ToolConfig

_RESULT_PREVIEW_CHARS = 120
# Vector lengths of the real models, so offline answers have the size callers will store.
_EMBEDDING_DIMENSIONS = {"text-embedding-3-small": 1536, "text-embedding-ada-002": 1536}
_DEFAULT_EMBEDDING_DIMENSIONS = 3072
_MAX_EXAMPLE_CHARS = 64 * 1024
_MAX_EXAMPLE_DEPTH = 64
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

    A text answer to a request with images names their types and sizes, and the reported
    input tokens include ``ImageInput.token_bound``. The mock named ``google`` takes no GIF.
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
        input_tokens = max(1, len(prompt) // 4) + sum(
            image.token_bound for message in messages for image in message.images
        )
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
            content, output_tokens, truncated = _mock_json(content, response_format, max_tokens)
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

    async def embed(
        self, model: str, texts: Sequence[str], dimensions: int | None = None
    ) -> ProviderEmbeddings:
        """Return deterministic unit vectors that reflect shared words, not meaning."""
        if self._fail:
            raise ProviderError(f"mock provider failed: {self.provider_name}")
        size = dimensions or _EMBEDDING_DIMENSIONS.get(model, _DEFAULT_EMBEDDING_DIMENSIONS)
        return ProviderEmbeddings(
            vectors=tuple(
                IndexedVector(index=index, values=_mock_vector(model, text, size))
                for index, text in enumerate(texts)
            ),
            input_tokens=sum(max(1, len(text) // 4) for text in texts),
        )

    def supports_response_format(self, model: str, format_type: str) -> bool:
        """Return whether the provider this mock stands in for offers the format."""
        del model
        if format_type == "json_object":
            return self.provider_name != "anthropic"
        return format_type == "json_schema"

    def supports_image_input(self, model: str, mime_type: str) -> bool:
        """Return whether the provider this mock stands in for reads the image type."""
        del model
        return self.provider_name != "google" or mime_type != "image/gif"

    def estimate_cost(
        self, model: str, input_tokens: int, output_tokens: int, *, at: datetime | None = None
    ) -> float:
        """Estimate mock completion cost: one flat rate for every model and instant."""
        return ((input_tokens + output_tokens) / 1000.0) * 0.001

    async def health_check(self) -> bool:
        """Return mock provider health."""
        return not self._fail


def _mock_vector(model: str, text: str, size: int) -> tuple[float, ...]:
    """Hash each word of ``text`` to a signed position and scale to unit length.

    The model name is part of every hash, so vectors of different models are
    unrelated, as they are with real providers.
    """
    values = [0.0] * size
    for word in re.findall(r"\w+", text.lower()) or [text]:
        digest = hashlib.sha256(f"{model}\n{word}".encode()).digest()
        values[int.from_bytes(digest[:8], "big") % size] += 1.0 if digest[8] % 2 else -1.0
    norm = math.hypot(*values)
    if norm == 0.0:
        values[0] = norm = 1.0
    return tuple(value / norm for value in values)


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


def _mock_json(
    answer: str, response_format: ResponseFormat, max_tokens: int
) -> tuple[str, int, bool]:
    """Return the mock's JSON answer, its output tokens, and whether it was cut short.

    Raises:
        ProviderError: With HTTP 400 when no example can be built. The schema comes
            from the client, so it must never count as a provider failure.
    """
    max_chars = min(max_tokens * 4, _MAX_EXAMPLE_CHARS)
    complete = True
    if response_format.json_schema is None:
        content = json.dumps({"answer": answer})
    else:
        example = _SchemaExample(response_format.json_schema.definition, max_chars)
        try:
            content = json.dumps(example.build())
        except Exception as error:
            raise ProviderError(
                f"the mock cannot build an example for this schema ({type(error).__name__})",
                status_code=400,
            ) from error
        complete = example.complete
    if not complete or len(content) > max_chars:
        # Always drop something, so that a cut answer never parses as a whole one.
        content = content[: min(max_chars, len(content) - 1)]
        complete = False
    return content, math.ceil(len(content) / 4), not complete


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
    return _SchemaExample(schema, _MAX_EXAMPLE_CHARS).build()


class _SchemaExample:
    """Example of a schema, expanded until it reaches ``max_chars`` or the depth limit.

    ``complete`` turns ``False`` when a limit stopped the expansion. A few bytes of
    schema can ask for gigabytes (``minItems``) or for thousands of nested levels
    (a chain of ``$ref``), so both are bounded while expanding.
    """

    def __init__(self, root: JsonObject, max_chars: int) -> None:
        self._root = root
        self._chars_left = max_chars
        self.complete = True

    def build(self) -> object:
        """Return the example of the root schema."""
        return self._value("answer", self._root, frozenset(), 0)

    def _spend(self, value: object) -> None:
        self._chars_left -= len(json.dumps(value))
        if self._chars_left < 0:
            self.complete = False

    def _value(self, name: str, node: object, open_refs: frozenset[str], depth: int) -> object:
        """Return an example of ``node``; ``null`` where a recursive schema has to stop."""
        if depth > _MAX_EXAMPLE_DEPTH:
            self.complete = False
        if not self.complete:
            return None
        while isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                node = None if ref in open_refs else self._target(ref)
                if node is None:
                    self._spend(None)
                    return None
                open_refs |= {ref}
                continue
            branch = _first_branch(node, open_refs)
            if branch is None:
                break
            node = branch
        kind = node.get("type") if isinstance(node, dict) else None
        if isinstance(kind, list):
            kind = next((entry for entry in kind if entry != "null"), "null")
        fixed = isinstance(node, dict) and any(
            keyword in node for keyword in ("const", "enum", "default", "examples")
        )
        if isinstance(node, dict) and not fixed:
            if kind == "object" or "properties" in node:
                return self._object(node, open_refs, depth)
            if kind == "array":
                return self._array(name, node, open_refs, depth)
        value = _scalar_example(name, node, kind)
        self._spend(value)
        return value

    def _object(self, node: JsonObject, open_refs: frozenset[str], depth: int) -> JsonObject:
        self._spend({})
        properties = node.get("properties")
        if not isinstance(properties, dict):
            return {}
        required = node.get("required")
        names = required if isinstance(required, list) and required else list(properties)
        result: JsonObject = {}
        for name, schema in properties.items():
            if name in names and self.complete:
                self._spend(name)
                result[name] = self._value(name, schema, open_refs, depth + 1)
        return result

    def _array(
        self, name: str, node: JsonObject, open_refs: frozenset[str], depth: int
    ) -> list[object]:
        self._spend([])
        count = node.get("minItems")
        count = count if isinstance(count, int) else 1
        items = node.get("items")
        if isinstance(items, dict) and items.get("$ref") in open_refs:
            return []
        result: list[object] = []
        while len(result) < count and self.complete:
            result.append(self._value(name, items, open_refs, depth + 1))
        return result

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


def _scalar_example(name: str, node: object, kind: object) -> object:
    """Return an example for a node without object, array, reference, or branches."""
    if not isinstance(node, dict):
        return f"mock-{name}"
    if any(keyword in node for keyword in ("const", "enum", "default", "examples")):
        return _example_value(name, node)
    if kind in {"integer", "number"}:
        return _example_number(node, integer=kind == "integer")
    if kind == "string" and node.get("format") in _FORMAT_EXAMPLES:
        return _FORMAT_EXAMPLES[str(node["format"])]
    return _example_value(name, {"type": kind})


def _first_branch(node: JsonObject, open_refs: frozenset[str]) -> object:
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
    """Return the mock text answer: tool results the conversation ends with, or its images."""
    results = _trailing_tool_results(messages)
    images = [image for message in messages for image in message.images]
    if images and not results:
        seen = ", ".join(f"{image.mime_type} {image.width}x{image.height}" for image in images)
        return f"[{model}] answer about {len(images)} image(s): {seen}"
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
