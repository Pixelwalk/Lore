"""Lightweight local file RAG indexer backed by sqlite-vec."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import sqlite3
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from lore.config import ConfigStore

logger = logging.getLogger(__name__)

DEFAULT_RAG_DB_PATH = Path.home() / ".local" / "share" / "lore" / "rag.db"
DEFAULT_EMBEDDING_DIM = 256
DEFAULT_CHUNK_CHARS = 900
DEFAULT_CHUNK_OVERLAP = 120

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".md",
        ".txt",
        ".py",
        ".rs",
        ".js",
        ".ts",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
        ".sh",
    }
)

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "__pycache__",
        "target",
        "build",
    }
)

_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")


@dataclass(slots=True)
class RagChunkResult:
    """Ranked local RAG match returned by LocalRAGIndexer.search()."""

    path: str
    chunk_index: int
    content: str
    score: float


def _embed_text_hash(text: str, dim: int = DEFAULT_EMBEDDING_DIM) -> list[float]:
    """Deterministic L2-normalized feature-hashing embedding fallback (no GGUF required)."""
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return vec
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "little")
        idx = h % dim
        sign = 1.0 if ((h >> 63) == 0) else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0.0:
        vec = [v / norm for v in vec]
    return vec


def _pack_f32(vec: Iterable[float]) -> bytes:
    items = list(vec)
    return struct.pack(f"<{len(items)}f", *items)


def _chunk_text(
    text: str,
    chunk_size: int = DEFAULT_CHUNK_CHARS,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= chunk_size:
        return [stripped]
    chunks: list[str] = []
    start = 0
    step = max(1, chunk_size - overlap)
    while start < len(stripped):
        piece = stripped[start : start + chunk_size].strip()
        if piece:
            chunks.append(piece)
        start += step
    return chunks


class LocalRAGIndexer:
    """Incremental local document indexer backed by sqlite-vec."""

    def __init__(
        self,
        config: ConfigStore | None = None,
        *,
        db_path: Path | str | None = None,
        embedding_dim: int = DEFAULT_EMBEDDING_DIM,
    ) -> None:
        self._config = config or ConfigStore()
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_RAG_DB_PATH
        self.embedding_dim = embedding_dim
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._vec_enabled = False
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        try:
            import sqlite_vec

            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            self._vec_enabled = True
        except Exception as exc:
            logger.debug("sqlite-vec extension unavailable (%s); using Python cosine fallback", exc)
            self._vec_enabled = False
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS files (
                    path TEXT PRIMARY KEY,
                    mtime REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    embedding BLOB NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path);
                """
            )
            if self._vec_enabled:
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
                        chunk_id INTEGER PRIMARY KEY,
                        embedding float[{self.embedding_dim}]
                    );
                    """
                )

    def _iter_source_files(self, directories: Iterable[Path | str]) -> list[Path]:
        files: list[Path] = []
        for raw_dir in directories:
            root = Path(raw_dir).expanduser().resolve()
            if not root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [
                    d for d in dirnames if not d.startswith(".") and d not in IGNORED_DIRS
                ]
                for name in filenames:
                    if name.startswith("."):
                        continue
                    candidate = Path(dirpath) / name
                    if candidate.suffix.lower() in SUPPORTED_EXTENSIONS and candidate.is_file():
                        files.append(candidate.resolve())
        return files

    def _delete_file_entries(self, conn: sqlite3.Connection, file_path: str) -> None:
        if self._vec_enabled:
            rows = conn.execute("SELECT id FROM chunks WHERE path = ?", (file_path,)).fetchall()
            for row in rows:
                conn.execute("DELETE FROM vec_chunks WHERE chunk_id = ?", (row["id"],))
        conn.execute("DELETE FROM chunks WHERE path = ?", (file_path,))
        conn.execute("DELETE FROM files WHERE path = ?", (file_path,))

    def index_directories(self, directories: Iterable[Path | str] | None = None) -> dict[str, int]:
        """Incrementally index configured (or provided) directories based on file mtime."""
        target_dirs = (
            list(directories)
            if directories is not None
            else self._config.get_indexed_directories()
        )
        discovered = self._iter_source_files(target_dirs)
        discovered_set = {str(p) for p in discovered}

        indexed_files = 0
        skipped_files = 0
        removed_files = 0
        indexed_chunks = 0

        with self._connect() as conn:
            existing_rows = conn.execute("SELECT path, mtime FROM files").fetchall()
            existing_map = {row["path"]: float(row["mtime"]) for row in existing_rows}

            # Prune deleted files.
            for stale_path in set(existing_map.keys()) - discovered_set:
                self._delete_file_entries(conn, stale_path)
                removed_files += 1

            for file_path in discovered:
                path_str = str(file_path)
                try:
                    mtime = file_path.stat().st_mtime
                except OSError:
                    continue
                if existing_map.get(path_str) == mtime:
                    skipped_files += 1
                    continue

                try:
                    text = file_path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue

                chunks = _chunk_text(text)
                self._delete_file_entries(conn, path_str)
                conn.execute(
                    "INSERT INTO files (path, mtime) VALUES (?, ?)",
                    (path_str, mtime),
                )
                for idx, chunk_text in enumerate(chunks):
                    blob = _pack_f32(_embed_text_hash(chunk_text, self.embedding_dim))
                    cur = conn.execute(
                        "INSERT INTO chunks (path, chunk_index, content, embedding) "
                        "VALUES (?, ?, ?, ?)",
                        (path_str, idx, chunk_text, blob),
                    )
                    if self._vec_enabled and cur.lastrowid is not None:
                        conn.execute(
                            "INSERT INTO vec_chunks (chunk_id, embedding) VALUES (?, ?)",
                            (int(cur.lastrowid), blob),
                        )
                    indexed_chunks += 1
                indexed_files += 1

        return {
            "indexed_files": indexed_files,
            "skipped_files": skipped_files,
            "removed_files": removed_files,
            "indexed_chunks": indexed_chunks,
        }

    def search(self, query: str, *, top_k: int = 5) -> list[RagChunkResult]:
        """Return the top_k most relevant local document chunks for query."""
        q_vec = _embed_text_hash(query, self.embedding_dim)
        if not any(q_vec):
            return []
        q_blob = _pack_f32(q_vec)

        with self._connect() as conn:
            if self._vec_enabled:
                rows = conn.execute(
                    """
                    SELECT c.path, c.chunk_index, c.content, v.distance
                    FROM vec_chunks v
                    JOIN chunks c ON c.id = v.chunk_id
                    WHERE v.embedding MATCH ? AND k = ?
                    ORDER BY v.distance ASC
                    """,
                    (q_blob, int(top_k)),
                ).fetchall()
                results: list[RagChunkResult] = []
                for row in rows:
                    dist = float(row["distance"])
                    score = max(0.0, 1.0 - (dist * dist) / 2.0)
                    results.append(
                        RagChunkResult(
                            path=row["path"],
                            chunk_index=int(row["chunk_index"]),
                            content=row["content"],
                            score=score,
                        )
                    )
                return results

            # Fallback cosine similarity if sqlite-vec extension fails to load.
            rows = conn.execute("SELECT path, chunk_index, content, embedding FROM chunks").fetchall()
            scored: list[RagChunkResult] = []
            for row in rows:
                emb = struct.unpack(f"<{self.embedding_dim}f", row["embedding"])
                score = sum(a * b for a, b in zip(q_vec, emb))
                scored.append(
                    RagChunkResult(
                        path=row["path"],
                        chunk_index=int(row["chunk_index"]),
                        content=row["content"],
                        score=score,
                    )
                )
            scored.sort(key=lambda r: r.score, reverse=True)
            return scored[:top_k]
