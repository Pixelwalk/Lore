"""Web search adapters and failover router for Lore."""

from lore.search.base import SearchProvider, SearchProviderError, SearchResult
from lore.search.exa import ExaSearchAdapter
from lore.search.router import SearchRouter
from lore.search.tavily import TavilySearchAdapter

__all__ = [
    "ExaSearchAdapter",
    "SearchProvider",
    "SearchProviderError",
    "SearchResult",
    "SearchRouter",
    "TavilySearchAdapter",
]
