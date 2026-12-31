"""Detect API keys and private keys by their published formats.

Only formats with a fixed prefix are listed, so ordinary text rarely matches.
Every repeat is bounded, so a search takes linear time.
"""

from __future__ import annotations

import re

_NOT_IN_WORD = r"(?<![A-Za-z0-9])"
# (name, text every match contains, pattern). The plain substring test skips most patterns.
_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "private_key",
        "PRIVATE KEY",
        re.compile(r"-----BEGIN (?:[A-Z0-9]{1,20} ){0,3}PRIVATE KEY(?: BLOCK)?-----"),
    ),
    (
        # OpenAI, Anthropic, Moonshot, and nexus keys. Hyphenated words after ``sk-``
        # (``sk-learn-...``) are no key, so an unknown prefix needs 32 plain characters.
        "llm_api_key",
        "sk-",
        re.compile(
            _NOT_IN_WORD + r"sk-(?:[A-Za-z0-9]{32}|"
            r"(?:proj|svcacct|admin|nexus|ant-[a-z0-9]{2,10})-[A-Za-z0-9_-]{20})"
        ),
    ),
    ("google_api_key", "AIza", re.compile(_NOT_IN_WORD + r"AIza[A-Za-z0-9_-]{35}")),
    (
        "aws_access_key_id",
        "IA",
        re.compile(_NOT_IN_WORD + r"(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"),
    ),
    ("github_token", "gh", re.compile(_NOT_IN_WORD + r"gh[pousr]_[A-Za-z0-9]{36}")),
    ("github_token", "github_pat_", re.compile(_NOT_IN_WORD + r"github_pat_[A-Za-z0-9_]{22}")),
    ("gitlab_token", "glpat-", re.compile(_NOT_IN_WORD + r"glpat-[A-Za-z0-9_-]{20}")),
    ("slack_token", "xox", re.compile(_NOT_IN_WORD + r"xox[abeoprs]-[A-Za-z0-9-]{10}")),
    ("stripe_live_key", "k_live_", re.compile(_NOT_IN_WORD + r"[sr]k_live_[A-Za-z0-9]{16}")),
)


def find_secrets(text: str) -> tuple[str, ...]:
    """Return the names of the credential formats found in ``text``.

    Args:
        text: Text to inspect.

    Returns:
        Format names such as ``github_token``, each once; never the matched text.
    """
    found = (name for name, marker, pattern in _PATTERNS if marker in text and pattern.search(text))
    return tuple(dict.fromkeys(found))
