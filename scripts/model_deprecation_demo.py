"""Show ``ModelDeprecationGuard`` verdicts on a given UTC date.

Prints each model's verdict (``ok``, ``warn``, or ``block``), retirement date,
the model its provider answers it with (``routed to``), and replacement, then the
reason for every blocked or rerouted model. ``--today`` previews the guard on
another date, for example the day Google starts answering Gemini 4 Argon with
Gemini 4 Carbon::

    PYTHONPATH=src python scripts/model_deprecation_demo.py --today 2026-12-15 gemini-4-argon
"""

import argparse
from datetime import date

from safety.model_deprecation import DeprecationVerdict, ModelDeprecationGuard

DEFAULT_MODELS = (
    "gemini-4-argon",
    "gemini-2.5-pro",
    "claude-sonnet-4-5",
    "claude-opus-4-5-20251101",
    "gpt-4o",
    "kimi-k2",
    "gemini-4-carbon",
)


def main() -> None:
    """Print the verdict table and the reasons for blocked or rerouted models."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("models", nargs="*", default=list(DEFAULT_MODELS), help="model IDs")
    parser.add_argument(
        "--today",
        type=date.fromisoformat,
        default=None,
        help="UTC date to check on, YYYY-MM-DD (default: today)",
    )
    args = parser.parse_args()
    pinned: date | None = args.today
    guard = ModelDeprecationGuard(today=None if pinned is None else lambda: pinned)

    width = max(len("model"), *(len(model) for model in args.models))
    print(f"{'model':<{width}}  verdict  retires on  routed to              replacement")
    explained: list[DeprecationVerdict] = []
    for model in args.models:
        verdict = guard.check(model)
        severity = verdict.severity or "ok"
        retires_on = verdict.retires_on.isoformat() if verdict.retires_on else "-"
        routed_to = verdict.routed_to or "-"
        print(
            f"{model:<{width}}  {severity:<7}  {retires_on:<10}  {routed_to:<21}  "
            f"{verdict.replacement or '-'}"
        )
        if verdict.severity == "block" or verdict.routed_to:
            explained.append(verdict)
    for verdict in explained:
        print(f"{verdict.model_id}: {verdict.reason}")


if __name__ == "__main__":
    main()
