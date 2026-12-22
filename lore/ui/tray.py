"""Top menu bar utility using native GIO StatusNotifierItem + DBusMenu (GTK4-safe).

Avoids importing AyatanaAppIndicator3 (GTK3), which cannot share a process with GTK4.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from gi.repository import Gio, GLib

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ICON_PATH = PROJECT_ROOT / "data" / "icons" / "lore-symbolic.svg"

SNI_OBJECT_PATH = "/StatusNotifierItem"
MENU_OBJECT_PATH = "/MenuBar"

SNI_INTROSPECTION_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg type="i" name="x" direction="in"/>
      <arg type="i" name="y" direction="in"/>
    </method>
  </interface>
</node>
"""

MENU_INTROSPECTION_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{sv}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{sv})" name="properties" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
  </interface>
</node>
"""

_MODE_ITEMS: tuple[tuple[int, str, str], ...] = (
    (11, "auto", "Auto"),
    (12, "local", "Local"),
    (13, "web", "Web"),
)


class LoreTray:
    """Lightweight StatusNotifierItem tray icon for GNOME Wayland top bar."""

    def __init__(
        self,
        *,
        on_open: Callable[[], None],
        on_voice: Callable[[], None],
        on_unload: Callable[[], None],
        on_settings: Callable[[], None],
        on_quit: Callable[[], None],
        on_mode_change: Callable[[str], None] | None = None,
        get_mode: Callable[[], str] | None = None,
        icon_path: Path | str | None = None,
    ) -> None:
        self._icon_path = Path(icon_path) if icon_path is not None else DEFAULT_ICON_PATH
        self._on_mode_change = on_mode_change
        self._get_mode = get_mode or (lambda: "auto")
        self._callbacks: dict[int, Callable[[], None]] = {
            1: on_open,
            2: on_voice,
            3: on_unload,
            4: on_settings,
            5: on_quit,
        }
        for item_id, mode_key, _label in _MODE_ITEMS:
            self._callbacks[item_id] = lambda m=mode_key: self._select_mode(m)

        self._connection: Gio.DBusConnection | None = None
        self._reg_ids: list[int] = []
        self._registered = False
        self._retry_source_id: int = 0
        self._retry_attempts_left: int = 0

    def _select_mode(self, mode_key: str) -> None:
        if self._on_mode_change is not None:
            self._on_mode_change(mode_key)

    def _try_register_watcher(self) -> bool:
        if self._connection is None or self._registered:
            self._retry_source_id = 0
            return False
        bus_name = self._connection.get_unique_name()
        try:
            self._connection.call_sync(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (bus_name,)),
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            self._registered = True
            self._retry_source_id = 0
            logger.info("Registered StatusNotifierItem tray icon (%s)", bus_name)
            return False
        except GLib.Error as exc:
            self._retry_attempts_left -= 1
            if self._retry_attempts_left > 0:
                logger.debug(
                    "StatusNotifierWatcher not ready yet (%d retries left): %s",
                    self._retry_attempts_left,
                    exc,
                )
                return True
            self._retry_source_id = 0
            logger.warning(
                "StatusNotifierWatcher is not active — top-bar tray icon will not appear. "
                "On GNOME Wayland, enable the 'AppIndicator and KStatusNotifierItem Support' "
                "extension (e.g. `sudo dnf install gnome-shell-extension-appindicator` and "
                "enable it in Extensions). Details: %s",
                exc,
            )
            return False

    def start(self) -> bool:
        """Register StatusNotifierItem on the session D-Bus. Returns True if active."""
        try:
            self._connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as exc:
            logger.warning("Session D-Bus unavailable; skipping tray icon: %s", exc)
            return False

        sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_INTROSPECTION_XML)
        menu_info = Gio.DBusNodeInfo.new_for_xml(MENU_INTROSPECTION_XML)

        self._reg_ids.append(
            self._connection.register_object(
                SNI_OBJECT_PATH,
                sni_info.interfaces[0],
                self._on_sni_method,
                self._on_sni_get_property,
                None,
            )
        )
        self._reg_ids.append(
            self._connection.register_object(
                MENU_OBJECT_PATH,
                menu_info.interfaces[0],
                self._on_menu_method,
                self._on_menu_get_property,
                None,
            )
        )

        self._retry_attempts_left = 3
        self._try_register_watcher()
        if not self._registered and self._retry_attempts_left > 0:
            self._retry_source_id = GLib.timeout_add_seconds(2, self._try_register_watcher)
        return self._registered

    def stop(self) -> None:
        if self._retry_source_id:
            if GLib.main_context_default().find_source_by_id(self._retry_source_id) is not None:
                GLib.source_remove(self._retry_source_id)
            self._retry_source_id = 0
        if self._connection is not None:
            for reg_id in self._reg_ids:
                self._connection.unregister_object(reg_id)
        self._reg_ids.clear()
        self._registered = False

    def _build_layout_children(self) -> list[GLib.Variant]:
        active_mode = self._get_mode()
        mode_children = [
            GLib.Variant(
                "(ia{sv}av)",
                (
                    item_id,
                    {
                        "label": GLib.Variant("s", label),
                        "toggle-type": GLib.Variant("s", "radio"),
                        "toggle-state": GLib.Variant("i", 1 if mode_key == active_mode else 0),
                        "enabled": GLib.Variant("b", True),
                        "visible": GLib.Variant("b", True),
                    },
                    [],
                ),
            )
            for item_id, mode_key, label in _MODE_ITEMS
        ]

        def _entry(item_id: int, label: str) -> GLib.Variant:
            return GLib.Variant(
                "(ia{sv}av)",
                (
                    item_id,
                    {
                        "label": GLib.Variant("s", label),
                        "enabled": GLib.Variant("b", True),
                        "visible": GLib.Variant("b", True),
                    },
                    [],
                ),
            )

        mode_submenu = GLib.Variant(
            "(ia{sv}av)",
            (
                10,
                {
                    "label": GLib.Variant("s", "Mode"),
                    "children-display": GLib.Variant("s", "submenu"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
                mode_children,
            ),
        )

        return [
            _entry(1, "Open Lore"),
            _entry(2, "Voice Mode"),
            mode_submenu,
            _entry(3, "Unload Model"),
            _entry(4, "Settings"),
            _entry(5, "Quit"),
        ]

    def _on_sni_method(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method: str,
        _params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method == "Activate":
            GLib.idle_add(self._invoke_callback, 1)
        elif method == "SecondaryActivate":
            GLib.idle_add(self._invoke_callback, 2)
        invocation.return_value(None)

    def _on_sni_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop: str,
    ) -> GLib.Variant | None:
        values: dict[str, GLib.Variant] = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "lore-ai"),
            "Title": GLib.Variant("s", "Lore"),
            "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", self._icon_path.stem),
            "IconThemePath": GLib.Variant("s", str(self._icon_path.parent)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_OBJECT_PATH),
        }
        return values.get(prop)

    def _on_menu_method(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method == "GetLayout":
            layout = (
                0,
                {"children-display": GLib.Variant("s", "submenu")},
                self._build_layout_children(),
            )
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (1, layout)))
            return
        if method == "GetGroupProperties":
            ids = list(params.unpack()[0])
            label_map: dict[int, str] = {
                1: "Open Lore",
                2: "Voice Mode",
                3: "Unload Model",
                4: "Settings",
                5: "Quit",
                10: "Mode",
                11: "Auto",
                12: "Local",
                13: "Web",
            }
            props: list[tuple[int, dict[str, Any]]] = [
                (item_id, {"label": GLib.Variant("s", label_map[item_id])})
                for item_id in ids
                if item_id in label_map
            ]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (props,)))
            return
        if method == "Event":
            item_id, event_id, _data, _ts = params.unpack()
            if event_id == "clicked" and item_id in self._callbacks:
                GLib.idle_add(self._invoke_callback, int(item_id))
            invocation.return_value(None)
            return
        if method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
            return
        invocation.return_value(None)

    def _on_menu_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop: str,
    ) -> GLib.Variant | None:
        values: dict[str, GLib.Variant] = {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
        }
        return values.get(prop)

    def _invoke_callback(self, item_id: int) -> bool:
        cb = self._callbacks.get(item_id)
        if cb is not None:
            cb()
        return False
