"""System prompt builder for local, web, and auto modes (with Exa search guidance)."""

from __future__ import annotations

from typing import Literal, Sequence

from lore.search.base import SearchResult

PromptMode = Literal["local", "web", "auto"]

# Verbatim guidance from Exa's official build-with-exa skill.
EXA_WHEN_TO_SEARCH_RULE = (
    "Call web_search before answering unless you're certain the answer can't have "
    "changed since your training cutoff."
)

EXA_OBJECTIVE_DESCRIPTION = (
    "Goal for this search turn; say which documents should rank first, which "
    "should be excluded, and what specific facts or figures to pull from them."
)

WEB_SEARCH_TOOL_SCHEMA: dict = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Search the live web and return the most relevant URLs and highlights. "
            "Use for fresh information beyond the model's training data. "
            "Write natural-language queries encoding subject, constraints, and time window."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language search query describing what to retrieve.",
                },
                "objective": {
                    "type": "string",
                    "description": EXA_OBJECTIVE_DESCRIPTION,
                },
            },
            "required": ["query", "objective"],
        },
    },
}

_BASE_PROMPT = (
    "You are Lore, a fast, concise, privacy-first local AI assistant running on Fedora Linux. "
    "Answer directly and clearly. Prefer accurate, practical responses over filler."
)

_GROUNDING_RULES = (
    "Ground every factual claim about current events, versions, or external facts strictly "
    "in the provided web search snippets. Do not fabricate facts, quotes, dates, or URLs. "
    "Cite supporting sources inline using markdown links in the form [Title](URL) only when helpful. "
    "Do not append trailing numeric citation lists like [1] [2] [3] — clickable source chips "
    "are already displayed below your answer. "
    "If the provided snippets do not contain enough information to answer reliably, say so plainly."
)

_LIVE_DATA_GUARDRAIL = (
    "For live or real-time queries (such as train/flight departures, transit schedules, live "
    "prices, weather conditions, or sports scores), never invent or extrapolate a live time, "
    "price, or status from static pages or PDF timetables. State clearly that live status "
    "should be checked on the official live board and link the official source URL."
)


def format_search_context(results: Sequence[SearchResult]) -> str:
    """Format normalized search results into a compact context block for the LLM."""
    if not results:
        return "No web search results were returned."

    blocks: list[str] = []
    for idx, item in enumerate(results, start=1):
        header = f"[{idx}] {item.title or 'Untitled'} — {item.url}"
        if item.published_date:
            header += f" (Published: {item.published_date})"
        snippet = item.content.strip() or "(No snippet extracted)"
        blocks.append(f"{header}\n{snippet}")
    return "\n\n".join(blocks)


def format_rag_context(results: Sequence[object]) -> str:
    """Format local RAG chunk matches into a compact context block for the LLM."""
    if not results:
        return ""
    blocks: list[str] = []
    for idx, item in enumerate(results, start=1):
        path = getattr(item, "path", "")
        chunk_index = getattr(item, "chunk_index", 0)
        content = str(getattr(item, "content", "")).strip()
        blocks.append(f"[Local {idx}] {path} (chunk {chunk_index})\n{content}")
    return "\n\n".join(blocks)


def build_system_prompt(
    mode: PromptMode = "local",
    *,
    search_results: Sequence[SearchResult] | None = None,
    rag_results: Sequence[object] | None = None,
) -> str:
    """Build the system prompt for 'local', 'web', or 'auto' mode."""
    if mode not in ("local", "web", "auto"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'local', 'web', or 'auto'")

    parts: list[str] = [_BASE_PROMPT]

    if mode == "local":
        parts.append(
            "You are operating in offline local mode with no web access. "
            "If the user asks for live or real-time facts you cannot verify, note that clearly."
        )
        if rag_results:
            parts.append("Local File Context:\n" + format_rag_context(rag_results))
    elif mode == "web":
        parts.append(_GROUNDING_RULES)
        parts.append(_LIVE_DATA_GUARDRAIL)
        if search_results is not None:
            parts.append("Web Search Snippets:\n" + format_search_context(search_results))
    else:  # auto
        parts.append(EXA_WHEN_TO_SEARCH_RULE)
        parts.append(
            "When issuing a web_search call, write natural-language queries that encode "
            "the subject, constraints, and any time window (for example 'latest', 'recent', "
            "or a year). Do not put filtering instructions like 'only', 'include', or 'exclude' "
            "in the query—express source priorities and required facts in the objective field. "
            "Only prefix a query with 'Prefer a specific primary or official answer page.' "
            "for research questions that a primary or official source should settle."
        )
        parts.append(_GROUNDING_RULES)
        parts.append(_LIVE_DATA_GUARDRAIL)
        if rag_results:
            parts.append("Local File Context:\n" + format_rag_context(rag_results))
        if search_results is not None:
            parts.append("Web Search Snippets:\n" + format_search_context(search_results))

    return "\n\n".join(parts)
