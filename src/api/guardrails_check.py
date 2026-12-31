"""Test a guardrails file without a running gateway or a provider.

Validate a file, or see what its rules say about a text::

    python -m api.guardrails_check --file guardrails.json
    python -m api.guardrails_check --file guardrails.json --text "My key is ..."
    python -m api.guardrails_check --file guardrails.json --stage output --text-file answer.txt

The exit status is 0 when the text would pass, 1 when a ``block`` rule stops it, and 2
when the file (or the command line) is invalid. Nothing is written to the audit log, and
the text is never printed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from safety.guardrails import (
    GuardrailConfigError,
    GuardrailHit,
    Guardrails,
    Role,
    Stage,
    TextSegment,
    load_guardrails,
)


def _verdict(hit: GuardrailHit | None) -> str:
    """Return one rule's result for the report."""
    if hit is None:
        return "pass"
    if hit.error is not None:
        return f"CHECK FAILED ({hit.error})"
    return f"HIT  {', '.join(hit.detail)}"


def report(rules: Guardrails, stage: Stage, role: Role, text: str) -> int:
    """Print every rule's result for ``text`` and return the exit status.

    Args:
        rules: Validated rules.
        stage: Stage to check the text as.
        role: Message role of an input text.
        text: Text to check.

    Returns:
        1 when a ``block`` rule stops the text, otherwise 0.
    """
    segment = TextSegment("assistant" if stage == "output" else role, text)
    hits = {hit.rule: hit for hit in rules.check(stage, lambda: [segment])}
    width = max(len(rule.name) for rule in rules.rules)
    too_long = any(hit.check == "max_chars" and hit.action == "block" for hit in hits.values())
    for rule in rules.rules:
        if rule.stage != stage:
            continue
        verdict = _verdict(hits.get(rule.name))
        if not rule.covers(segment):
            verdict = f"skipped (role {role})"
        elif too_long and rule.check != "max_chars":
            verdict = "skipped (a max_chars rule blocks the text)"
        print(f"  {rule.name:<{width}}  {rule.action:<7}  {verdict}")
    blocking = next((hit for hit in hits.values() if hit.action == "block"), None)
    if blocking is None:
        print("result: allowed")
        return 0
    print(f"result: blocked by '{blocking.rule}' (HTTP 400 guardrail_blocked)")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command.

    Args:
        argv: Arguments; defaults to ``sys.argv[1:]``.

    Returns:
        Exit status.
    """
    parser = argparse.ArgumentParser(
        prog="python -m api.guardrails_check",
        description="Validate a guardrails file and test its rules on a text, offline.",
    )
    parser.add_argument("--file", required=True, help="guardrails JSON file")
    parser.add_argument("--stage", choices=("input", "output"), default="input")
    parser.add_argument(
        "--role",
        choices=("system", "user", "assistant", "tool"),
        default="user",
        help="message role of an input text (default: user)",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--text", help="text to check")
    source.add_argument("--text-file", help="UTF-8 file to check, or - for standard input")
    args = parser.parse_args(argv)
    try:
        rules = load_guardrails(args.file)
    except GuardrailConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    counts = {stage: sum(rule.stage == stage for rule in rules.rules) for stage in _STAGES}
    print(f"{args.file}: valid, {counts['input']} input and {counts['output']} output rules")
    text = args.text
    if args.text_file is not None:
        try:
            raw = (
                sys.stdin.buffer.read()
                if args.text_file == "-"
                else Path(args.text_file).read_bytes()
            )
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as error:
            print(f"error: {args.text_file}: {error}", file=sys.stderr)
            return 2
    return 0 if text is None else report(rules, args.stage, args.role, text)


_STAGES: tuple[Stage, ...] = ("input", "output")


if __name__ == "__main__":
    sys.exit(main())
