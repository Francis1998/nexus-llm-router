"""Operator-defined content rules for live traffic (``NEXUS_GUARDRAILS_FILE``).

A rules file lists named rules. Each one runs a check on the ``input`` (what nexus
would send to a provider) or the ``output`` (what it would return) and either
blocks the request or only records the hit. This module loads and evaluates rules;
``api.guardrails`` applies them to the HTTP endpoints.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from re import _parser  # type: ignore[attr-defined]
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from router.schemas import TOOL_ERROR_PREFIX
from safety.pii import find_pii
from safety.prompt_injection_gateway import MAX_RISK, PromptInjectionGateway
from safety.secret_patterns import find_secrets

Stage = Literal["input", "output"]
Action = Literal["block", "observe"]
Role = Literal["system", "user", "assistant", "tool"]

MAX_FILE_BYTES = 1024 * 1024
MAX_RULES = 64
MAX_ENTRIES = 200
MAX_PATTERN_STEPS = 2_000
"""Most matcher steps one ``deny_patterns`` pattern may need per character of text.

Python's ``re`` has no timeout, so the limit is checked when the file loads. It keeps
the cost of a pattern proportional to the text length, whatever the text contains.
"""

# Characters a reader does not see but a model may: soft hyphen, zero-width, and
# direction marks. Unicode tag characters spell ASCII invisibly, so they are decoded.
_INVISIBLE: dict[int, str | None] = dict.fromkeys(
    [0xAD, 0x180E, *range(0x200B, 0x2010), *range(0x202A, 0x202F), *range(0x2060, 0x2070), 0xFEFF]
)
_INVISIBLE.update({0xE0000 + code: chr(code) for code in range(0x20, 0x7F)})


class GuardrailConfigError(ValueError):
    """A rules file that cannot be used; the message is one line."""


@dataclass(frozen=True, slots=True)
class TextSegment:
    """One text of a request or answer and the message role it belongs to."""

    role: Role
    text: str


@dataclass(frozen=True, slots=True)
class ScanText:
    """One text a check searches; ``is_json`` marks a JSON document whose values follow."""

    text: str
    is_json: bool = False


@dataclass(frozen=True, slots=True)
class GuardrailHit:
    """A rule that matched, or whose check failed. It never carries the matched text.

    ``detail`` names what matched (``github_token``, ``patterns[2]``). ``error`` is
    the exception type when the check could not be completed.
    """

    rule: str
    check: str
    stage: Stage
    action: Action
    detail: tuple[str, ...] = ()
    error: str | None = None


class _Rule(BaseModel):
    """Fields every rule has."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
    stage: Stage
    action: Action
    roles: Annotated[list[Role], Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def _roles_only_for_input(self) -> _Rule:
        if self.roles is not None and self.stage == "output":
            raise ValueError("'roles' applies to input rules only")
        return self

    def covers(self, segment: TextSegment) -> bool:
        """Return whether the rule looks at messages of this role."""
        return self.roles is None or segment.role in self.roles

    def find(self, texts: Sequence[ScanText]) -> tuple[str, ...]:
        """Return the names of what the check found in any of ``texts``."""
        return tuple(dict.fromkeys(name for scan in texts for name in self._find(scan)))

    def _find(self, scan: ScanText) -> Iterable[str]:
        raise NotImplementedError


class DenyPatternsRule(_Rule):
    """Matches fixed phrases and restricted regular expressions, ignoring case."""

    check: Literal["deny_patterns"]
    literals: Annotated[list[str], Field(max_length=MAX_ENTRIES)] = Field(default_factory=list)
    patterns: Annotated[list[str], Field(max_length=MAX_ENTRIES)] = Field(default_factory=list)
    _folded: tuple[str, ...] = PrivateAttr(default=())
    _compiled: tuple[re.Pattern[str], ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def _prepare(self) -> DenyPatternsRule:
        if not self.literals and not self.patterns:
            raise ValueError("needs at least one entry in 'literals' or 'patterns'")
        folded = tuple(_fold(literal) for literal in self.literals)
        if "" in folded:
            raise ValueError(f"literals[{folded.index('')}] is blank and would match every text")
        compiled = []
        for index, pattern in enumerate(self.patterns):
            try:
                compiled.append(compile_pattern(pattern))
            except ValueError as error:
                raise ValueError(f"patterns[{index}] {error}") from None
        self._folded, self._compiled = folded, tuple(compiled)
        return self

    def _find(self, scan: ScanText) -> Iterable[str]:
        if self._folded:
            folded = _fold(scan.text)
            for index, literal in enumerate(self._folded):
                if literal in folded:
                    yield f"literals[{index}]"
        if scan.is_json:
            return  # A gap such as ``\W{1,3}`` would match the punctuation between two values.
        for index, pattern in enumerate(self._compiled):
            if pattern.search(scan.text):
                yield f"patterns[{index}]"


class MaxCharsRule(_Rule):
    """Matches when the texts it covers are longer than ``max_chars`` together."""

    check: Literal["max_chars"]
    max_chars: Annotated[int, Field(ge=1, le=100_000_000)]

    def find(self, texts: Sequence[ScanText]) -> tuple[str, ...]:
        """Return ``over_limit`` when the total length exceeds the limit."""
        return ("over_limit",) if sum(len(scan.text) for scan in texts) > self.max_chars else ()


class PiiRule(_Rule):
    """Matches what the PII scrubber would redact: email addresses and US phone numbers."""

    check: Literal["pii"]
    entities: Annotated[list[Literal["email", "phone"]], Field(min_length=1)] | None = None

    def _find(self, scan: ScanText) -> Iterable[str]:
        return (
            name for name in find_pii(scan.text) if self.entities is None or name in self.entities
        )


class SecretsRule(_Rule):
    """Matches API keys and private keys."""

    check: Literal["secrets"]

    def _find(self, scan: ScanText) -> Iterable[str]:
        return find_secrets(scan.text)


class PromptInjectionRule(_Rule):
    """Matches texts ``PromptInjectionGateway`` scores at ``min_risk`` or higher."""

    check: Literal["prompt_injection"]
    min_risk: Annotated[float, Field(gt=0.0, le=MAX_RISK)] = 0.85
    _gateway: PromptInjectionGateway = PrivateAttr()

    @model_validator(mode="after")
    def _prepare(self) -> PromptInjectionRule:
        self._gateway = PromptInjectionGateway(
            block_threshold=self.min_risk, redact_threshold=self.min_risk
        )
        return self

    def _find(self, scan: ScanText) -> Iterable[str]:
        verdict = self._gateway.inspect(scan.text)
        return verdict.matched_patterns if verdict.action == "block" else ()


GuardrailRule = DenyPatternsRule | MaxCharsRule | PiiRule | SecretsRule | PromptInjectionRule


class _RulesFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    guardrails: Annotated[
        list[Annotated[GuardrailRule, Field(discriminator="check")]],
        Field(min_length=1, max_length=MAX_RULES),
    ]

    @field_validator("guardrails")
    @classmethod
    def _unique_names(cls, rules: list[GuardrailRule]) -> list[GuardrailRule]:
        names: set[str] = set()
        for rule in rules:
            if rule.name in names:
                raise ValueError(f"two rules are named '{rule.name}'")
            names.add(rule.name)
        return rules


class Guardrails:
    """A validated set of rules."""

    def __init__(self, rules: Sequence[GuardrailRule]) -> None:
        """Keep the rules in file order.

        Args:
            rules: Validated rules.
        """
        self._rules = tuple(rules)

    @property
    def rules(self) -> tuple[GuardrailRule, ...]:
        """Return the rules in file order."""
        return self._rules

    def has(self, stage: Stage, action: Action | None = None) -> bool:
        """Return whether a rule exists for ``stage`` (and ``action``, when given)."""
        return any(
            rule.stage == stage and (action is None or rule.action == action)
            for rule in self._rules
        )

    def check(
        self, stage: Stage, collect: Callable[[], Sequence[TextSegment]]
    ) -> list[GuardrailHit]:
        """Run the rules of ``stage`` and return the hits in file order.

        ``max_chars`` rules run first. If one blocks, the others are skipped: they could
        not change the outcome, and their cost grows with the length of the text.

        A check that raises (or texts that cannot be collected) becomes a hit with
        ``error`` set, so a rule whose action is ``block`` still blocks.

        Args:
            stage: ``input`` or ``output``.
            collect: Returns the texts to check; called only when a rule needs them.

        Returns:
            One hit per rule that matched or failed.
        """
        rules = [rule for rule in self._rules if rule.stage == stage]
        limits = [rule for rule in rules if isinstance(rule, MaxCharsRule)]
        texts = _Texts(collect)
        hits = [hit for rule in limits if (hit := _run(rule, texts)) is not None]
        if not any(hit.action == "block" for hit in hits):
            others = [rule for rule in rules if not isinstance(rule, MaxCharsRule)]
            hits += [hit for rule in others if (hit := _run(rule, texts)) is not None]
        names = [rule.name for rule in rules]
        return sorted(hits, key=lambda hit: names.index(hit.rule))


class _Texts:
    """The texts of one request or answer, collected and decoded once for all rules."""

    def __init__(self, collect: Callable[[], Sequence[TextSegment]]) -> None:
        self._collect = collect
        self._segments: Sequence[TextSegment] | None = None
        self._scanned: dict[int, tuple[ScanText, ...]] = {}

    def for_rule(self, rule: GuardrailRule) -> list[ScanText]:
        """Return what ``rule`` looks at: whole texts for ``max_chars``, else decoded too."""
        if self._segments is None:
            self._segments = self._collect()
        texts: list[ScanText] = []
        for index, segment in enumerate(self._segments):
            if not rule.covers(segment):
                continue
            if isinstance(rule, MaxCharsRule):
                texts.append(ScanText(segment.text))
                continue
            if index not in self._scanned:
                self._scanned[index] = _scan_texts(segment.text)
            texts.extend(self._scanned[index])
        return texts


def _run(rule: GuardrailRule, texts: _Texts) -> GuardrailHit | None:
    """Return the rule's hit, or ``None`` when it did not match."""
    detail: tuple[str, ...] = ()
    failure: str | None = None
    try:
        detail = rule.find(texts.for_rule(rule))
    except Exception as error:  # a broken check must not let the text through
        failure = type(error).__name__
    if not detail and failure is None:
        return None
    return GuardrailHit(rule.name, rule.check, rule.stage, rule.action, detail, failure)


def load_guardrails(path: str) -> Guardrails:
    """Read and validate a rules file.

    Args:
        path: JSON file ``{"guardrails": [rule, ...]}``.

    Returns:
        The rules.

    Raises:
        GuardrailConfigError: With a one-line message when the file cannot be used.
    """
    if not path.strip():
        raise GuardrailConfigError(
            "the guardrails file path is blank; unset NEXUS_GUARDRAILS_FILE to turn rules off"
        )
    try:
        with Path(path).open("rb") as file:
            raw = file.read(MAX_FILE_BYTES + 1)
    except OSError as error:
        raise GuardrailConfigError(
            f"guardrails file {path}: cannot be read ({error.strerror or type(error).__name__})"
        ) from None
    try:
        return parse_guardrails(raw)
    except GuardrailConfigError as error:
        raise GuardrailConfigError(f"guardrails file {path}: {error}") from None


def parse_guardrails(raw: bytes) -> Guardrails:
    """Validate the content of a rules file.

    Args:
        raw: UTF-8 JSON.

    Returns:
        The rules.

    Raises:
        GuardrailConfigError: With a one-line message naming the first problem.
    """
    if len(raw) > MAX_FILE_BYTES:
        raise GuardrailConfigError(f"larger than {MAX_FILE_BYTES} bytes")
    try:
        document = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_reject_constant
        )
    except (ValueError, RecursionError) as error:
        raise GuardrailConfigError(f"not valid JSON: {_one_line(str(error))}") from None
    try:
        return Guardrails(_RulesFile.model_validate(document).guardrails)
    except ValidationError as error:
        raise GuardrailConfigError(_first_problem(error, document)) from None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build an object, refusing a repeated key: ``json`` would silently keep the last."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"key {key!r} appears twice in one object")
        result[key] = value
    return result


def _reject_constant(name: str) -> float:
    raise ValueError(f"{name} is not JSON")


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _first_problem(error: ValidationError, document: object) -> str:
    """Describe the first validation error as ``guardrails[1] 'name' field: reason``."""
    first = error.errors(include_url=False, include_context=False, include_input=False)[0]
    location = list(first["loc"])
    where: list[str] = []
    if len(location) >= 2 and isinstance(location[1], int) and isinstance(document, dict):
        index = location[1]
        where.append(f"guardrails[{index}]")
        entry = document["guardrails"][index]
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            where.append(repr(entry["name"]))
        location = location[3:]  # location[2] is the value of ``check``
    if location:
        field, *rest = location
        where.append(str(field) + "".join(f"[{part}]" for part in rest))
    message = _one_line(first["msg"].removeprefix("Value error, "))
    others = error.error_count() - 1
    more = f" (and {others} more)" if others else ""
    return f"{' '.join(where)}: {message}{more}" if where else f"{message}{more}"


def _fold(text: str) -> str:
    """Remove case differences and turn every run of whitespace into one space."""
    return " ".join(text.casefold().split())


def _scan_texts(text: str) -> tuple[ScanText, ...]:
    """Return ``text`` without invisible characters and, for JSON, each decoded value.

    Tool arguments and results are often JSON, where escapes such as ``\\n`` or
    ``\\u0069`` would hide a phrase from a text search.
    """
    document = text.removeprefix(TOOL_ERROR_PREFIX)
    values = _json_values(document)
    if values is None:
        return (ScanText(_visible(text)),)
    if document != text:
        values.append(TOOL_ERROR_PREFIX)
    parts = dict.fromkeys(_visible(value) for value in values)
    return (ScanText(_visible(text), is_json=True), *(ScanText(part) for part in parts))


def _visible(text: str) -> str:
    return text if text.isascii() else text.translate(_INVISIBLE)


def _json_values(text: str) -> list[str] | None:
    """Return every key, string, and number of a JSON object or array, or ``None``."""
    if not text.lstrip().startswith(("{", "[")):
        return None
    try:
        # Pairs keep the earlier value of a repeated key. Numbers stay text because
        # ``json`` refuses integers of more than 4,300 digits.
        decoded = json.loads(text, object_pairs_hook=tuple, parse_int=str, parse_float=str)
    except ValueError:
        return None
    pending: list[object] = [decoded]
    values: list[str] = []
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, list | tuple):
            pending.extend(reversed(value))
    return values


