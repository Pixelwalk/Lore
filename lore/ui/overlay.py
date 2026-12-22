"""Centered frameless GTK4/Libadwaita frosted-glass search and voice overlay."""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from lore.config import ConfigStore, VALID_SEARCH_MODES
from lore.engine.llm import LlamaServerManager, sanitize_text
from lore.engine.prompts import WEB_SEARCH_TOOL_SCHEMA, build_system_prompt
from lore.engine.rag import LocalRAGIndexer, RagChunkResult
from lore.engine.whisper import WhisperSTT
from lore.search.base import SearchProviderError, SearchResult
from lore.search.router import SearchRouter

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
THEME_CSS_PATH = PROJECT_ROOT / "data" / "themes" / "lore.css"
RAG_AUTO_MIN_SCORE = 0.2
MAX_SOURCE_CHIPS = 5
MAX_SNIPPET_CHARS = 1800
DEFAULT_MAX_RESPONSE_HEIGHT = 280
MIN_RESPONSE_HEIGHT = 180
MAX_RESPONSE_HEIGHT = 320

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_TRAILING_CITATIONS_RE = re.compile(r"(?:\s*\[\d+\])+\s*$")


def _format_response_markup(text: str) -> str:
    """Sanitize text and convert basic Markdown (**bold**, `code`, [label](url)) to Pango markup."""
    cleaned = _TRAILING_CITATIONS_RE.sub("", sanitize_text(text)).rstrip()
    escaped = GLib.markup_escape_text(cleaned)
    escaped = _MD_LINK_RE.sub(r'<a href="\2">\1</a>', escaped)
    escaped = _MD_BOLD_RE.sub(r"<b>\1</b>", escaped)
    escaped = _MD_CODE_RE.sub(r"<tt>\1</tt>", escaped)
    return escaped


def apply_theme_css(css_path: Path | str | None = None) -> Gtk.CssProvider:
    """Load Lore's CSS stylesheet into the default GDK display."""
    path = Path(css_path) if css_path is not None else THEME_CSS_PATH
    provider = Gtk.CssProvider()
    provider.load_from_path(str(path))
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
    return provider


def resolve_is_dark(config: ConfigStore) -> bool:
    """Resolve effective dark/light state from config preference and Adw.StyleManager."""
    pref = str(config.get("theme", "system") or "system").lower()
    style_mgr = Adw.StyleManager.get_default()
    if pref == "dark":
        style_mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        return True
    if pref == "light":
        style_mgr.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        return False
    style_mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)
    return bool(style_mgr.get_dark())


