"""PII scrubbing controls."""

import json
import re
from collections.abc import Sequence
from typing import Protocol

from router.schemas import TOOL_ERROR_PREFIX, ChatMessage, ToolCall

# ``\u0040`` is the JSON escape of ``@``: text that embeds JSON (tool-result blocks
# joined into one string) can carry an address written that way.
EMAIL_PATTERN = re.compile(r"\b[A-Z0-9._%+-]+(?:@|\\u0040)[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
# ``EMAIL_PATTERN`` defines an address, but searching a whole text with it takes
# quadratic time: in ``a.a.a.a`` every letter starts a scan to the end of the run.
# ``redact_emails`` finds the same addresses in linear time with these pieces: a run
# of local-part characters that an at sign follows, its first possible start, and
# the at sign with the domain.
_LOCAL_RUN = re.compile(r"(?<![A-Z0-9._%+-])[A-Z0-9._%+-]++(?=@|\\u0040)", re.I)
_LOCAL_START = re.compile(r"\b[A-Z0-9._%+-]", re.I)
_AT_DOMAIN = re.compile(r"(?:@|\\u0040)[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
# A leading ``\b`` cannot match before a ``(`` or ``+`` (non-word characters), so
# numbers written as ``(415) 555-1234`` or ``+1 415 555 1234`` had their leading
# ``(``/``+`` left dangling outside the redaction. Use non-consuming
# ``(?<!\w)``/``(?!\w)`` boundaries that hold whether the number starts with a
# digit, a ``(``, or a ``+`` so the whole number is replaced.
PHONE_PATTERN = re.compile(r"(?<!\w)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}(?!\w)")

_AT_SIGN = re.compile(r"@|\\u0040")
# Longest local part and domain of an address (RFC 5321).
_EMAIL_LOCAL_CHARS = 64
_EMAIL_DOMAIN_CHARS = 255


def find_pii(text: str) -> tuple[str, ...]:
    """Return which kinds of PII the scrubber's patterns find in ``text``.

    ``EMAIL_PATTERN`` needs quadratic time on a long text with many dots, so only the
    characters around each ``@`` are searched.

    Args:
        text: Text to inspect.

    Returns:
        ``email`` and/or ``phone``; never the matched text.
    """
    kinds: list[str] = []
    for sign in _AT_SIGN.finditer(text):
        start = max(0, sign.start() - _EMAIL_LOCAL_CHARS)
        if EMAIL_PATTERN.search(text[start : sign.end() + _EMAIL_DOMAIN_CHARS]):
            kinds.append("email")
            break
    if PHONE_PATTERN.search(text):
        kinds.append("phone")
    return tuple(kinds)


def redact_emails(text: str, replacement: str = "[REDACTED_EMAIL]") -> str:
    """Return ``EMAIL_PATTERN.sub(replacement, text)``, computed in linear time."""
    pieces: list[str] = []
    end = 0
    for run in _LOCAL_RUN.finditer(text):
        # Part of the run may belong to the address before it: ``a@b.com-c@d.org``.
        start = _LOCAL_START.search(text, max(run.start(), end), run.end())
        domain = _AT_DOMAIN.match(text, run.end())
        if start is None or domain is None:
            continue
        pieces += (text[end : start.start()], replacement)
        end = domain.end()
    return "".join(pieces) + text[end:]


class _NumberLiteral(str):
    """A JSON number kept as its source text, so re-encoding never changes its value."""


def _encode_string(text: str) -> str:
    """Quote ``text``, keeping half a surrogate pair as an escape: UTF-8 cannot encode it."""
    quoted = json.dumps(text, ensure_ascii=False)
    try:
        quoted.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(text)
    return quoted


def _encode_json(value: object) -> str:
    """Serialize scrubbed JSON like ``json.dumps(ensure_ascii=False)``, numbers kept verbatim."""
    if isinstance(value, _NumberLiteral):
        return str.__str__(value)
    if isinstance(value, str):
        return _encode_string(value)
    if isinstance(value, dict):
        items = (f"{_encode_string(str(key))}: {_encode_json(item)}" for key, item in value.items())
        return "{" + ", ".join(items) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_encode_json(item) for item in value) + "]"
    return json.dumps(value)


class PresidioAnalyzerProtocol(Protocol):
    """Minimal protocol for Presidio analyzer engines."""

    def analyze(self, text: str, language: str) -> list[object]:
        """Analyze text for PII entities."""


class PresidioAnonymizerProtocol(Protocol):
    """Minimal protocol for Presidio anonymizer engines."""

    def anonymize(self, text: str, analyzer_results: list[object]) -> object:
        """Anonymize text from analyzer results."""


class PiiScrubber:
    """Scrub PII from chat messages before provider dispatch."""

    def __init__(
        self,
        enabled: bool,
        presidio_analyzer: PresidioAnalyzerProtocol | None = None,
        presidio_anonymizer: PresidioAnonymizerProtocol | None = None,
    ) -> None:
        """Initialize scrubber dependencies.

        Args:
            enabled: Whether scrubbing should run.
            presidio_analyzer: Optional Presidio analyzer engine.
            presidio_anonymizer: Optional Presidio anonymizer engine.
        """
        self._enabled = enabled
        self._presidio_analyzer = presidio_analyzer
        self._presidio_anonymizer = presidio_anonymizer

    def scrub_messages(self, messages: list[ChatMessage]) -> list[ChatMessage]:
        """Scrub message text, tool results, and tool-call arguments.

        Tool results (``tool`` message content) and tool-call arguments go
        through :meth:`scrub_json_text`, so JSON stays valid JSON; a result
        marked as failed keeps its ``TOOL_ERROR_PREFIX`` and the rest is
        scrubbed the same way. Tool-call ids and function names are kept, so
        calls still pair with their results. Images are passed on unread: text or
        faces they show, and their metadata, are not redacted.

        Args:
            messages: Original chat messages.

        Returns:
            Scrubbed chat messages.
        """
        if not self._enabled:
            return messages
        scrubbed: list[ChatMessage] = []
        for message in messages:
            clean = message.map_text(
                self._scrub_tool_result if message.role == "tool" else self.scrub_text
            )
            if message.tool_calls:
                calls = [self._scrub_tool_call(call) for call in message.tool_calls]
                clean = clean.model_copy(update={"tool_calls": calls})
            scrubbed.append(clean)
        return scrubbed

    def scrub_texts(self, texts: Sequence[str]) -> tuple[str, ...]:
        """Scrub the plain texts of an embeddings request.

        Args:
            texts: Original texts.

        Returns:
            Scrubbed texts in the same order.
        """
        return tuple(self.scrub_text(text) for text in texts) if self._enabled else tuple(texts)

    def scrub_json_text(self, text: str) -> str:
        """Scrub a JSON document leaf by leaf, or ``text`` as plain text when it is not JSON.

        Redacting serialized JSON as text could break it (a phone-length number
        would become a bare ``[REDACTED_PHONE]``), so every string, object key,
        and number is scrubbed on its own; a number that would be redacted is
        replaced by the redaction string, and keys that redact alike get distinct
        suffixed names so no entry is lost. Numbers keep their source text, so
        ``1e999`` or a 30-digit decimal survive re-encoding unchanged. Documents
        without PII are returned verbatim, unless an object repeats a key: the
        document is then re-encoded with the last value of each key (as
        ``json.loads`` reads it), so an earlier, unscrubbed value is never
        forwarded.

        Args:
            text: Tool-call arguments or a tool result.

        Returns:
            Redacted text (valid JSON whenever ``text`` was).
        """
        repeated_keys: list[str] = []

        def unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
            decoded_object = dict(pairs)
            if len(decoded_object) != len(pairs):
                repeated_keys.append("repeated")
            return decoded_object

        try:
            decoded = json.loads(
                text,
                object_pairs_hook=unique_keys,
                parse_float=_NumberLiteral,
                parse_int=_NumberLiteral,
                parse_constant=_NumberLiteral,
            )
        except ValueError:
            return self.scrub_text(text)
        scrubbed = self._scrub_json(decoded)
        if scrubbed == decoded and not repeated_keys:
            return text
        return _encode_json(scrubbed)

    def _scrub_tool_result(self, content: str) -> str:
        """Scrub a tool result; a failed result's prefix is kept and the rest scrubbed as JSON."""
        if content.startswith(TOOL_ERROR_PREFIX):
            return TOOL_ERROR_PREFIX + self.scrub_json_text(content[len(TOOL_ERROR_PREFIX) :])
        return self.scrub_json_text(content)

    def _scrub_tool_call(self, call: ToolCall) -> ToolCall:
        """Return ``call`` with its JSON arguments scrubbed."""
        function = call.function.model_copy(
            update={"arguments": self.scrub_json_text(call.function.arguments)}
        )
        return call.model_copy(update={"function": function})

    def _scrub_json(self, value: object) -> object:
        """Return a decoded JSON ``value`` with every string, key, and number scrubbed."""
        if isinstance(value, _NumberLiteral):
            redacted = self.scrub_text(value)
            return value if redacted == value else redacted
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, bool) or value is None:
            return value
        if isinstance(value, int | float):
            literal = json.dumps(value)
            redacted = self.scrub_text(literal)
            return value if redacted == literal else redacted
        if isinstance(value, list):
            return [self._scrub_json(item) for item in value]
        if isinstance(value, dict):
            return self._scrub_object(value)
        return value

    def _scrub_object(self, value: dict[object, object]) -> dict[str, object]:
        """Scrub a decoded JSON object's keys and values without dropping an entry.

        Keys that redact to the same text (two email addresses both become
        ``[REDACTED_EMAIL]``) get ``_2``, ``_3``, ... suffixes. Keys without PII keep
        their names, and a suffixed name never replaces one of them.
        """
        names = [str(key) for key in value]
        redacted = [self.scrub_text(name) for name in names]
        used = {name for name, new in zip(names, redacted, strict=True) if name == new}
        scrubbed: dict[str, object] = {}
        for name, new, item in zip(names, redacted, value.values(), strict=True):
            key = new
            if new != name:
                suffix = 2
                while key in used:
                    key = f"{new}_{suffix}"
                    suffix += 1
                used.add(key)
            scrubbed[key] = self._scrub_json(item)
        return scrubbed

    def scrub_text(self, text: str) -> str:
        """Scrub PII from one text field.

        Args:
            text: Input text.

        Returns:
            Redacted text.
        """
        redacted_text = redact_emails(text)
        redacted_text = PHONE_PATTERN.sub("[REDACTED_PHONE]", redacted_text)
        if self._presidio_analyzer is None or self._presidio_anonymizer is None:
            return redacted_text
        analyzer_results = self._presidio_analyzer.analyze(text=redacted_text, language="en")
        anonymized = self._presidio_anonymizer.anonymize(
            text=redacted_text,
            analyzer_results=analyzer_results,
        )
        anonymized_text = getattr(anonymized, "text", redacted_text)
        return anonymized_text if isinstance(anonymized_text, str) else redacted_text
