"""Base provider adapter interface."""

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from router.prompt_cache import PromptCacheRates
from router.response_format import ResponseFormat
from router.schemas import ChatMessage, ProviderResponse, ToolConfig


class ProviderError(RuntimeError):
    """Raised when a provider request fails.

    ``status_code`` is the provider's HTTP status when it answered with an error,
    or ``None`` when no response was received (missing credentials, network).
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        """Initialize the error.

        Args:
            message: Human-readable failure description.
            status_code: Provider HTTP status, when the provider answered.
        """
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class IndexedVector:
    """One embedding vector and the position of the input it belongs to."""

    index: int
    values: Sequence[float]


@dataclass(frozen=True, slots=True)
class ProviderEmbeddings:
    """A provider's answer to an embeddings call, before the router checks it.

    ``vectors`` keep the provider's order. ``input_tokens`` is ``None`` when the
    provider reported no usable count, and ``reported_model`` when it did not say
    which model ran.
    """

    vectors: tuple[IndexedVector, ...]
    input_tokens: int | None
    reported_model: str | None = None


class BaseProviderAdapter(ABC):
    """Provider adapter contract for model completion backends.

    ``tool_config`` is passed only for requests that offer tools (as a keyword
    argument), so adapters written before tool calling keep serving tool-free
    requests. Adapters translate it, assistant ``tool_calls``, and ``tool``
    results to their provider's function-calling format and report the model's
    calls in ``ProviderResponse.tool_calls``. Adapters never execute tools.

    ``response_format`` is passed the same way, and only to adapters whose
    :meth:`supports_response_format` accepts its type.
    """

    provider_name: str

    async def _complete_once(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        """Call :meth:`complete`, passing only the options the request uses.

        ``stream`` implementations that wrap ``complete`` use this so subclasses
        overriding ``complete`` without those options keep working.
        """
        options: dict[str, Any] = {}
        if tool_config is not None:
            options["tool_config"] = tool_config
        if response_format is not None:
            options["response_format"] = response_format
        return await self.complete(model, messages, max_tokens, **options)

    def supports_response_format(self, model: str, format_type: str) -> bool:
        """Return whether the adapter can ask ``model`` for this kind of JSON output.

        The router skips a model that cannot. The default is ``False``, so an
        adapter written before ``response_format`` never drops it silently.

        Args:
            model: Provider model name.
            format_type: ``json_object`` or ``json_schema``.

        Returns:
            ``True`` when ``complete`` and ``stream`` honor the format.
        """
        del model, format_type
        return False

    def supports_image_input(self, model: str, mime_type: str) -> bool:
        """Return whether the adapter sends images of this type to ``model``.

        The router skips a model that cannot take every image of a request. The
        default is ``False``, so an adapter that reads only ``ChatMessage.content``
        never drops ``ChatMessage.parts`` silently.

        Args:
            model: Provider model name.
            mime_type: ``image/png``, ``image/jpeg``, ``image/webp``, or ``image/gif``.

        Returns:
            ``True`` when ``complete`` and ``stream`` translate ``ChatMessage.parts``.
        """
        del model, mime_type
        return False

    @abstractmethod
    async def complete(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> ProviderResponse:
        """Return a non-streaming completion.

        Args:
            model: Provider model name.
            messages: Chat messages.
            max_tokens: Maximum completion tokens.
            tool_config: Tools offered to the model, when the request has any.
            response_format: JSON output the answer must have, when the request sets one.

        Returns:
            Normalized provider response.
        """

    @abstractmethod
    def stream(
        self,
        model: str,
        messages: list[ChatMessage],
        max_tokens: int,
        tool_config: ToolConfig | None = None,
        response_format: ResponseFormat | None = None,
    ) -> AsyncIterator[str | ProviderResponse]:
        """Stream completion chunks.

        Args:
            model: Provider model name.
            messages: Chat messages.
            max_tokens: Maximum completion tokens.
            tool_config: Tools offered to the model, when the request has any.
            response_format: JSON output the answer must have, when the request sets one.

        Yields:
            Text chunks from the provider, optionally followed by one final
            ``ProviderResponse`` carrying provider-reported usage, cost, and stop
            reason. Streams that end without it are accounted from estimates.
            An adapter that holds the whole answer yields the ``ProviderResponse``
            first: the router then records the cost before it sends any text, so
            a client that stops reading is still charged.
            Tool calls arrive only in that final ``ProviderResponse``.
        """

    async def embed(
        self, model: str, texts: Sequence[str], dimensions: int | None = None
    ) -> ProviderEmbeddings:
        """Return one embedding vector per text.

        Args:
            model: Provider embedding model name.
            texts: Texts to embed.
            dimensions: Requested vector length; ``None`` for the model's default.

        Returns:
            The provider's vectors and reported input tokens.

        Raises:
            ProviderError: If the call fails. Adapters without embedding models
                keep this default, which always raises.
        """
        del model, texts, dimensions
        raise ProviderError(f"the {self.provider_name} adapter has no embedding models")

    @abstractmethod
    def estimate_cost(
        self, model: str, input_tokens: int, output_tokens: int, *, at: datetime | None = None
    ) -> float:
        """Estimate completion cost.

        Args:
            model: Provider model name.
            input_tokens: Estimated input tokens.
            output_tokens: Estimated output tokens.
            at: Instant whose list prices apply: a ``router.config.PRICE_SCHEDULE``
                change in effect then replaces the static price. Defaults to now.

        Returns:
            Estimated cost in USD.
        """

    def prompt_cache_rates(
        self, model: str, input_tokens: int, *, at: datetime | None = None
    ) -> PromptCacheRates | None:
        """Return the rates of prompt tokens read from or written to the provider's cache.

        Args:
            model: Provider model name.
            input_tokens: All input tokens of the request (selects a long-prompt tier).
            at: Instant whose list prices apply; defaults to now.

        Returns:
            The rates, or ``None`` when the provider documents none, so every
            input token bills at the full rate. That is the default.
        """
        del model, input_tokens, at
        return None

    def bill(
        self, model: str, response: ProviderResponse, *, at: datetime | None = None
    ) -> ProviderResponse:
        """Return ``response`` with its cost at the list prices in effect at ``at``.

        Unlike ``estimate_cost``, which assumes no cache hit, this applies the
        prompt-cache usage the provider reported.

        Args:
            model: Provider model name whose prices apply.
            response: Normalized provider response with its token counts.
            at: Instant whose list prices apply; defaults to now.
        """
        return response.billed(
            self.estimate_cost(model, response.input_tokens, response.output_tokens, at=at),
            self.prompt_cache_rates(model, response.input_tokens, at=at),
        )

    def has_price(self, model: str) -> bool:
        """Return whether ``estimate_cost`` knows the price of ``model``.

        Adapters with a static price table return ``False`` for models missing
        from it, for which ``estimate_cost`` returns 0.0; the router then bills
        the model's catalog prices instead. The default trusts ``estimate_cost``.

        Args:
            model: Provider model name.

        Returns:
            ``True`` when the adapter prices ``model``.
        """
        del model
        return True

    @abstractmethod
    async def health_check(self) -> bool:
        """Check provider availability.

        Returns:
            True when the provider is available.
        """
