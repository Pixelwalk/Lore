"""Inference engines: LLM manager, Whisper STT wrapper, RAG indexer, and prompts."""

from lore.engine.llm import (
    LlamaServerManager,
    LocalModel,
    STARTER_MODELS,
    StarterModel,
    download_model,
    list_local_models,
)
from lore.engine.prompts import (
    EXA_OBJECTIVE_DESCRIPTION,
    EXA_WHEN_TO_SEARCH_RULE,
    WEB_SEARCH_TOOL_SCHEMA,
    build_system_prompt,
    format_rag_context,
    format_search_context,
)
from lore.engine.rag import LocalRAGIndexer, RagChunkResult
from lore.engine.whisper import WhisperSTT

__all__ = [
    "EXA_OBJECTIVE_DESCRIPTION",
    "EXA_WHEN_TO_SEARCH_RULE",
    "LlamaServerManager",
    "LocalModel",
    "LocalRAGIndexer",
    "RagChunkResult",
    "STARTER_MODELS",
    "StarterModel",
    "WEB_SEARCH_TOOL_SCHEMA",
    "WhisperSTT",
    "build_system_prompt",
    "download_model",
    "format_rag_context",
    "format_search_context",
    "list_local_models",
]
