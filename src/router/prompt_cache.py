"""Token counts and prices of a provider's prompt cache.

Providers keep recently seen prompt prefixes and bill a repeated prefix at a
lower rate (a cache read). Some also bill storing a prefix at a higher rate (a
cache write). This is not the gateway's own response cache, which returns a stored
answer without calling a provider.
"""

from pydantic import BaseModel, ConfigDict, Field

# Almost twice the largest context window of a priced model: larger counts are not usage.
MAX_TOKEN_COUNT = 2_000_000


class PromptCacheUsage(BaseModel):
    """Prompt tokens a provider read from and wrote to its prompt cache.

    The counts do not overlap, and both are part of the request's input tokens.

    Attributes:
        cached_tokens: Tokens read from the cache.
        write_tokens: Tokens written to the cache, at any lifetime.
        long_write_tokens: The part of ``write_tokens`` written with the provider's
            longer lifetime (Anthropic and Kimi 1 hour, OpenAI 12 hours).
    """

    model_config = ConfigDict(frozen=True)

    cached_tokens: int = Field(default=0, ge=0)
    write_tokens: int = Field(default=0, ge=0)
    long_write_tokens: int = Field(default=0, ge=0)

    def within(self, input_tokens: int) -> "PromptCacheUsage":
        """Return the counts that can be true for a prompt of ``input_tokens``.

        A count that does not fit the prompt is dropped, so those tokens are
        billed at the full input rate. Reads are dropped before writes: a wrong
        read would make the request too cheap. Lifetimes that contradict the
        written total are dropped too, so those writes bill at the default rate.

        Args:
            input_tokens: All input tokens of the request.
        """
        writes = self.write_tokens if self.write_tokens <= input_tokens else 0
        return PromptCacheUsage(
            cached_tokens=self.cached_tokens if self.cached_tokens + writes <= input_tokens else 0,
            write_tokens=writes,
            long_write_tokens=self.long_write_tokens if self.long_write_tokens <= writes else 0,
        )


def write_split(written: int | None, short: int, long: int) -> tuple[int, int]:
    """Return ``(written, long-lived)`` tokens from a provider's total and its split.

    Args:
        written: Reported total, or ``None`` when the provider sent none.
        short: Tokens written with the default lifetime.
        long: Tokens written with the longer lifetime.

    Returns:
        The total and the long-lived part of it. A split that does not add up to
        the reported total is ignored, so no token moves to the dearer rate.
    """
    if written is None:
        return short + long, long
    return written, long if short + long == written else 0


class PromptCacheRates(BaseModel):
    """USD per 1K input tokens for one request; ``None`` means the full input rate.

    Attributes:
        input: Rate of tokens that did not touch the cache.
        cached: Rate of tokens read from the cache.
        write: Rate of tokens written with the provider's default lifetime.
        long_write: Rate of tokens written with the longer lifetime.
        writes_by_default: Whether the provider stores prompts on its own, so any
            request may be charged ``write`` for its whole prompt.
    """

    model_config = ConfigDict(frozen=True)

    input: float = Field(ge=0.0)
    cached: float | None = Field(default=None, ge=0.0)
    write: float | None = Field(default=None, ge=0.0)
    long_write: float | None = Field(default=None, ge=0.0)
    writes_by_default: bool = False

    def write_premium(self, input_tokens: int) -> float:
        """Return what storing the whole prompt could add to the full input price, in USD."""
        if not self.writes_by_default or self.write is None:
            return 0.0
        return (input_tokens / 1000.0) * max(0.0, self.write - self.input)

    def savings(self, usage: PromptCacheUsage) -> float:
        """Return how much less than the full input rate ``usage`` costs, in USD.

        The amount is negative when the write surcharge exceeds the read discount.
        """
        billed = (
            (usage.cached_tokens, self.cached),
            (usage.write_tokens - usage.long_write_tokens, self.write),
            (usage.long_write_tokens, self.long_write),
        )
        return sum(
            (tokens / 1000.0) * (self.input - rate) for tokens, rate in billed if rate is not None
        )
