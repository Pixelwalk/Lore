"""Priority-ordered search router with automatic provider failover."""

from __future__ import annotations

import logging
import re
from typing import Mapping
from urllib.parse import urlparse

from lore.config import ConfigStore
from lore.search.base import SearchProvider, SearchProviderError, SearchResult
from lore.search.exa import ExaSearchAdapter
from lore.search.tavily import TavilySearchAdapter

logger = logging.getLogger(__name__)

_TRANSIT_QUERY_RE = re.compile(
    r"\b(train|trains|sbb|cff|ffs|departure|departures|timetable|schedule|bus|tram|flight|flights|live|delay|delays)\b",
    re.IGNORECASE,
)

_SWISS_TRANSIT_RE = re.compile(
    r"\b(sbb|cff|ffs|zurich|zürich|bern|geneva|genève|basel|lausanne|lugano|luzern|lucerne|swiss|switzerland)\b",
    re.IGNORECASE,
)

_OFFICIAL_TRANSIT_DOMAINS: tuple[str, ...] = ("sbb.ch", "cff.ch", "ffs.ch", "fahrplan.sbb.ch")
_LOW_SIGNAL_DOMAINS: tuple[str, ...] = ("rome2rio.com", "omio.com", "tripadvisor.", "reddit.com")


def _rerank_results(query: str, results: list[SearchResult]) -> list[SearchResult]:
    """Boost authoritative/official domains for transit/live queries and demote PDFs/aggregators."""
    if len(results) <= 1:
        return results

    is_transit = bool(_TRANSIT_QUERY_RE.search(query))
    is_swiss_transit = is_transit and bool(_SWISS_TRANSIT_RE.search(query))

    def _score(item: SearchResult) -> tuple[int, int]:
        url = (item.url or "").lower()
        host = urlparse(url).netloc
        score = 0
        if is_swiss_transit and any(host == d or host.endswith("." + d) for d in _OFFICIAL_TRANSIT_DOMAINS):
            score += 5
        if host.endswith(".gov") or host.endswith(".admin.ch") or host.startswith("docs."):
            score += 2
        if is_transit:
            if url.endswith(".pdf") or ".pdf?" in url:
                score -= 3
            if any(d in host for d in _LOW_SIGNAL_DOMAINS):
                score -= 1
        return (-score, 0)

    # Python's sort is stable, preserving provider rank on ties.
    return sorted(results, key=_score)


class SearchRouter:
    """Routes web search requests across configured providers in priority order."""

    def __init__(
        self,
        config: ConfigStore | None = None,
        *,
        providers: Mapping[str, SearchProvider] | None = None,
    ) -> None:
        self._config = config or ConfigStore()
        if providers is not None:
            self._providers: dict[str, SearchProvider] = dict(providers)
        else:
            self._providers = {
                "exa": ExaSearchAdapter(self._config),
                "tavily": TavilySearchAdapter(self._config),
            }

    def _ordered_enabled_names(self) -> list[str]:
        configured = self._config.get_search_providers()
        ordered = [entry["name"] for entry in configured if entry.get("enabled", True)]
        if not ordered:
            return list(self._providers.keys())
        return ordered

    def search(
        self,
        query: str,
        *,
        objective: str | None = None,
        num_results: int | None = None,
    ) -> list[SearchResult]:
        errors: list[SearchProviderError] = []

        for name in self._ordered_enabled_names():
            adapter = self._providers.get(name)
            if adapter is None:
                logger.warning("Configured search provider %r has no adapter registered", name)
                continue
            if not adapter.is_configured():
                err = SearchProviderError(name, "API key missing; failing over")
                logger.info("%s", err)
                errors.append(err)
                continue
            try:
                raw_results = adapter.search(query, objective=objective, num_results=num_results)
                return _rerank_results(query, raw_results)
            except SearchProviderError as exc:
                logger.warning("Search provider %s failed: %s; trying next", name, exc)
                errors.append(exc)
            except Exception as exc:  # pragma: no cover - defensive guard
                err = SearchProviderError(name, f"Unexpected error: {exc}")
                logger.warning("Search provider %s raised unexpected error: %s", name, exc)
                errors.append(err)

        summary = "; ".join(str(e) for e in errors) if errors else "No search providers enabled"
        raise SearchProviderError("router", f"All search providers failed: {summary}")
