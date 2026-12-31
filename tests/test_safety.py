"""Tests for safety controls."""

import random
import time

import pytest

from safety.budget import BudgetExceededError, BudgetGuardrail
from safety.circuit_breaker import CircuitBreakerRegistry, CircuitOpenError
from safety.pii import EMAIL_PATTERN, PiiScrubber
from safety.rate_limiter import RateLimitExceededError, TokenBucketRateLimiter


def test_budget_guardrail_hard_rejects_excess_spend() -> None:
    """Budget guardrail should reject spend above the configured cap."""
    guardrail = BudgetGuardrail(cap_usd=1.0)
    guardrail.record_spend("user-a", 0.75)
    with pytest.raises(BudgetExceededError):
        guardrail.assert_can_spend("user-a", 0.30)


def test_budget_guardrail_allows_float_epsilon_near_cap() -> None:
    """Spend that lands a hair over the cap via float drift must still be allowed.

    Recording many small charges that sum *mathematically* to the cap can leave
    ``current_spend`` slightly above the configured USD limit because of IEEE-754
    rounding (for example three ``0.1`` increments totaling ``0.30000000000000004``).
    A strict ``>`` comparison then rejected a zero-cost follow-up even though the
    subject was still at the cap within floating-point noise. ``assert_can_spend``
    must tolerate a tiny epsilon near the cap so legitimate at-cap traffic is not
    blocked.
    """
    guardrail = BudgetGuardrail(cap_usd=0.3)
    for _ in range(3):
        guardrail.record_spend("user-float", 0.1)

    assert guardrail.spent("user-float") > 0.3
    guardrail.assert_can_spend("user-float", 0.0)


def test_circuit_breaker_opens_after_three_failures() -> None:
    """Circuit breaker should open after three consecutive failures."""
    circuit_breakers = CircuitBreakerRegistry(failure_threshold=3, recovery_window_seconds=60.0)
    circuit_breakers.record_failure("openai")
    circuit_breakers.record_failure("openai")
    circuit_breakers.record_failure("openai")
    with pytest.raises(CircuitOpenError):
        circuit_breakers.assert_available("openai")


def test_circuit_breaker_is_available_reports_open_state_without_mutation() -> None:
    """``is_available`` reflects an open circuit and never resets its state."""
    circuit_breakers = CircuitBreakerRegistry(failure_threshold=2, recovery_window_seconds=60.0)

    assert circuit_breakers.is_available("openai") is True

    circuit_breakers.record_failure("openai")
    circuit_breakers.record_failure("openai")

    assert circuit_breakers.is_available("openai") is False
    # The read must not recover the circuit, so assert_available still trips.
    with pytest.raises(CircuitOpenError):
        circuit_breakers.assert_available("openai")


def test_pii_scrubber_redacts_email_and_phone() -> None:
    """PII scrubber should redact email addresses and US phone numbers."""
    scrubber = PiiScrubber(enabled=True)
    redacted = scrubber.scrub_text("Email jane@example.com or call 415-555-1212.")
    assert "[REDACTED_EMAIL]" in redacted
    assert "[REDACTED_PHONE]" in redacted


