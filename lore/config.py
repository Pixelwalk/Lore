"""SQLite-backed configuration store for Lore."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path.home() / ".config" / "lore" / "lore.db"
LLM_MODELS_DIR = Path.home() / ".local" / "share" / "lore" / "models" / "llm"
WHISPER_MODELS_DIR = Path.home() / ".local" / "share" / "lore" / "models" / "whisper"

VALID_THEMES = ("system", "light", "dark")
VALID_SEARCH_MODES = ("auto", "local", "web")
VALID_BACKGROUND_STYLES = ("frosted", "solid")

DEFAULT_SETTINGS: dict[str, str] = {
    "llm_model_path": "",
    "llm_model_name": "",
    "llm_idle_unload_minutes": "10",
    "whisper_model_name": "small.en",
    "search_mode": "auto",
    "hotkey_binding": "Super+Shift+F23",
    "hotkey_long_press_ms": "300",
    "theme": "system",
    "background_style": "frosted",
    "overlay_top_offset_pct": "20",
}

DEFAULT_SEARCH_PROVIDERS: list[tuple[str, int]] = [
    ("exa", 0),
    ("tavily", 1),
]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_providers (
    name TEXT PRIMARY KEY,
    priority INTEGER NOT NULL,
    api_key TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS indexed_directories (
    path TEXT PRIMARY KEY,
    added_at TEXT NOT NULL
);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ConfigStore:
    """Manages persistent Lore settings in SQLite."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            for key, default_val in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (key, default_val, now),
                )
            for name, priority in DEFAULT_SEARCH_PROVIDERS:
                conn.execute(
                    "INSERT OR IGNORE INTO search_providers (name, priority, api_key, enabled) "
                    "VALUES (?, ?, '', 1)",
                    (name, priority),
                )

    def get(self, key: str, default: Any = None) -> Any:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row is not None else default

    def set(self, key: str, value: Any) -> None:
        if key == "theme" and str(value) not in VALID_THEMES:
            raise ValueError(f"Invalid theme {value!r}; expected one of {VALID_THEMES}")
        if key == "search_mode" and str(value) not in VALID_SEARCH_MODES:
            raise ValueError(
                f"Invalid search_mode {value!r}; expected one of {VALID_SEARCH_MODES}"
            )
        if key == "background_style" and str(value) not in VALID_BACKGROUND_STYLES:
            raise ValueError(
                f"Invalid background_style {value!r}; expected one of {VALID_BACKGROUND_STYLES}"
            )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value), _utc_now()),
            )

    def get_background_style(self) -> str:
        val = str(self.get("background_style", "frosted") or "frosted").lower()
        return val if val in VALID_BACKGROUND_STYLES else "frosted"

    def set_background_style(self, style: str) -> None:
        self.set("background_style", style.lower())

    def load_all(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            data: dict[str, Any] = {row["key"]: row["value"] for row in rows}
            data["llm_idle_unload_minutes"] = int(data.get("llm_idle_unload_minutes", "10"))
            data["hotkey_long_press_ms"] = int(data.get("hotkey_long_press_ms", "300"))
            data["search_providers"] = self.get_search_providers()
            data["indexed_directories"] = self.get_indexed_directories()
            return data

    def get_search_providers(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT name, priority, api_key, enabled FROM search_providers "
                "ORDER BY priority ASC, name ASC"
            ).fetchall()
            return [
                {
                    "name": row["name"],
                    "priority": row["priority"],
                    "api_key": row["api_key"],
                    "enabled": bool(row["enabled"]),
                }
                for row in rows
            ]

    def set_search_provider(
        self,
        name: str,
        *,
        api_key: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT name FROM search_providers WHERE name = ?", (name,)
            ).fetchone()
            if existing is None:
                max_row = conn.execute(
                    "SELECT COALESCE(MAX(priority), -1) AS max_p FROM search_providers"
                ).fetchone()
                conn.execute(
                    "INSERT INTO search_providers (name, priority, api_key, enabled) VALUES (?, ?, ?, ?)",
                    (name, int(max_row["max_p"]) + 1, api_key or "", int(enabled if enabled is not None else True)),
                )
                return
            if api_key is not None:
                conn.execute(
                    "UPDATE search_providers SET api_key = ? WHERE name = ?",
                    (api_key, name),
                )
            if enabled is not None:
                conn.execute(
                    "UPDATE search_providers SET enabled = ? WHERE name = ?",
                    (int(enabled), name),
                )

    def set_search_provider_order(self, ordered_names: list[str]) -> None:
        with self._connect() as conn:
            for idx, name in enumerate(ordered_names):
                conn.execute(
                    "UPDATE search_providers SET priority = ? WHERE name = ?",
                    (idx, name),
                )

    def get_indexed_directories(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT path FROM indexed_directories ORDER BY path ASC"
            ).fetchall()
            return [row["path"] for row in rows]

    def add_indexed_directory(self, path: Path | str) -> str:
        normalized = os.path.abspath(os.path.expanduser(str(path)))
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO indexed_directories (path, added_at) VALUES (?, ?)",
                (normalized, _utc_now()),
            )
        return normalized

    def remove_indexed_directory(self, path: Path | str) -> None:
        normalized = os.path.abspath(os.path.expanduser(str(path)))
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM indexed_directories WHERE path = ?",
                (normalized,),
            )


def ensure_model_dirs() -> tuple[Path, Path]:
    """Ensure default LLM and Whisper model directories exist."""
    LLM_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    WHISPER_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    return LLM_MODELS_DIR, WHISPER_MODELS_DIR
