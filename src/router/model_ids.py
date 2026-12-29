"""Canonical provider model IDs for the built-in catalog and routing policy.

Refreshed for the December 2026 line-ups (verified 2026-12-13; Google re-checked
2026-12-24, Kimi 2026-12-29): OpenAI GPT-6.3 / GPT-6.2 / GPT-6, Anthropic Claude
5.5 / Fable 5.2, Google Gemini 4 / 3.8, and Kimi K3.1 / K3.2. Strategies and the
default catalog import from here so README, routing rules, and adapter cost tables
stay aligned.
"""

from collections.abc import Container, Mapping

OPENAI_FRONTIER_MODEL = "gpt-6.3-astra"
OPENAI_BALANCED_MODEL = "gpt-6-luna"
OPENAI_EVERYDAY_MODEL = "gpt-6.2-sol"
# Superseded by GPT-6.3 Astra (verified 2026-12-13) / GPT-6.2 Astra (2026-11-17)
# but still served by OpenAI. Not catalog roles (``*_MODEL`` constants are the
# default catalog's roles); kept as their own constants so capability and
# context-window entries survive role changes for operators who pin them in a
# custom catalog.
OPENAI_SUPERSEDED_FRONTIER_6_2_ID = "gpt-6.2-astra"
OPENAI_SUPERSEDED_FRONTIER_ID = "gpt-6-astra"
ANTHROPIC_SAFETY_MODEL = "claude-opus-5-5"
ANTHROPIC_FAST_MODEL = "claude-haiku-5-5"
GEMINI_PRO_MODEL = "gemini-4-carbon"
GEMINI_FLASH_MODEL = "gemini-3.8-flash"
GEMINI_FRONTIER_MODEL = "gemini-4-neon"
MOONSHOT_BALANCED_MODEL = "kimi-k3.1-pro"
# Deprecated by Google on 2026-12-01; from 2026-12-15 the Gemini API answers every
# request to it with Gemini 4 Carbon at Carbon rates. Carbon took over the Google
# pro role; this constant keeps Argon's capability and context-window entries for
# operators who still pin it in a custom catalog.
GEMINI_DEPRECATED_PRO_ID = "gemini-4-argon"

# Google's workhorse for high-volume and everyday work, released 2026-12-18, and the
# model it succeeds at the same price. Google serves both and has announced no
# shutdown date for Hydrogen. Neither is a default catalog role: one more Google
# model there would move mid-tier traffic off Claude Haiku 5.5 at 15x its price and
# push the last non-Google model out of the three-entry fallback chains.
GEMINI_EVERYDAY_ID = "gemini-helium"
GEMINI_SUPERSEDED_EVERYDAY_ID = "gemini-4-hydrogen"

# Kimi's first Flash model, for high-volume and latency-sensitive work. It
# complements Kimi K3.1 Pro, which keeps the default Moonshot role, so operators
# opt in through a custom catalog.
MOONSHOT_EVERYDAY_ID = "kimi-k3.2-flash"

# Former default-catalog models that nexus still accepts, mapped to the catalog
# model that took over their role at the same list price.
CATALOG_SUCCESSORS: Mapping[str, str] = {
    GEMINI_DEPRECATED_PRO_ID: GEMINI_PRO_MODEL,
    OPENAI_SUPERSEDED_FRONTIER_6_2_ID: OPENAI_FRONTIER_MODEL,
}

# Provider limits shared by the catalog and adapter cost tables (2026-11-19).
# GPT-6 and GPT-6.2 models accept at most 922K input tokens of their 1.05M
# window, and both GPT-6.x (above 272K input tokens) and Claude Haiku 5.5 (above
# 100K prompt tokens) bill the whole request at long-prompt rates.
GPT6_MAX_INPUT_TOKENS = 922_000
GPT6_LONG_PROMPT_THRESHOLD_TOKENS = 272_000
HAIKU_5_5_LONG_PROMPT_THRESHOLD_TOKENS = 100_000


def resolve_catalog_model(model: str, catalog: Container[str]) -> str:
    """Return the catalog model that serves requests and settings naming ``model``.

    Args:
        model: Model id from a request or a setting.
        catalog: Model ids the router can dispatch.

    Returns:
        ``model`` when the catalog lists it; otherwise its ``CATALOG_SUCCESSORS``
        entry when the catalog lists that; otherwise ``model`` unchanged.
    """
    if model in catalog:
        return model
    successor = CATALOG_SUCCESSORS.get(model)
    if successor is not None and successor in catalog:
        return successor
    return model