def compile_pattern(pattern: str) -> re.Pattern[str]:
    """Compile a ``deny_patterns`` regular expression whose cost is bounded.

    Allowed: characters, classes, ``.``, anchors, ``\\b``, groups, ``|``, and bounded
    repeats (``?``, ``{3}``, ``{1,20}``). ``*``, ``+``, lookarounds, and back-references
    are refused, and so is a combination of repeats that could need more than
    ``MAX_PATTERN_STEPS`` steps per character of text.

    Args:
        pattern: Regular expression.

    Returns:
        The compiled pattern (case-insensitive).

    Raises:
        ValueError: If the pattern is invalid, unbounded, or can match no character.
    """
    try:
        compiled = re.compile(pattern, re.IGNORECASE)
        parsed = _parser.parse(pattern, re.IGNORECASE)
        _match_cost(parsed)
    except (re.error, OverflowError, RecursionError) as error:
        raise ValueError(f"is not a valid regular expression: {error}") from None
    if parsed.getwidth()[0] == 0:
        raise ValueError("can match without any character, so it would match almost every text")
    return compiled


def _match_cost(items: Iterable[tuple[Any, Any]]) -> tuple[int, int]:
    """Return the most steps one attempt can take and in how many ways it can match.

    A backtracking matcher may retry what follows an item once per way that item can
    match, so an item's steps are multiplied by the ways of all items before it.
    """
    steps, ways = 0, 1
    for operation, argument in items:
        kind = str(operation)
        if kind in {"LITERAL", "NOT_LITERAL", "ANY", "IN", "AT"}:
            item_steps, item_ways = 1, 1
        elif kind == "SUBPATTERN":
            item_steps, item_ways = _match_cost(argument[3])
        elif kind == "BRANCH":
            costs = [_match_cost(branch) for branch in argument[1]]
            item_steps = sum(cost[0] for cost in costs) + len(costs)
            item_ways = sum(cost[1] for cost in costs)
        elif kind in {"MAX_REPEAT", "MIN_REPEAT"}:
            item_steps, item_ways = _repeat_cost(*argument)
        else:
            raise ValueError("uses a lookaround, back-reference, or other unsupported syntax")
        steps += ways * item_steps
        ways *= item_ways
        if max(steps, ways) > MAX_PATTERN_STEPS:
            raise ValueError(
                f"could need more than {MAX_PATTERN_STEPS} steps per character of text: "
                "repeats with a varying length, such as {1,4}, multiply each other; use exact "
                "counts, or one repeat of one class, such as [A-Z-]{12,30}"
            )
    return steps, ways


def _repeat_cost(low: int, high: int, items: Iterable[tuple[Any, Any]]) -> tuple[int, int]:
    """Return the cost of repeating ``items`` between ``low`` and ``high`` times."""
    if high > MAX_PATTERN_STEPS:
        raise ValueError(
            "has an unbounded or very large repeat; write a limit, such as \\s{1,20} "
            "instead of \\s+"
        )
    item_steps, item_ways = _match_cost(items)
    item_steps += 1  # repeating an empty group costs time too
    steps, ways, reached = 0, 0, 1
    for count in range(high + 1):
        if count >= low:
            ways += reached
        if count < high:
            steps += reached * item_steps
        reached *= item_ways
        if max(steps, ways) > MAX_PATTERN_STEPS:
            break  # the caller refuses it
    return steps, ways
