"""OpenAI ``response_format``: the shape a completion's text must have.

The model below is provider-neutral. Adapters translate it to their provider's
own field, and refuse a mode the provider does not offer.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictBool, model_validator

SCHEMA_NAME_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"
"""Schema names OpenAI accepts."""

MAX_RESPONSE_FORMAT_BYTES = 64 * 1024
"""Largest serialized ``response_format`` (UTF-8 JSON, about 16K estimated tokens)."""

MAX_SCHEMA_DEPTH = 64
"""Most JSON objects and arrays nested inside each other in a schema.

One level of object nesting takes two (``properties`` and the property) and an
array of objects three, so OpenAI's own limit of 10 schema levels fits.
"""

ResponseFormatType = Literal["text", "json_object", "json_schema"]


class JsonSchemaFormat(BaseModel):
    """OpenAI ``response_format.json_schema``; unknown fields are refused.

    ``strict`` stays ``None`` when the client omitted it, so the provider's
    default applies.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=SCHEMA_NAME_PATTERN)
    description: str | None = None
    definition: dict[str, Any] = Field(alias="schema")
    strict: StrictBool | None = None

    @model_validator(mode="after")
    def _check_definition(self) -> JsonSchemaFormat:
        """Refuse schemas that are not object schemas or that nest too deeply."""
        if self.definition.get("type") != "object":
            # OpenAI requires an object root, so anything else would fail or
            # succeed depending on the routed provider.
            raise ValueError('schema must be a JSON Schema object with "type": "object"')
        if _nests_deeper_than(self.definition, MAX_SCHEMA_DEPTH):
            raise ValueError(f"schema nests more than {MAX_SCHEMA_DEPTH} objects and arrays")
        return self

    def described_schema(self) -> dict[str, Any]:
        """Return the schema, carrying ``description`` when it has none of its own.

        For providers that take only a schema: the description tells the model
        what the format is for.
        """
        if not self.description or "description" in self.definition:
            return self.definition
        return {**self.definition, "description": self.description}


class ResponseFormat(BaseModel):
    """Validated OpenAI ``response_format``; unknown fields are refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: ResponseFormatType
    json_schema: JsonSchemaFormat | None = None

    @model_validator(mode="after")
    def _check_shape(self) -> ResponseFormat:
        """Require ``json_schema`` exactly for that type, and bound the serialized size."""
        if self.type == "json_schema" and self.json_schema is None:
            raise ValueError("type 'json_schema' needs a 'json_schema' object")
        if self.type != "json_schema" and self.json_schema is not None:
            raise ValueError(f"'json_schema' cannot be sent with type '{self.type}'")
        try:
            size = len(self.canonical_json().encode("utf-8"))
        except ValueError:
            # NaN, Infinity, and 1e999 parse in Python but are not JSON: no provider
            # request could carry them.
            raise ValueError("schema holds a number that JSON cannot represent") from None
        if size > MAX_RESPONSE_FORMAT_BYTES:
            raise ValueError(
                f"it takes {size} bytes as JSON; the limit is {MAX_RESPONSE_FORMAT_BYTES}"
            )
        return self

    def to_openai(self) -> dict[str, Any]:
        """Return the OpenAI Chat Completions object with only the fields the client set."""
        if self.json_schema is None:
            return {"type": self.type}
        body: dict[str, Any] = {"name": self.json_schema.name}
        if self.json_schema.description is not None:
            body["description"] = self.json_schema.description
        body["schema"] = self.json_schema.definition
        if self.json_schema.strict is not None:
            body["strict"] = self.json_schema.strict
        return {"type": self.type, "json_schema": body}

    def canonical_json(self) -> str:
        """Return the compact JSON that cache keys, token estimates, and the size limit use.

        Non-ASCII text stays as it is: escaping would count one character as six
        in the token estimate. Key order is kept: models write properties in schema order, so two
        schemas that differ only in order can produce different answers.
        """
        return json.dumps(
            self.to_openai(), ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )


def _nests_deeper_than(value: object, limit: int) -> bool:
    """Return whether objects and arrays nest more than ``limit`` deep (without recursing)."""
    level = [value]
    for _ in range(limit):
        level = [
            child
            for node in level
            for child in (node.values() if isinstance(node, dict) else node)  # type: ignore[attr-defined]
            if isinstance(child, dict | list)
        ]
        if not level:
            return False
    return True


def _none_for_text(value: ResponseFormat | None) -> ResponseFormat | None:
    return None if value is None or value.type == "text" else value


StructuredFormat = Annotated[ResponseFormat | None, AfterValidator(_none_for_text)]
"""A requested JSON format; ``{"type": "text"}`` is the default and becomes ``None``."""
