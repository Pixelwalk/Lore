"""Tavily web search adapter."""

from __future__ import annotations

import json
import os
from typing import Any

import requests

from lore.config import ConfigStore
from lore.search.base import SearchProvider, SearchProviderError, SearchResult

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_RESULTS = 5


class TavilySearchAdapter(SearchProvider):
    """Adapter for Tavily's POST /search endpoint."""

    name = "tavily"
    env_var = "TAVILY_API_KEY"

    def __init__(
        self,
        config: ConfigStore | None = None,
        *,
        api_key: str | None = None,
        session: requests.Session | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._config = config
        self._explicit_api_key = api_key
        self._session = session or requests.Session()
        self.timeout = timeout

    def _resolve_api_key(self) -> str:
        if self._explicit_api_key:
            return self._explicit_api_key.strip()
        if self._config is not None:
            for provider in self._config.get_search_providers():
                if provider["name"] == self.name and provider["api_key"].strip():
                    return provider["api_key"].strip()
        return os.environ.get(self.env_var, "").strip()

    def is_configured(self) -> bool:
        return bool(self._resolve_api_key())

    def search(
        self,
        query: str,
        *,
        objective: str | None = None,
        num_results: int | None = None,
    ) -> list[SearchResult]:
        del objective  # Tavily search API does not use a separate objective field.
        api_key = self._resolve_api_key()
        if not api_key:
            raise SearchProviderError(self.name, "API key not configured", retryable=True)

        payload: dict[str, Any] = {
            "api_key": api_key,
            "query": query,
            "search_depth": "basic",
            "max_results": int(num_results) if num_results is not None else DEFAULT_MAX_RESULTS,
        }

        try:
            response = self._session.post(
                TAVILY_SEARCH_URL,
                headers={"Content-Type": "application/json"},
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise SearchProviderError(self.name, f"Request failed: {exc}") from exc

        if response.status_code == 429:
            raise SearchProviderError(
                self.name, "Rate limit exceeded (HTTP 429)", status_code=429
            )
        if response.status_code >= 400:
            raise SearchProviderError(
                self.name,
                f"HTTP {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
            )

        try:
            response.encoding = "utf-8"
            data = json.loads(response.content.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise SearchProviderError(self.name, f"Invalid JSON response: {exc}") from exc

        results: list[SearchResult] = []
        for item in data.get("results", []):
            results.append(
                SearchResult(
                    title=str(item.get("title") or "").strip(),
                    url=str(item.get("url") or "").strip(),
                    content=str(item.get("content") or "").strip(),
                    published_date=item.get("published_date") or None,
                    provider=self.name,
                )
            )
        return results
