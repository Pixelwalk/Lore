"""llama-server lifecycle manager, streaming client, and Hugging Face model manager."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import requests
from huggingface_hub import hf_hub_download

from lore.config import ConfigStore, LLM_MODELS_DIR

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LLAMA_SERVER_BIN = PROJECT_ROOT / "vendor" / "llama.cpp" / "build" / "bin" / "llama-server"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_CONTEXT_SIZE = 8192
DEFAULT_GPU_LAYERS = 99
MAX_TOTAL_PROMPT_CHARS = 24_000


import re
import unicodedata

_CP1252_CHAR_SET = (
    r"\u0080-\u00ff\u0152\u0153\u0160\u0161\u0178\u017d\u017e\u0192"
    r"\u02c6\u02dc\u2013\u2014\u2018-\u201a\u201c-\u201e\u2020-\u2022"
    r"\u2026\u2030\u2039\u203a\u20ac\u2122"
)
# Matches UTF-8 multi-byte sequences that were mis-decoded as CP1252/Latin-1.
_MOJIBAKE_RUN_RE = re.compile(
    rf"(?:[\u00c2-\u00df][{_CP1252_CHAR_SET}]"
    rf"|[\u00e0-\u00ef][{_CP1252_CHAR_SET}]{{2}}"
    rf"|[\u00f0-\u00f4][{_CP1252_CHAR_SET}]{{3}})"
)

_FALLBACK_MOJIBAKE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("Â°", "°"),
    ("Â·", "·"),
    ("âˆ’", "−"),
    ("â€“", "–"),
    ("â€”", "—"),
    ("â€¦", "…"),
    ("â€˜", "‘"),
    ("â€™", "’"),
    ("â€œ", "“"),
    ("â€\x9d", "”"),
)


def _encode_cp1252_or_latin1(chunk: str) -> bytes:
    out = bytearray()
    for ch in chunk:
        try:
            out.extend(ch.encode("cp1252"))
        except UnicodeEncodeError:
            out.extend(ch.encode("latin-1"))
    return bytes(out)


def _repair_match(match: re.Match[str]) -> str:
    chunk = match.group(0)
    try:
        return _encode_cp1252_or_latin1(chunk).decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return chunk


def _repair_mojibake(text: str) -> str:
    """Repair UTF-8-as-CP1252/Latin-1 mojibake runs (up to 2 passes for double encoding)."""
    repaired = text
    for _ in range(2):
        updated = _MOJIBAKE_RUN_RE.sub(_repair_match, repaired)
        for bad, good in _FALLBACK_MOJIBAKE_REPLACEMENTS:
            if bad in updated:
                updated = updated.replace(bad, good)
        if updated == repaired:
            break
        repaired = updated
    return repaired


def sanitize_text(text: str) -> str:
    """Normalize UTF-8 (NFC), repair common mojibake, and strip control characters."""
    cleaned = str(text).encode("utf-8", errors="replace").decode("utf-8")
    cleaned = _repair_mojibake(cleaned)
    cleaned = unicodedata.normalize("NFC", cleaned)
    return "".join(ch for ch in cleaned if ch in ("\n", "\r", "\t") or ord(ch) >= 32)


def prepare_messages(
    messages: list[dict[str, Any]],
    *,
    max_total_chars: int = MAX_TOTAL_PROMPT_CHARS,
) -> list[dict[str, Any]]:
    """Sanitize message contents and bound total character length to protect context limits."""
    prepared: list[dict[str, Any]] = []
    for msg in messages:
        copy = dict(msg)
        if "content" in copy and isinstance(copy["content"], str):
            copy["content"] = sanitize_text(copy["content"])
        prepared.append(copy)

    total = sum(len(m.get("content", "")) for m in prepared if isinstance(m.get("content"), str))
    if total <= max_total_chars:
        return prepared

    # Trim system context first so the user's question is preserved.
    excess = total - max_total_chars
    for msg in prepared:
        if msg.get("role") != "system" or not isinstance(msg.get("content"), str):
            continue
        content = msg["content"]
        if len(content) <= 200:
            continue
        keep = max(200, len(content) - excess)
        msg["content"] = content[:keep].rstrip() + "\n[...truncated...]"
        excess -= len(content) - len(msg["content"])
        if excess <= 0:
            break
    return prepared


def _raise_for_status_with_body(resp: requests.Response) -> None:
    if resp.status_code < 400:
        return
    try:
        body = resp.text.strip()
    except Exception:
        body = ""
    logger.error("llama-server HTTP %s: %s", resp.status_code, body[:1000])
    detail = body
    if body:
        try:
            err_obj = json.loads(body)
            if isinstance(err_obj, dict):
                err = err_obj.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or detail)
                elif err:
                    detail = str(err)
        except ValueError:
            pass
    snippet = detail[:240] if detail else resp.reason or "Bad Request"
    raise RuntimeError(f"LLM server error (HTTP {resp.status_code}): {snippet}")


@dataclass(frozen=True, slots=True)
class StarterModel:
    """Curated starter GGUF model entry for Hugging Face download."""

    name: str
    repo_id: str
    filename: str
    size_gb: float
    description: str


STARTER_MODELS: tuple[StarterModel, ...] = (
    StarterModel(
        name="Qwen 2.5 7B Instruct (Q4_K_M)",
        repo_id="bartowski/Qwen2.5-7B-Instruct-GGUF",
        filename="Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        size_gb=4.7,
        description="Strong all-around assistant for coding, reasoning, and tool use.",
    ),
    StarterModel(
        name="Llama 3.1 8B Instruct (Q4_K_M)",
        repo_id="bartowski/Meta-Llama-3.1-8B-Instruct-GGUF",
        filename="Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf",
        size_gb=4.9,
        description="Well-balanced general chat and summarization model.",
    ),
    StarterModel(
        name="Gemma 3 4B IT (Q4_K_M)",
        repo_id="bartowski/google_gemma-3-4b-it-GGUF",
        filename="google_gemma-3-4b-it-Q4_K_M.gguf",
        size_gb=2.5,
        description="Fast, lightweight model ideal for quick launcher queries.",
    ),
)


@dataclass(frozen=True, slots=True)
class LocalModel:
    """Discovered local GGUF model file."""

    name: str
    path: Path
    size_bytes: int


def list_local_models(models_dir: Path | str | None = None) -> list[LocalModel]:
    """Scan the LLM models directory for .gguf files."""
    directory = Path(models_dir) if models_dir is not None else LLM_MODELS_DIR
    if not directory.exists():
        return []
    models: list[LocalModel] = []
    for entry in sorted(directory.rglob("*.gguf")):
        if entry.is_file():
            models.append(
                LocalModel(
                    name=entry.stem,
                    path=entry.resolve(),
                    size_bytes=entry.stat().st_size,
                )
            )
    return models


def download_model(
    repo_id: str,
    filename: str,
    *,
    models_dir: Path | str | None = None,
) -> Path:
    """Download a GGUF model from Hugging Face Hub into the local models directory."""
    target_dir = Path(models_dir) if models_dir is not None else LLM_MODELS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    downloaded = hf_hub_download(
        repo_id=repo_id,
        filename=filename,
        local_dir=str(target_dir),
    )
    return Path(downloaded).resolve()


def _find_available_port(host: str, preferred_port: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if sock.connect_ex((host, preferred_port)) != 0:
            return preferred_port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


class LlamaServerManager:
    """Manages a local llama-server subprocess with Vulkan offloading and idle unloading."""

    def __init__(
        self,
        config: ConfigStore | None = None,
        *,
        server_bin: Path | str | None = None,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        context_size: int = DEFAULT_CONTEXT_SIZE,
        gpu_layers: int = DEFAULT_GPU_LAYERS,
        startup_timeout: float = 60.0,
    ) -> None:
        self._config = config or ConfigStore()
        self.server_bin = Path(server_bin) if server_bin is not None else DEFAULT_LLAMA_SERVER_BIN
        self.host = host
        self.preferred_port = port
        self.port = port
        self.context_size = context_size
        self.gpu_layers = gpu_layers
        self.startup_timeout = startup_timeout

        self._lock = threading.RLock()
        self._process: subprocess.Popen[bytes] | None = None
        self._active_model_path: Path | None = None
        self._idle_timer: threading.Timer | None = None
        self._last_activity: float = 0.0

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def active_model_path(self) -> Path | None:
        return self._active_model_path

    def is_running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _idle_timeout_seconds(self) -> float:
        raw = self._config.get("llm_idle_unload_minutes", "10")
        try:
            minutes = float(raw)
        except (TypeError, ValueError):
            minutes = 10.0
        return max(0.0, minutes * 60.0)

    def _reset_idle_timer(self) -> None:
        self._last_activity = time.monotonic()
        self._cancel_idle_timer()
        timeout_s = self._idle_timeout_seconds()
        if timeout_s <= 0:
            return
        timer = threading.Timer(timeout_s, self._on_idle_timeout)
        timer.daemon = True
        timer.start()
        self._idle_timer = timer

    def _on_idle_timeout(self) -> None:
        with self._lock:
            if not self.is_running():
                return
            timeout_s = self._idle_timeout_seconds()
            elapsed = time.monotonic() - self._last_activity
            if timeout_s > 0 and elapsed >= timeout_s - 0.5:
                logger.info("LLM idle timeout reached (%.0fs); unloading llama-server", elapsed)
                self.stop()

    def _resolve_model_path(self, model_path: Path | str | None = None) -> Path:
        if model_path is not None:
            resolved = Path(model_path).expanduser().resolve()
        else:
            configured = str(self._config.get("llm_model_path", "") or "").strip()
            if configured:
                resolved = Path(configured).expanduser().resolve()
            else:
                local = list_local_models()
                if not local:
                    raise FileNotFoundError(
                        f"No GGUF model configured or found in {LLM_MODELS_DIR}"
                    )
                resolved = local[0].path
        if not resolved.is_file():
            raise FileNotFoundError(f"Model file not found: {resolved}")
        return resolved

    def _wait_until_healthy(self) -> None:
        deadline = time.monotonic() + self.startup_timeout
        health_url = f"{self.base_url}/health"
        while time.monotonic() < deadline:
            if self._process is not None and self._process.poll() is not None:
                raise RuntimeError(
                    f"llama-server exited unexpectedly with code {self._process.returncode}"
                )
            try:
                resp = requests.get(health_url, timeout=1.0)
                if resp.status_code == 200:
                    return
            except requests.RequestException:
                pass
            time.sleep(0.25)
        self.stop()
        raise TimeoutError(f"llama-server did not become healthy within {self.startup_timeout}s")

    def start(self, model_path: Path | str | None = None) -> None:
        with self._lock:
            target_model = self._resolve_model_path(model_path)
            if self.is_running() and self._active_model_path == target_model:
                self._reset_idle_timer()
                return
            if self.is_running():
                self.stop()
            if not self.server_bin.is_file():
                raise FileNotFoundError(f"llama-server binary not found: {self.server_bin}")

            self.port = _find_available_port(self.host, self.preferred_port)
            threads = max(1, (os.cpu_count() or 4) // 2)
            cmd = [
                str(self.server_bin),
                "-m",
                str(target_model),
                "--host",
                self.host,
                "--port",
                str(self.port),
                "-ngl",
                str(self.gpu_layers),
                "-c",
                str(self.context_size),
                "-t",
                str(threads),
                "--flash-attn",
                "auto",
            ]
            logger.info("Starting llama-server: %s", " ".join(cmd))
            self._process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            self._active_model_path = target_model

        self._wait_until_healthy()
        with self._lock:
            self._reset_idle_timer()

    def stop(self) -> None:
        with self._lock:
            self._cancel_idle_timer()
            proc = self._process
            self._process = None
            self._active_model_path = None
            if proc is None or proc.poll() is not None:
                return
            logger.info("Stopping llama-server (pid=%d)", proc.pid)
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                logger.warning("llama-server did not exit gracefully; killing")
                proc.kill()
                proc.wait(timeout=5)

    def ensure_running(self) -> None:
        if not self.is_running():
            self.start()
        else:
            with self._lock:
                self._reset_idle_timer()

    def swap_model(self, model_path: Path | str, *, load_immediately: bool = True) -> Path:
        """Stop the running server, persist the new model in lore.db, and optionally start it."""
        resolved = Path(model_path).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Model file not found: {resolved}")

        self.stop()
        self._config.set("llm_model_path", str(resolved))
        self._config.set("llm_model_name", resolved.stem)

        if load_immediately:
            self.start(resolved)
        return resolved

    def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Send a non-streaming OpenAI-compatible chat completion request."""
        self.ensure_running()
        payload: dict[str, Any] = {
            "messages": prepare_messages(messages),
            "temperature": temperature,
            "stream": False,
        }
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice

        resp = requests.post(
            f"{self.base_url}/v1/chat/completions",
            json=payload,
            timeout=timeout,
        )
        _raise_for_status_with_body(resp)
        with self._lock:
            self._reset_idle_timer()
        return resp.json()

    def stream_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.7,
        max_tokens: int | None = None,
        timeout: float = 120.0,
    ) -> Iterator[str]:
        """Stream text deltas from llama-server's OpenAI-compatible /v1/chat/completions."""
        self.ensure_running()
        payload: dict[str, Any] = {
            "messages": prepare_messages(messages),
            "temperature": temperature,
            "stream": True,
        }
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)

        with requests.post(
            f"{self.base_url}/v1/chat/completions",
            json=payload,
            stream=True,
            timeout=timeout,
        ) as resp:
            _raise_for_status_with_body(resp)
            for raw_line in resp.iter_lines(decode_unicode=True):
                if not raw_line or not raw_line.startswith("data:"):
                    continue
                data_str = raw_line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except ValueError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content")
                if content:
                    yield content

        with self._lock:
            self._reset_idle_timer()
