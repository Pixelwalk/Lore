"""Shared search schema, exceptions, and provider base class for Lore."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(slots=True)
class SearchResult:
    """Normalized web search result across all search providers."""

    title: str
    url: str
    content: str
    published_date: str | None = None
    provider: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SearchProviderError(RuntimeError):
    """Raised when a search provider fails (missing key, HTTP error, rate limit, etc.)."""

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(f"[{provider}] {message}")
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable


class SearchProvider(ABC):
    """Abstract base class for web search provider adapters."""

    name: str
    env_var: str

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if an API key is available."""

    @abstractmethod
    def search(
        self,
        query: str,
        *,
        objective: str | None = None,
        num_results: int | None = None,
    ) -> list[SearchResult]:
        """Execute a web search and return normalized results."""