class LoreOverlay(Gtk.Window):
    """Minimal floating search & voice launcher window (entry + mic only)."""

    def __init__(
        self,
        *,
        application: Adw.Application | None = None,
        config: ConfigStore,
        llm: LlamaServerManager,
        stt: WhisperSTT,
        search_router: SearchRouter,
        rag: LocalRAGIndexer | None = None,
    ) -> None:
        super().__init__(application=application)
        self._config = config
        self._llm = llm
        self._stt = stt
        self._search_router = search_router
        self._rag = rag

        self._query_generation = 0
        self._is_recording_ui = False
        self._response_buffer = ""

        self.set_title("Lore")
        self.set_decorated(False)
        self.remove_css_class("background")
        self.set_resizable(False)
        self.set_hide_on_close(True)
        self.set_focusable(True)
        self.set_can_focus(True)
        self.set_default_size(640, -1)
        self.add_css_class("lore-overlay")

        self._build_ui()
        self._connect_events()
        self.refresh_theme()

        style_mgr = Adw.StyleManager.get_default()
        style_mgr.connect("notify::dark", lambda *_: self.refresh_theme())

    def _active_mode(self) -> str:
        mode = str(self._config.get("search_mode", "auto") or "auto").lower()
        return mode if mode in VALID_SEARCH_MODES else "auto"

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        root.set_vexpand(False)
        root.set_valign(Gtk.Align.START)
        root.add_css_class("lore-shell")
        self.set_child(root)

        # Minimal top search bar: entry + microphone button only
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bar.add_css_class("lore-bar")
        bar.set_vexpand(False)
        bar.set_valign(Gtk.Align.CENTER)
        root.append(bar)

        self._entry = Gtk.Entry()
        self._entry.set_placeholder_text("Ask Lore anything…")
        self._entry.set_editable(True)
        self._entry.set_sensitive(True)
        self._entry.set_can_focus(True)
        self._entry.set_focusable(True)
        self._entry.set_hexpand(True)
        self._entry.set_vexpand(False)
        self._entry.add_css_class("lore-entry")
        bar.append(self._entry)

        self._mic_btn = Gtk.ToggleButton()
        self._mic_btn.set_icon_name("audio-input-microphone-symbolic")
        self._mic_btn.set_tooltip_text("Toggle voice input")
        self._mic_btn.set_vexpand(False)
        self._mic_btn.add_css_class("lore-icon-btn")
        self._mic_btn.connect("toggled", self._on_mic_toggled)
        bar.append(self._mic_btn)

        # Expandable response panel (hidden & collapsed until a query is submitted)
        self._revealer = Gtk.Revealer()
        self._revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._revealer.set_transition_duration(180)
        self._revealer.set_vexpand(False)
        self._revealer.set_reveal_child(False)
        self._revealer.set_visible(False)
        root.append(self._revealer)

        reveal_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._revealer.set_child(reveal_box)

        divider = Gtk.Box()
        divider.add_css_class("lore-divider")
        reveal_box.append(divider)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        outer.add_css_class("lore-response-outer")
        reveal_box.append(outer)

        # Status row (spinner + label)
        self._status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        outer.append(self._status_row)

        self._spinner = Adw.Spinner()
        self._spinner.set_visible(False)
        self._status_row.append(self._spinner)

        self._status_label = Gtk.Label(label="")
        self._status_label.set_xalign(0.0)
        self._status_label.add_css_class("lore-status-label")
        self._status_row.append(self._status_label)

        # Response card (hidden until first token arrives so no blank box flashes)
        self._card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._card.add_css_class("lore-response-card")
        self._card.set_visible(False)
        outer.append(self._card)

        self._scroll = Gtk.ScrolledWindow()
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scroll.set_propagate_natural_height(True)
        self._scroll.set_max_content_height(self._compute_max_response_height())
        self._card.append(self._scroll)

        self._response_label = Gtk.Label(label="")
        self._response_label.set_wrap(True)
        self._response_label.set_xalign(0.0)
        self._response_label.set_yalign(0.0)
        self._response_label.set_selectable(True)
        self._response_label.add_css_class("lore-response-text")
        self._scroll.set_child(self._response_label)

        # Clickable source chips
        self._sources_box = Gtk.FlowBox()
        self._sources_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._sources_box.set_row_spacing(6)
        self._sources_box.set_column_spacing(6)
        self._sources_box.set_visible(False)
        outer.append(self._sources_box)

    def _connect_events(self) -> None:
        self._entry.connect("activate", self._on_entry_activate)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

        self.connect("notify::is-active", self._on_active_changed)

    def refresh_theme(self) -> None:
        """Apply light/dark and frosted/solid classes from config and system style."""
        is_dark = resolve_is_dark(self._config)
        self.remove_css_class("lore-dark")
        self.remove_css_class("lore-light")
        self.add_css_class("lore-dark" if is_dark else "lore-light")

        bg_style = self._config.get_background_style()
        self.remove_css_class("lore-frosted")
        self.remove_css_class("lore-solid")
        self.add_css_class("lore-solid" if bg_style == "solid" else "lore-frosted")

    def _compute_max_response_height(self) -> int:
        """Compute monitor-aware scroll cap so responses + source chips stay above the bottom edge.

        Note: GNOME Wayland (Mutter) does not allow xdg_toplevel clients to set arbitrary
        absolute (x, y) coordinates; `overlay_top_offset_pct` is stored in lore.db for
        optional GNOME Shell placement extensions and scales the available vertical budget.
        """
        display = Gdk.Display.get_default()
        if display is not None:
            monitors = display.get_monitors()
            if monitors.get_n_items() > 0:
                mon = monitors.get_item(0)
                if mon is not None:
                    mon_h = int(mon.get_geometry().height)
                    if mon_h > 0:
                        return max(
                            MIN_RESPONSE_HEIGHT,
                            min(MAX_RESPONSE_HEIGHT, int(mon_h * 0.34)),
                        )
        return DEFAULT_MAX_RESPONSE_HEIGHT

    def _expand_response_panel(self) -> None:
        self._scroll.set_max_content_height(self._compute_max_response_height())
        self._revealer.set_visible(True)
        self._revealer.set_reveal_child(True)
        self.queue_resize()

    def _collapse_response_panel(self) -> None:
        self._show_status("", spinning=False)
        self._card.set_visible(False)
        self._revealer.set_reveal_child(False)
        self._revealer.set_visible(False)
        self.set_resizable(False)
        self.set_default_size(640, -1)
        self.queue_resize()

    # ------------------------------------------------------------------
    # Public visibility & mode methods
    # ------------------------------------------------------------------

    def _focus_entry(self) -> bool:
        if self.get_visible():
            self._entry.grab_focus()
            self._entry.select_region(0, -1)
        return False

    def show_chat(self) -> None:
        """Show overlay compactly around the search bar and focus the text entry."""
        self.refresh_theme()
        if not self._response_buffer and not self._stt.is_recording:
            self._collapse_response_panel()
        self.present()
        GLib.idle_add(self._focus_entry)

    def show_voice(self) -> None:
        """Show overlay and immediately start Whisper STT recording."""
        self.refresh_theme()
        self.present()
        if not self._mic_btn.get_active():
            self._mic_btn.set_active(True)

    def stop_voice_and_submit(self) -> None:
        """Stop active voice recording, transcribe, and auto-submit (no-op if idle)."""
        if not self._is_recording_ui and not self._stt.is_recording:
            return
        self._is_recording_ui = False
        self._mic_btn.remove_css_class("recording")
        if self._mic_btn.get_active():
            self._mic_btn.set_active(False)
        self._stop_voice_capture_and_submit()

    def hide_overlay(self) -> None:
        """Hide overlay cleanly without quitting the application."""
        if self._stt.is_recording:
            self._stt.cancel_recording()
        self._is_recording_ui = False
        self._mic_btn.remove_css_class("recording")
        if self._mic_btn.get_active():
            self._mic_btn.set_active(False)
        self._response_buffer = ""
        self._response_label.set_text("")
        self._clear_sources()
        self._collapse_response_panel()
        self.set_visible(False)

    def toggle(self) -> None:
        """Toggle visibility of the overlay window."""
        if self.get_visible():
            self.hide_overlay()
        else:
            self.show_chat()

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _on_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.hide_overlay()
            return True
        return False

    def _on_active_changed(self, _win: Gtk.Window, _pspec: Any) -> None:
        if not self.is_active() and self.get_visible() and not self._stt.is_recording:
            self.hide_overlay()

    def _on_entry_activate(self, _entry: Gtk.Entry) -> None:
        query = self._entry.get_text().strip()
        if not query:
            return
        self._submit_query(query)

    def _on_mic_toggled(self, btn: Gtk.ToggleButton) -> None:
        if btn.get_active():
            self._start_voice_capture()
        elif self._is_recording_ui:
            self._stop_voice_capture_and_submit()

    # ------------------------------------------------------------------
    # Voice capture flow
    # ------------------------------------------------------------------

    def _start_voice_capture(self) -> None:
        # Clear any previous query/transcript and stale response state immediately.
        self._query_generation += 1
        self._entry.set_text("")
        self._response_buffer = ""
        self._response_label.set_text("")
        self._card.set_visible(False)
        self._clear_sources()
        try:
            self._stt.start_recording()
        except Exception as exc:
            logger.error("Failed to start voice recording: %s", exc)
            self._is_recording_ui = False
            self._mic_btn.remove_css_class("recording")
            self._mic_btn.set_active(False)
            self._show_status(f"Mic error: {exc}", spinning=False)
            self._expand_response_panel()
            return

        self._is_recording_ui = True
        self._mic_btn.add_css_class("recording")
        self._show_status("Listening… press mic again to send", spinning=True)
        self._expand_response_panel()

    def _stop_voice_capture_and_submit(self) -> None:
        self._is_recording_ui = False
        self._mic_btn.remove_css_class("recording")
        self._show_status("Transcribing…", spinning=True)
        self._expand_response_panel()

        def _worker() -> None:
            try:
                text = self._stt.stop_and_transcribe().strip()
            except Exception as exc:
                GLib.idle_add(self._on_transcription_error, str(exc))
                return
            GLib.idle_add(self._on_transcription_done, text)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_transcription_error(self, error_msg: str) -> bool:
        self._show_status(f"Transcription error: {error_msg}", spinning=False)
        return False

    def _on_transcription_done(self, text: str) -> bool:
        if not text:
            self._show_status("No speech detected.", spinning=False)
            return False
        self._entry.set_text(text)
        self._submit_query(text)
        return False

    # ------------------------------------------------------------------
    # Query & streaming response flow
    # ------------------------------------------------------------------

    def _show_status(self, message: str, *, spinning: bool) -> None:
        self._status_label.set_text(message)
        self._status_row.set_visible(bool(message))
        self._spinner.set_visible(bool(spinning))

    def _clear_sources(self) -> None:
        while (child := self._sources_box.get_first_child()) is not None:
            self._sources_box.remove(child)
        self._sources_box.set_visible(False)

    def _render_sources(self, results: Sequence[SearchResult]) -> bool:
        self._clear_sources()
        if not results:
            return False
        added = 0
        for item in results:
            if added >= MAX_SOURCE_CHIPS:
                break
            url = sanitize_text(item.url).strip()
            if not url:
                continue
            label = sanitize_text(item.title or url).strip()
            if len(label) > 36:
                label = label[:33].rstrip() + "…"
            chip = Gtk.LinkButton.new_with_label(url, label)
            chip.set_tooltip_text(url)
            chip.add_css_class("lore-source-chip")
            self._sources_box.append(chip)
            added += 1
        self._sources_box.set_visible(added > 0)
        return False

    def _query_local_rag(self, query: str, *, min_score: float = 0.0) -> list[RagChunkResult]:
        if self._rag is None:
            return []
        try:
            hits = self._rag.search(query, top_k=5)
            return [h for h in hits if h.score >= min_score]
        except Exception as exc:
            logger.debug("RAG lookup skipped: %s", exc)
            return []

    def _submit_query(self, query: str) -> None:
        self._query_generation += 1
        gen = self._query_generation
        mode = self._active_mode()
        clean_query = sanitize_text(query).strip()
        if not clean_query:
            return

        self._response_buffer = ""
        self._response_label.set_text("")
        self._card.set_visible(False)
        self._clear_sources()
        self._expand_response_panel()
        self._show_status(
            "Searching…" if mode == "web" else "Thinking…",
            spinning=True,
        )

        threading.Thread(
            target=self._run_query_worker,
            args=(gen, clean_query, mode),
            daemon=True,
        ).start()

    def _trim_search_results(self, results: Sequence[SearchResult]) -> list[SearchResult]:
        trimmed: list[SearchResult] = []
        for item in results[:MAX_SOURCE_CHIPS]:
            snippet = sanitize_text(item.content or "")[:MAX_SNIPPET_CHARS].strip()
            trimmed.append(
                SearchResult(
                    title=sanitize_text(item.title or "").strip(),
                    url=sanitize_text(item.url or "").strip(),
                    content=snippet,
                    published_date=item.published_date,
                    provider=item.provider,
                )
            )
        return trimmed

    def _run_query_worker(self, gen: int, query: str, mode: str) -> None:
        search_results: list[SearchResult] = []
        rag_results: list[RagChunkResult] = []
        try:
            if mode == "web":
                try:
                    search_results = self._trim_search_results(self._search_router.search(query))
                    GLib.idle_add(self._render_sources, search_results)
                except SearchProviderError as exc:
                    logger.warning("Web search failed: %s", exc)
                    GLib.idle_add(
                        self._update_status_if_current,
                        gen,
                        f"Search unavailable ({exc.provider}); answering locally…",
                        True,
                    )
                system_prompt = build_system_prompt("web", search_results=search_results)
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": query},
                ]
            elif mode == "auto":
                rag_results = self._query_local_rag(query, min_score=RAG_AUTO_MIN_SCORE)
                system_prompt = build_system_prompt("auto", rag_results=rag_results)
                messages = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": query},
                ]
                try:
                    completion = self._llm.chat_completion(
                        messages,
                        tools=[WEB_SEARCH_TOOL_SCHEMA],
                    )
                    msg = (completion.get("choices") or [{}])[0].get("message") or {}
                    tool_calls = msg.get("tool_calls") or []
                    if tool_calls:
                        fn = tool_calls[0].get("function") or {}
                        args = json.loads(fn.get("arguments") or "{}")
                        search_query = str(args.get("query") or query)
                        objective = args.get("objective")
                        GLib.idle_add(self._update_status_if_current, gen, "Searching…", True)
                        search_results = self._trim_search_results(
                            self._search_router.search(
                                sanitize_text(search_query),
                                objective=sanitize_text(str(objective)) if objective else None,
                            )
                        )
                        GLib.idle_add(self._render_sources, search_results)
                        messages[0]["content"] = build_system_prompt(
                            "auto",
                            search_results=search_results,
                            rag_results=rag_results,
                        )
                    elif msg.get("content"):
                        if gen == self._query_generation:
                            GLib.idle_add(self._append_token, gen, str(msg["content"]))
                            GLib.idle_add(self._finish_query, gen, "")
                        return
                except Exception as exc:
                    logger.debug("Auto tool-call probe skipped (%s); falling back to stream", exc)
            else:
                rag_results = self._query_local_rag(query)
                messages = [
                    {
                        "role": "system",
                        "content": build_system_prompt("local", rag_results=rag_results),
                    },
                    {"role": "user", "content": query},
                ]

            GLib.idle_add(self._update_status_if_current, gen, "Generating…", True)
            for delta in self._llm.stream_chat(messages):
                if gen != self._query_generation:
                    return
                GLib.idle_add(self._append_token, gen, delta)

            GLib.idle_add(self._finish_query, gen, "")
        except Exception as exc:
            logger.exception("Query execution failed")
            GLib.idle_add(self._finish_query, gen, f"Error: {exc}")

    def _update_status_if_current(self, gen: int, message: str, spinning: bool) -> bool:
        if gen == self._query_generation:
            self._show_status(message, spinning=spinning)
        return False

    def _render_response_text(self) -> None:
        cleaned = sanitize_text(self._response_buffer)
        self._response_buffer = cleaned
        markup = _format_response_markup(cleaned)
        try:
            self._response_label.set_markup(markup)
        except GLib.Error:
            self._response_label.set_text(cleaned)

    def _append_token(self, gen: int, token: str) -> bool:
        if gen != self._query_generation:
            return False
        if not token:
            return False
        clean_token = sanitize_text(token)
        if not clean_token:
            return False
        if not self._card.get_visible():
            self._card.set_visible(True)
        self._response_buffer += clean_token
        self._render_response_text()
        return False

    def _finish_query(self, gen: int, error_msg: str) -> bool:
        if gen != self._query_generation:
            return False
        if self._response_buffer:
            self._render_response_text()
        if error_msg:
            self._show_status(sanitize_text(error_msg), spinning=False)
        else:
            self._show_status("", spinning=False)
        return False
