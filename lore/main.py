"""Lore — Adw.Application entry point and Unix domain socket IPC server."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLibUnix", "2.0")
from gi.repository import Adw, Gio, GLib, GLibUnix

from lore.config import ConfigStore
from lore.engine.llm import LlamaServerManager
from lore.engine.rag import LocalRAGIndexer
from lore.engine.whisper import WhisperSTT
from lore.hotkey.daemon import HotkeyDaemon
from lore.search.router import SearchRouter
from lore.ui.overlay import LoreOverlay, apply_theme_css
from lore.ui.settings import LoreSettingsWindow
from lore.ui.tray import LoreTray

logger = logging.getLogger(__name__)

APP_ID = "dev.lore.Launcher"
VALID_COMMANDS = ("toggle", "chat", "voice", "voice_stop", "hide", "quit")


def default_socket_path() -> Path:
    """Return IPC socket path at $XDG_RUNTIME_DIR/lore.sock or /tmp/lore-$UID.sock."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return Path(runtime_dir) / "lore.sock"
    return Path(f"/tmp/lore-{os.getuid()}.sock")


def send_ipc_command(command: str, socket_path: Path | None = None) -> bool:
    """Send a line command to a running Lore instance. Returns True if delivered."""
    path = socket_path or default_socket_path()
    if not path.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1.5)
            client.connect(str(path))
            client.sendall(f"{command}\n".encode("utf-8"))
        return True
    except OSError:
        return False


class IPCServer:
    """Non-blocking Unix domain socket IPC server integrated with GLib main loop."""

    def __init__(self, handler, socket_path: Path | None = None) -> None:
        self.socket_path = socket_path or default_socket_path()
        self._handler = handler
        self._sock: socket.socket | None = None
        self._watch_id: int = 0

    def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink(missing_ok=True)

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        sock.listen(8)
        sock.setblocking(False)
        self._sock = sock
        self._watch_id = GLib.io_add_watch(
            sock.fileno(),
            GLib.PRIORITY_DEFAULT,
            GLib.IOCondition.IN,
            self._on_accept,
        )
        logger.info("IPC server listening at %s", self.socket_path)

    def stop(self) -> None:
        if self._watch_id:
            GLib.source_remove(self._watch_id)
            self._watch_id = 0
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        self.socket_path.unlink(missing_ok=True)

    def _on_accept(self, _fd: int, _condition: GLib.IOCondition) -> bool:
        if self._sock is None:
            return False
        try:
            conn, _ = self._sock.accept()
        except BlockingIOError:
            return True
        except OSError:
            return False
        try:
            conn.settimeout(0.5)
            data = conn.recv(1024).decode("utf-8", errors="ignore").strip()
            for line in data.splitlines():
                cmd = line.strip().lower()
                if cmd in VALID_COMMANDS:
                    GLib.idle_add(self._dispatch, cmd)
                elif cmd:
                    logger.warning("Ignoring unknown IPC command: %r", cmd)
        finally:
            conn.close()
        return True

    def _dispatch(self, cmd: str) -> bool:
        self._handler(cmd)
        return False


