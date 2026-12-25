"""Refuse request bodies whose text is not valid Unicode.

JSON can spell half of a UTF-16 surrogate pair (``"\\ud83d"``), which is what
remains when a client cuts a string in the middle of an emoji. Python decodes it
to a string that cannot be encoded as UTF-8, so it can neither be sent to a
provider nor stored in SQLite.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, model_validator
from pydantic_core import PydanticCustomError

from api.errors import GatewayError

_UNPAIRED_SURROGATE = "unpaired_surrogate"


def _is_unicode(value: object) -> bool:
    """Return whether every string and object key of a decoded JSON value encodes as UTF-8."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return False
        elif isinstance(item, Mapping):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


def _invalid_field(body: Mapping[Any, object]) -> str | None:
    """Return the top-level field (``messages[2]`` for a list entry) holding invalid text.

    Nothing below that level is named: nested keys can be tool arguments.
    """
    for name, value in body.items():
        if not _is_unicode(name):
            return "body"
        if isinstance(value, list):
            for index, entry in enumerate(value):
                if not _is_unicode(entry):
                    return f"{name}[{index}]"
        elif not _is_unicode(value):
            return str(name)
    return None


class UnicodeRequest(BaseModel):
    """Base of request bodies whose text reaches a provider or a store."""

    @model_validator(mode="before")
    @classmethod
    def _refuse_unpaired_surrogates(cls, data: object) -> object:
        """Fail validation, naming the field but never quoting its text."""
        if isinstance(data, Mapping) and (field := _invalid_field(data)) is not None:
            raise PydanticCustomError(
                _UNPAIRED_SURROGATE,
                "'{field}' contains an unpaired UTF-16 surrogate (for example half of an "
                "emoji), which is not valid Unicode text",
                {"field": field},
            )
        return data


def unicode_error(errors: Sequence[Any]) -> GatewayError | None:
    """Return the 400 for an invalid body that holds text UTF-8 cannot encode.

    :class:`UnicodeRequest` refuses such a body, unless another check fails first
    (the body is not an object, say). FastAPI's own 422 repeats the invalid input,
    so it could not be encoded either.

    Args:
        errors: ``RequestValidationError.errors()`` entries.

    Returns:
        The error to return, or ``None`` when the errors hold no such text.
    """
    for entry in errors:
        if entry.get("type") == _UNPAIRED_SURROGATE:
            return GatewayError(
                400,
                f"Invalid request body: {entry['msg']}.",
                code="invalid_value",
                param=str(entry["ctx"]["field"]),
            )
        if not _is_unicode([*entry.get("loc", ()), entry.get("input")]):
            return GatewayError(
                400,
                "Invalid request body: it contains an unpaired UTF-16 surrogate, which is not "
                "valid Unicode text.",
                code="invalid_value",
            )
    return None