@pytest.mark.parametrize("unit", ["a.", "-a", "v1.2.3-rc."], ids=["dots", "dashes", "versions"])
@pytest.mark.parametrize("prefix", ["", "b@"], ids=["no-at-sign", "at-sign"])
def test_pii_scrubber_time_does_not_grow_with_the_square_of_the_text(
    prefix: str, unit: str
) -> None:
    """A long run without an address must not stall the gateway (40,000 characters took 6 s)."""
    scrubber = PiiScrubber(enabled=True)
    text = prefix + unit * (200_000 // len(unit))

    started = time.perf_counter()
    assert scrubber.scrub_text(text) == text

    # About 5 ms here; the quadratic search needed minutes for this length.
    assert time.perf_counter() - started < 5


def test_pii_scrubber_finds_exactly_the_addresses_of_the_email_pattern() -> None:
    """The linear search redacts what ``EMAIL_PATTERN`` matches, also in odd neighbourhoods."""
    scrubber = PiiScrubber(enabled=True)
    pieces = ["a", "Z", "1", ".", "-", "_", "%", "+", "@", "\\u0040", "\\", "u", " ", "\n"]
    pieces += ["\u00e9", "\u017f", "\u212a", ".com", "b.co", ","]
    rng = random.Random(7)  # noqa: S311
    texts = ["a@b.com-c@d.org", "a@b.com1@c.org", "a\\u0040b@c.org", "%.x@y.zz", "\u00e9a@b.co"]
    texts += ["".join(rng.choices(pieces, k=rng.randint(1, 14))) for _ in range(20_000)]

    for text in texts:
        assert scrubber.scrub_text(text) == EMAIL_PATTERN.sub("[REDACTED_EMAIL]", text), repr(text)


def test_pii_scrubber_fully_redacts_parenthesized_and_prefixed_phone() -> None:
    """Numbers starting with ``(`` or ``+`` must be redacted whole, with no leak.

    A leading ``\\b`` could not match before the ``(`` of ``(415) 555-1234`` or
    the ``+`` of ``+1 415 555 1234``, so the redaction started mid-number and
    left the ``(``/``+`` dangling outside the placeholder. The whole number,
    including its leading boundary character, must be replaced.
    """
    scrubber = PiiScrubber(enabled=True)

    assert scrubber.scrub_text("call (415) 555-1234 now") == "call [REDACTED_PHONE] now"
    assert scrubber.scrub_text("intl +1 415 555 1234 line") == "intl [REDACTED_PHONE] line"


def test_rate_limiter_rejects_empty_bucket() -> None:
    """Token bucket should reject when insufficient tokens remain."""
    limiter = TokenBucketRateLimiter(capacity=1, refill_per_second=0.0)
    limiter.assert_allowed("key-a")
    with pytest.raises(RateLimitExceededError):
        limiter.assert_allowed("key-a")


def test_pii_scrubber_does_not_forward_duplicate_json_keys_verbatim() -> None:
    """A repeated key must not hide an earlier value from leaf-by-leaf scrubbing.

    ``json.loads`` keeps the last value, so ``{"email": "<escaped email>", "email":
    "safe"}`` looked clean and was returned verbatim, escaped email included.
    """
    scrubber = PiiScrubber(enabled=True)
    document = '{"email": "alice\\u0040example.com", "email": "safe"}'

    scrubbed = scrubber.scrub_json_text(document)

    assert "alice" not in scrubbed
    assert scrubbed == '{"email": "safe"}'


def test_pii_scrubber_redacts_json_escaped_at_signs_in_text() -> None:
    """Text that embeds JSON (several tool-result blocks joined) can escape ``@``."""
    scrubber = PiiScrubber(enabled=True)

    scrubbed = scrubber.scrub_text('Error: {"email": "alice\\u0040example.com"}\nsee logs')

    assert scrubbed == 'Error: {"email": "[REDACTED_EMAIL]"}\nsee logs'


def test_pii_scrubber_keeps_json_number_literals_when_it_redacts() -> None:
    """Re-encoding a scrubbed document must not turn ``1e999`` into ``Infinity`` (not JSON)
    or round high-precision decimals."""
    scrubber = PiiScrubber(enabled=True)
    document = (
        '{"email": "alice@example.com", "amount": 1e999, '
        '"rate": 0.1000000000000000055511151231257827, "count": 12345678901234567890}'
    )

    scrubbed = scrubber.scrub_json_text(document)

    assert scrubbed == (
        '{"email": "[REDACTED_EMAIL]", "amount": 1e999, '
        '"rate": 0.1000000000000000055511151231257827, "count": 12345678901234567890}'
    )