class LoreApplication(Adw.Application):
    """Persistent background application wiring Lore's backend and GTK4 UI."""

    def __init__(self, initial_command: str | None = None) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.FLAGS_NONE)
        self._initial_command = initial_command
        self.config = ConfigStore()
        self.llm = LlamaServerManager(self.config)
        self.stt = WhisperSTT(self.config)
        self.search_router = SearchRouter(self.config)
        self.rag = LocalRAGIndexer(self.config)
        self.hotkey = HotkeyDaemon(
            self.config,
            on_command=lambda cmd: GLib.idle_add(self._dispatch_from_thread, cmd),
        )
        self.overlay: LoreOverlay | None = None
        self.settings_window: LoreSettingsWindow | None = None
        self.tray: LoreTray | None = None
        self.ipc = IPCServer(self.handle_command)
        self._initialized = False
        self._sigint_source_id: int = 0

    def _dispatch_from_thread(self, cmd: str) -> bool:
        self.handle_command(cmd)
        return False

    def _on_sigint(self) -> bool:
        self._sigint_source_id = 0
        logger.info("Received SIGINT; shutting down Lore cleanly")
        self.quit()
        return False

    def do_activate(self) -> None:  # noqa: N802 - GObject virtual method
        if not self._initialized:
            self._initialized = True
            self.hold()
            self._sigint_source_id = GLibUnix.signal_add(
                GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_sigint
            )
            apply_theme_css()
            self.overlay = LoreOverlay(
                application=self,
                config=self.config,
                llm=self.llm,
                stt=self.stt,
                search_router=self.search_router,
                rag=self.rag,
            )
            self.tray = LoreTray(
                on_open=lambda: self.handle_command("chat"),
                on_voice=lambda: self.handle_command("voice"),
                on_unload=self.llm.stop,
                on_settings=self._on_settings_requested,
                on_quit=lambda: self.handle_command("quit"),
                on_mode_change=lambda m: self.config.set("search_mode", m),
                get_mode=lambda: str(self.config.get("search_mode", "auto") or "auto"),
            )
            self.tray.start()
            self.ipc.start()
            self.hotkey.start()

        if self._initial_command:
            cmd = self._initial_command
            self._initial_command = None
            self.handle_command(cmd)
        elif self.overlay is not None:
            self.overlay.show_chat()

    def do_shutdown(self) -> None:  # noqa: N802 - GObject virtual method
        if self._sigint_source_id:
            if GLib.main_context_default().find_source_by_id(self._sigint_source_id) is not None:
                GLib.source_remove(self._sigint_source_id)
            self._sigint_source_id = 0
        self.hotkey.stop()
        self.ipc.stop()
        if self.tray is not None:
            self.tray.stop()
        self.llm.stop()
        Adw.Application.do_shutdown(self)

    def _on_appearance_changed(self) -> None:
        if self.overlay is not None:
            self.overlay.refresh_theme()

    def _on_hotkey_changed(self) -> None:
        self.hotkey.reload_binding()

    def _on_settings_requested(self) -> None:
        if self.settings_window is None:
            self.settings_window = LoreSettingsWindow(
                application=self,
                config=self.config,
                llm=self.llm,
                rag=self.rag,
                on_appearance_changed=self._on_appearance_changed,
                on_hotkey_changed=self._on_hotkey_changed,
            )
        self.settings_window.present()

    def handle_command(self, cmd: str) -> None:
        if cmd == "toggle":
            if self.overlay is not None:
                self.overlay.toggle()
        elif cmd == "chat":
            if self.overlay is not None:
                self.overlay.show_chat()
        elif cmd == "voice":
            if self.overlay is not None:
                self.overlay.show_voice()
        elif cmd == "voice_stop":
            if self.overlay is not None:
                self.overlay.stop_voice_and_submit()
        elif cmd == "hide":
            if self.overlay is not None:
                self.overlay.hide_overlay()
        elif cmd == "quit":
            self.quit()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Lore — native local AI launcher")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--toggle", action="store_true", help="Toggle overlay visibility")
    group.add_argument("--chat", action="store_true", help="Open overlay in chat mode")
    group.add_argument("--voice", action="store_true", help="Open overlay in voice mode")
    group.add_argument(
        "--voice-stop",
        dest="voice_stop",
        action="store_true",
        help="Stop active voice recording, transcribe, and submit",
    )
    group.add_argument("--hide", action="store_true", help="Hide overlay")
    group.add_argument("--quit", action="store_true", help="Quit running Lore instance")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = parse_args(argv)
    cli_cmd: str | None = None
    for name in VALID_COMMANDS:
        if getattr(args, name, False):
            cli_cmd = name
            break

    # If a running instance exists and a CLI command was supplied, forward it and exit.
    if cli_cmd is not None and send_ipc_command(cli_cmd):
        return 0
    if cli_cmd in ("hide", "quit"):
        return 0

    app = LoreApplication(initial_command=cli_cmd)
    return int(app.run([]))


if __name__ == "__main__":
    sys.exit(main())
