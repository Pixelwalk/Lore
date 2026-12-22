"""Native Libadwaita Settings window for Lore."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from lore.config import (
    ConfigStore,
    VALID_BACKGROUND_STYLES,
    VALID_SEARCH_MODES,
    VALID_THEMES,
)
from lore.engine.llm import (
    LlamaServerManager,
    STARTER_MODELS,
    StarterModel,
    download_model,
    list_local_models,
)
from lore.engine.rag import LocalRAGIndexer

logger = logging.getLogger(__name__)


def _format_key_chord(keyval: int, state: Gdk.ModifierType) -> str | None:
    """Convert a GTK key event into a binding string like 'Super+Shift+F23'."""
    key_name = Gdk.keyval_name(keyval)
    if not key_name:
        return None
    if key_name in (
        "Shift_L",
        "Shift_R",
        "Control_L",
        "Control_R",
        "Alt_L",
        "Alt_R",
        "Super_L",
        "Super_R",
        "Meta_L",
        "Meta_R",
    ):
        return None
    parts: list[str] = []
    if state & Gdk.ModifierType.SUPER_MASK or state & Gdk.ModifierType.META_MASK:
        parts.append("Super")
    if state & Gdk.ModifierType.CONTROL_MASK:
        parts.append("Ctrl")
    if state & Gdk.ModifierType.ALT_MASK:
        parts.append("Alt")
    if state & Gdk.ModifierType.SHIFT_MASK:
        parts.append("Shift")
    parts.append(key_name.upper() if len(key_name) == 1 else key_name)
    return "+".join(parts)


class LoreSettingsWindow(Adw.PreferencesWindow):
    """Preferences window covering Models, Search, Hotkey, Appearance, and RAG."""

    def __init__(
        self,
        *,
        application: Adw.Application | None = None,
        config: ConfigStore,
        llm: LlamaServerManager,
        rag: LocalRAGIndexer,
        on_appearance_changed: Callable[[], None] | None = None,
        on_hotkey_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(application=application)
        self._config = config
        self._llm = llm
        self._rag = rag
        self._on_appearance_changed = on_appearance_changed
        self._on_hotkey_changed = on_hotkey_changed

        self._capturing_hotkey = False
        self._folder_rows: list[Adw.ActionRow] = []

        self.set_title("Lore Settings")
        self.set_default_size(640, 620)
        self.set_hide_on_close(True)
        self.add_css_class("lore-settings")

        self.add(self._build_models_page())
        self.add(self._build_search_page())
        self.add(self._build_hotkey_page())
        self.add(self._build_appearance_page())
        self.add(self._build_rag_page())

    # ------------------------------------------------------------------
    # Models Page
    # ------------------------------------------------------------------

    def _build_models_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="Models", icon_name="applications-science-symbolic")

        active_group = Adw.PreferencesGroup(
            title="Active LLM",
            description="Choose a local GGUF model and configure automatic RAM unloading.",
        )
        page.add(active_group)

        self._local_models = list_local_models()
        model_names = [m.name for m in self._local_models] or ["(No local GGUF models found)"]
        self._model_combo = Adw.ComboRow(title="Active Model")
        self._model_combo.set_model(Gtk.StringList.new(model_names))
        current_path = str(self._config.get("llm_model_path", "") or "")
        for idx, m in enumerate(self._local_models):
            if str(m.path) == current_path:
                self._model_combo.set_selected(idx)
                break
        self._model_combo.connect("notify::selected", self._on_model_selected)
        active_group.add(self._model_combo)

        idle_minutes = int(self._config.get("llm_idle_unload_minutes", "10") or 10)
        self._idle_spin = Adw.SpinRow.new_with_range(0, 120, 1)
        self._idle_spin.set_title("Idle Unload Timeout (minutes)")
        self._idle_spin.set_subtitle("Set to 0 to keep the model loaded indefinitely.")
        self._idle_spin.set_value(idle_minutes)
        self._idle_spin.connect("notify::value", self._on_idle_changed)
        active_group.add(self._idle_spin)

        unload_row = Adw.ActionRow(
            title="Unload Running Model",
            subtitle="Stop llama-server immediately to free unified RAM.",
        )
        unload_btn = Gtk.Button(label="Unload Now")
        unload_btn.set_valign(Gtk.Align.CENTER)
        unload_btn.connect("clicked", lambda *_: self._llm.stop())
        unload_row.add_suffix(unload_btn)
        unload_row.set_activatable_widget(unload_btn)
        active_group.add(unload_row)

        dl_group = Adw.PreferencesGroup(
            title="Starter Models (Hugging Face)",
            description="Download quantized GGUF models optimized for 32 GB unified memory.",
        )
        page.add(dl_group)

        local_filenames = {m.path.name for m in self._local_models}
        self._starter_widgets: dict[str, tuple[Gtk.Button, Adw.ActionRow]] = {}
        for starter in STARTER_MODELS:
            is_downloaded = starter.filename in local_filenames
            row = Adw.ActionRow(
                title=starter.name,
                subtitle=(
                    f"Ready: {starter.filename}"
                    if is_downloaded
                    else f"{starter.size_gb:.1f} GB — {starter.description}"
                ),
            )
            btn = Gtk.Button(label="Downloaded" if is_downloaded else "Download")
            btn.set_valign(Gtk.Align.CENTER)
            if is_downloaded:
                btn.set_sensitive(False)
            else:
                btn.add_css_class("lore-accent-btn")
            btn.connect("clicked", self._on_download_starter, starter, row)
            row.add_suffix(btn)
            dl_group.add(row)
            self._starter_widgets[starter.filename] = (btn, row)

        return page

    def _refresh_model_dropdown(self) -> None:
        self._local_models = list_local_models()
        names = [m.name for m in self._local_models] or ["(No local GGUF models found)"]
        self._model_combo.set_model(Gtk.StringList.new(names))
        local_filenames = {m.path.name for m in self._local_models}
        for filename, (btn, row) in self._starter_widgets.items():
            if filename in local_filenames:
                btn.set_label("Downloaded")
                btn.set_sensitive(False)
                btn.remove_css_class("lore-accent-btn")
                row.set_subtitle(f"Ready: {filename}")

    def _on_model_selected(self, combo: Adw.ComboRow, _pspec) -> None:
        idx = int(combo.get_selected())
        if 0 <= idx < len(self._local_models):
            model = self._local_models[idx]
            self._config.set("llm_model_path", str(model.path))
            self._config.set("llm_model_name", model.name)

    def _on_idle_changed(self, spin: Adw.SpinRow, _pspec) -> None:
        self._config.set("llm_idle_unload_minutes", str(int(spin.get_value())))

    def _on_download_starter(
        self, btn: Gtk.Button, starter: StarterModel, row: Adw.ActionRow
    ) -> None:
        btn.set_sensitive(False)
        btn.set_label("Downloading…")

        def _worker() -> None:
            try:
                path = download_model(starter.repo_id, starter.filename)
            except Exception as exc:
                GLib.idle_add(self._on_download_finished, btn, row, starter, None, str(exc))
                return
            GLib.idle_add(self._on_download_finished, btn, row, starter, path, None)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_download_finished(
        self,
        btn: Gtk.Button,
        row: Adw.ActionRow,
        starter: StarterModel,
        path: Path | None,
        error: str | None,
    ) -> bool:
        if error:
            btn.set_sensitive(True)
            btn.set_label("Retry")
            row.set_subtitle(f"Download failed: {error}")
            return False
        btn.set_label("Downloaded")
        btn.set_sensitive(False)
        btn.remove_css_class("lore-accent-btn")
        row.set_subtitle(f"Ready: {path.name if path else starter.filename}")
        self._refresh_model_dropdown()
        return False

    # ------------------------------------------------------------------
    # Search Page
    # ------------------------------------------------------------------

    def _build_search_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="Search", icon_name="system-search-symbolic")

        mode_group = Adw.PreferencesGroup(title="Search Mode")
        page.add(mode_group)

        mode_labels = ["Auto", "Local", "Web"]
        self._mode_combo = Adw.ComboRow(
            title="Default Mode",
            subtitle="Controls whether Lore searches the web, local files, or decides automatically.",
        )
        self._mode_combo.set_model(Gtk.StringList.new(mode_labels))
        current_mode = str(self._config.get("search_mode", "auto") or "auto").lower()
        mode_idx = VALID_SEARCH_MODES.index(current_mode) if current_mode in VALID_SEARCH_MODES else 0
        self._mode_combo.set_selected(mode_idx)
        self._mode_combo.connect("notify::selected", self._on_mode_changed)
        mode_group.add(self._mode_combo)

        providers_group = Adw.PreferencesGroup(
            title="Web Search Providers",
            description="Configured API keys and failover priority order.",
        )
        page.add(providers_group)

        providers = {p["name"]: p for p in self._config.get_search_providers()}
        exa_entry = Adw.PasswordEntryRow(title="Exa API Key")
        exa_entry.set_text(providers.get("exa", {}).get("api_key", ""))
        exa_entry.connect(
            "notify::text",
            lambda e, _p: self._config.set_search_provider("exa", api_key=e.get_text().strip()),
        )
        providers_group.add(exa_entry)

        tavily_entry = Adw.PasswordEntryRow(title="Tavily API Key")
        tavily_entry.set_text(providers.get("tavily", {}).get("api_key", ""))
        tavily_entry.connect(
            "notify::text",
            lambda e, _p: self._config.set_search_provider("tavily", api_key=e.get_text().strip()),
        )
        providers_group.add(tavily_entry)

        order_combo = Adw.ComboRow(
            title="Priority Order",
            subtitle="Automatic failover tries the secondary provider on missing key or HTTP 429.",
        )
        order_combo.set_model(Gtk.StringList.new(["Exa → Tavily", "Tavily → Exa"]))
        ordered_names = [p["name"] for p in self._config.get_search_providers()]
        order_combo.set_selected(1 if ordered_names[:2] == ["tavily", "exa"] else 0)
        order_combo.connect("notify::selected", self._on_provider_order_changed)
        providers_group.add(order_combo)

        return page

    def _on_mode_changed(self, combo: Adw.ComboRow, _pspec) -> None:
        idx = int(combo.get_selected())
        if 0 <= idx < len(VALID_SEARCH_MODES):
            self._config.set("search_mode", VALID_SEARCH_MODES[idx])

    def _on_provider_order_changed(self, combo: Adw.ComboRow, _pspec) -> None:
        order = ["tavily", "exa"] if int(combo.get_selected()) == 1 else ["exa", "tavily"]
        self._config.set_search_provider_order(order)

    # ------------------------------------------------------------------
    # Hotkey Page
    # ------------------------------------------------------------------

    def _build_hotkey_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="Hotkey", icon_name="input-keyboard-symbolic")

        group = Adw.PreferencesGroup(
            title="Global Trigger",
            description="Short press toggles chat; holding past the threshold starts voice mode.",
        )
        page.add(group)

        current_binding = str(self._config.get("hotkey_binding", "Super+Shift+F23") or "Super+Shift+F23")
        self._hotkey_row = Adw.ActionRow(
            title="Trigger Binding",
            subtitle=current_binding,
        )
        self._capture_btn = Gtk.Button(label="Remap…")
        self._capture_btn.set_valign(Gtk.Align.CENTER)
        self._capture_btn.add_css_class("lore-accent-btn")
        self._capture_btn.connect("clicked", self._on_start_hotkey_capture)
        self._hotkey_row.add_suffix(self._capture_btn)
        group.add(self._hotkey_row)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_hotkey_key_pressed)
        self.add_controller(key_ctrl)

        long_ms = int(self._config.get("hotkey_long_press_ms", "300") or 300)
        lp_spin = Adw.SpinRow.new_with_range(100, 1500, 50)
        lp_spin.set_title("Long-Press Threshold (ms)")
        lp_spin.set_subtitle("Hold duration before launching Voice Mode.")
        lp_spin.set_value(long_ms)
        lp_spin.connect("notify::value", self._on_long_press_changed)
        group.add(lp_spin)

        return page

    def _on_start_hotkey_capture(self, _btn: Gtk.Button) -> None:
        self._capturing_hotkey = True
        self._capture_btn.set_label("Press keys…")
        self._hotkey_row.set_subtitle("Waiting for key chord (Escape to cancel)…")

    def _on_hotkey_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if not self._capturing_hotkey:
            return False
        if keyval == Gdk.KEY_Escape:
            self._capturing_hotkey = False
            self._capture_btn.set_label("Remap…")
            self._hotkey_row.set_subtitle(
                str(self._config.get("hotkey_binding", "Super+Shift+F23"))
            )
            return True

        chord = _format_key_chord(keyval, state)
        if chord is None:
            return True
        self._capturing_hotkey = False
        self._capture_btn.set_label("Remap…")
        self._hotkey_row.set_subtitle(chord)
        self._config.set("hotkey_binding", chord)
        if self._on_hotkey_changed is not None:
            self._on_hotkey_changed()
        return True

    def _on_long_press_changed(self, spin: Adw.SpinRow, _pspec) -> None:
        self._config.set("hotkey_long_press_ms", str(int(spin.get_value())))
        if self._on_hotkey_changed is not None:
            self._on_hotkey_changed()

    # ------------------------------------------------------------------
    # Appearance Page
    # ------------------------------------------------------------------

    def _build_appearance_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="Appearance", icon_name="applications-graphics-symbolic")

        group = Adw.PreferencesGroup(title="Theme &amp; Surface")
        page.add(group)

        theme_combo = Adw.ComboRow(title="Color Scheme")
        theme_combo.set_model(Gtk.StringList.new(["System", "Light", "Dark"]))
        cur_theme = str(self._config.get("theme", "system") or "system").lower()
        theme_combo.set_selected(VALID_THEMES.index(cur_theme) if cur_theme in VALID_THEMES else 0)
        theme_combo.connect("notify::selected", self._on_theme_changed)
        group.add(theme_combo)

        bg_combo = Adw.ComboRow(
            title="Overlay Background Style",
            subtitle="Frosted glass uses translucent surfaces; Solid uses opaque surfaces.",
        )
        bg_combo.set_model(Gtk.StringList.new(["Frosted Glass", "Solid"]))
        cur_bg = self._config.get_background_style()
        bg_combo.set_selected(
            VALID_BACKGROUND_STYLES.index(cur_bg) if cur_bg in VALID_BACKGROUND_STYLES else 0
        )
        bg_combo.connect("notify::selected", self._on_bg_style_changed)
        group.add(bg_combo)

        return page

    def _on_theme_changed(self, combo: Adw.ComboRow, _pspec) -> None:
        idx = int(combo.get_selected())
        if 0 <= idx < len(VALID_THEMES):
            self._config.set("theme", VALID_THEMES[idx])
            if self._on_appearance_changed is not None:
                self._on_appearance_changed()

    def _on_bg_style_changed(self, combo: Adw.ComboRow, _pspec) -> None:
        idx = int(combo.get_selected())
        if 0 <= idx < len(VALID_BACKGROUND_STYLES):
            self._config.set_background_style(VALID_BACKGROUND_STYLES[idx])
            if self._on_appearance_changed is not None:
                self._on_appearance_changed()

    # ------------------------------------------------------------------
    # Local Files (RAG) Page
    # ------------------------------------------------------------------

    def _build_rag_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="Local Files", icon_name="folder-documents-symbolic")

        actions_group = Adw.PreferencesGroup(
            title="Indexed Folders (RAG)",
            description="Local code and document directories indexed in ~/.local/share/lore/rag.db.",
        )
        page.add(actions_group)

        controls_row = Adw.ActionRow(title="Manage Index")
        add_btn = Gtk.Button(label="Add Folder…")
        add_btn.set_valign(Gtk.Align.CENTER)
        add_btn.connect("clicked", self._on_add_folder_clicked)
        controls_row.add_suffix(add_btn)

        self._reindex_btn = Gtk.Button(label="Re-index Now")
        self._reindex_btn.set_valign(Gtk.Align.CENTER)
        self._reindex_btn.add_css_class("lore-accent-btn")
        self._reindex_btn.connect("clicked", self._on_reindex_clicked)
        controls_row.add_suffix(self._reindex_btn)
        actions_group.add(controls_row)

        self._rag_status_row = Adw.ActionRow(title="Status", subtitle="Idle")
        actions_group.add(self._rag_status_row)

        self._folders_group = Adw.PreferencesGroup(title="Folders")
        page.add(self._folders_group)
        self._rebuild_folder_rows()

        return page

    def _rebuild_folder_rows(self) -> None:
        for row in self._folder_rows:
            self._folders_group.remove(row)
        self._folder_rows.clear()

        folders = self._config.get_indexed_directories()
        if not folders:
            empty_row = Adw.ActionRow(title="No folders indexed yet")
            self._folders_group.add(empty_row)
            self._folder_rows.append(empty_row)
            return

        for folder in folders:
            row = Adw.ActionRow(title=Path(folder).name or folder, subtitle=folder)
            rm_btn = Gtk.Button(icon_name="user-trash-symbolic")
            rm_btn.set_valign(Gtk.Align.CENTER)
            rm_btn.set_tooltip_text("Remove folder")
            rm_btn.connect("clicked", self._on_remove_folder, folder)
            row.add_suffix(rm_btn)
            self._folders_group.add(row)
            self._folder_rows.append(row)

    def _on_add_folder_clicked(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Select Folder to Index")
        dialog.select_folder(self, None, self._on_folder_selected)

    def _on_folder_selected(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if gfile is None:
            return
        path = gfile.get_path()
        if path:
            self._config.add_indexed_directory(path)
            self._rebuild_folder_rows()

    def _on_remove_folder(self, _btn: Gtk.Button, folder: str) -> None:
        self._config.remove_indexed_directory(folder)
        self._rebuild_folder_rows()

    def _on_reindex_clicked(self, _btn: Gtk.Button) -> None:
        self._reindex_btn.set_sensitive(False)
        self._rag_status_row.set_subtitle("Indexing…")

        def _worker() -> None:
            try:
                stats = self._rag.index_directories()
            except Exception as exc:
                GLib.idle_add(self._on_reindex_done, None, str(exc))
                return
            GLib.idle_add(self._on_reindex_done, stats, None)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_reindex_done(self, stats: dict[str, int] | None, error: str | None) -> bool:
        self._reindex_btn.set_sensitive(True)
        if error:
            self._rag_status_row.set_subtitle(f"Error: {error}")
            return False
        assert stats is not None
        self._rag_status_row.set_subtitle(
            f"Indexed {stats['indexed_files']} file(s) ({stats['indexed_chunks']} chunks), "
            f"skipped {stats['skipped_files']}, removed {stats['removed_files']}."
        )
        return False
