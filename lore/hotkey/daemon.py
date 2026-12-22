"""Wayland global hotkey daemon using python-evdev with short/long-press detection."""

from __future__ import annotations

import logging
import select
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable

from lore.config import ConfigStore

logger = logging.getLogger(__name__)

# Canonical token -> accepted evdev KEY_* names (handles left/right modifiers).
_TOKEN_ALIASES: dict[str, tuple[str, ...]] = {
    "SUPER": ("KEY_LEFTMETA", "KEY_RIGHTMETA"),
    "META": ("KEY_LEFTMETA", "KEY_RIGHTMETA"),
    "WIN": ("KEY_LEFTMETA", "KEY_RIGHTMETA"),
    "SHIFT": ("KEY_LEFTSHIFT", "KEY_RIGHTSHIFT"),
    "CTRL": ("KEY_LEFTCTRL", "KEY_RIGHTCTRL"),
    "CONTROL": ("KEY_LEFTCTRL", "KEY_RIGHTCTRL"),
    "ALT": ("KEY_LEFTALT", "KEY_RIGHTALT"),
}


@dataclass(frozen=True, slots=True)
class KeyChord:
    """Parsed hotkey binding: modifier groups (any key per group) + primary trigger key."""

    modifier_groups: tuple[frozenset[str], ...]
    trigger_key: str

    @property
    def all_relevant_keys(self) -> frozenset[str]:
        keys: set[str] = {self.trigger_key}
        for group in self.modifier_groups:
            keys.update(group)
        return frozenset(keys)


def parse_hotkey_binding(binding: str) -> KeyChord:
    """Parse a binding string like 'Super+Shift+F23' into a KeyChord."""
    parts = [p.strip() for p in binding.split("+") if p.strip()]
    if not parts:
        raise ValueError("Hotkey binding cannot be empty")

    modifiers: list[frozenset[str]] = []
    for token in parts[:-1]:
        upper = token.upper()
        if upper in _TOKEN_ALIASES:
            modifiers.append(frozenset(_TOKEN_ALIASES[upper]))
        else:
            key_name = upper if upper.startswith("KEY_") else f"KEY_{upper}"
            modifiers.append(frozenset((key_name,)))

    trigger_raw = parts[-1].upper()
    trigger_key = trigger_raw if trigger_raw.startswith("KEY_") else f"KEY_{trigger_raw}"
    return KeyChord(modifier_groups=tuple(modifiers), trigger_key=trigger_key)


class HotkeyStateMachine:
    """Tracks pressed keys and emits 'toggle' (short press) or 'voice' (long press)."""

    def __init__(
        self,
        chord: KeyChord,
        *,
        long_press_ms: int = 300,
        on_command: Callable[[str], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.chord = chord
        self.long_press_ms = max(50, int(long_press_ms))
        self._on_command = on_command
        self._clock = clock
        self._pressed: set[str] = set()
        self._chord_down_at: float | None = None
        self._long_press_fired = False

    def update_binding(self, chord: KeyChord, long_press_ms: int) -> None:
        self.chord = chord
        self.long_press_ms = max(50, int(long_press_ms))
        self._chord_down_at = None
        self._long_press_fired = False

    def _modifiers_active(self) -> bool:
        return all(bool(group & self._pressed) for group in self.chord.modifier_groups)

    def handle_key(self, key_name: str, value: int) -> None:
        """Process a key event (value: 0=up, 1=down, 2=repeat)."""
        if value == 1:
            self._pressed.add(key_name)
            if (
                key_name == self.chord.trigger_key
                and self._modifiers_active()
                and self._chord_down_at is None
            ):
                self._chord_down_at = self._clock()
                self._long_press_fired = False
        elif value == 2:
            self.check_long_press()
        elif value == 0:
            self._pressed.discard(key_name)
            if key_name == self.chord.trigger_key and self._chord_down_at is not None:
                elapsed_ms = (self._clock() - self._chord_down_at) * 1000.0
                fired_voice = self._long_press_fired
                self._chord_down_at = None
                self._long_press_fired = False
                if fired_voice:
                    self._on_command("voice_stop")
                elif elapsed_ms >= self.long_press_ms:
                    self._on_command("voice")
                else:
                    self._on_command("toggle")

    def check_long_press(self) -> None:
        """Fire 'voice' immediately once hold time reaches long_press_ms."""
        if self._chord_down_at is None or self._long_press_fired:
            return
        elapsed_ms = (self._clock() - self._chord_down_at) * 1000.0
        if elapsed_ms >= self.long_press_ms:
            self._long_press_fired = True
            self._on_command("voice")


class HotkeyDaemon:
    """Background evdev keyboard listener dispatching short/long-press IPC commands."""

    def __init__(
        self,
        config: ConfigStore | None = None,
        *,
        on_command: Callable[[str], None] | None = None,
    ) -> None:
        self._config = config or ConfigStore()
        self._on_command = on_command
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._devices: list = []

        binding = str(self._config.get("hotkey_binding", "Super+Shift+F23") or "Super+Shift+F23")
        long_press_ms = int(self._config.get("hotkey_long_press_ms", "300") or 300)
        self._state = HotkeyStateMachine(
            parse_hotkey_binding(binding),
            long_press_ms=long_press_ms,
            on_command=self._dispatch_command,
        )

    def _dispatch_command(self, cmd: str) -> None:
        logger.info("Hotkey %s triggered -> dispatching %r", self._config.get("hotkey_binding", "Super+Shift+F23"), cmd)
        if self._on_command is not None:
            self._on_command(cmd)
        else:
            from lore.main import send_ipc_command

            send_ipc_command(cmd)

    def reload_binding(self) -> KeyChord:
        """Reload hotkey_binding and hotkey_long_press_ms from ConfigStore dynamically."""
        binding = str(self._config.get("hotkey_binding", "Super+Shift+F23") or "Super+Shift+F23")
        long_press_ms = int(self._config.get("hotkey_long_press_ms", "300") or 300)
        chord = parse_hotkey_binding(binding)
        with self._lock:
            self._state.update_binding(chord, long_press_ms)
        logger.info("Reloaded hotkey binding: %s (long-press %dms)", binding, long_press_ms)
        return chord

    def _discover_keyboards(self) -> list:
        try:
            import evdev
            from evdev import ecodes
        except ImportError:
            logger.warning("python-evdev is not installed; global hotkey daemon disabled")
            return []

        keyboards = []
        paths = evdev.list_devices()
        if not paths:
            logger.warning(
                "No readable /dev/input/event* devices found. "
                "Add your user to the 'input' group (sudo usermod -aG input $USER) "
                "and re-log in to enable the global Copilot-key hotkey daemon."
            )
            return []

        for path in paths:
            try:
                dev = evdev.InputDevice(path)
                caps = dev.capabilities()
                keys = caps.get(ecodes.EV_KEY, ())
                if ecodes.KEY_A in keys or ecodes.KEY_ENTER in keys:
                    keyboards.append(dev)
                else:
                    dev.close()
            except PermissionError:
                logger.warning(
                    "Permission denied reading %s; add your user to the 'input' group "
                    "(sudo usermod -aG input $USER) to enable global hotkeys.",
                    path,
                )
            except OSError:
                continue
        return keyboards

    def start(self) -> bool:
        """Start the background listener thread. Returns False if no devices are readable."""
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._devices = self._discover_keyboards()
        if not self._devices:
            return False

        matched = [f"{dev.path} ({dev.name})" for dev in self._devices]
        self._thread = threading.Thread(target=self._run_loop, name="lore-hotkey", daemon=True)
        self._thread.start()
        logger.info(
            "Hotkey daemon listening on %d keyboard device(s) for %s: %s",
            len(self._devices),
            self._config.get("hotkey_binding", "Super+Shift+F23"),
            ", ".join(matched),
        )
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        for dev in self._devices:
            try:
                dev.close()
            except OSError:
                pass
        self._devices.clear()

    def _run_loop(self) -> None:
        from evdev import ecodes

        while not self._stop_event.is_set():
            readable_fds = {dev.fileno(): dev for dev in self._devices}
            if not readable_fds:
                break
            try:
                ready, _, _ = select.select(list(readable_fds.keys()), [], [], 0.05)
            except (OSError, ValueError):
                break

            with self._lock:
                self._state.check_long_press()

            for fd in ready:
                dev = readable_fds.get(fd)
                if dev is None:
                    continue
                try:
                    for event in dev.read():
                        if event.type != ecodes.EV_KEY:
                            continue
                        key_name = ecodes.KEY.get(event.code)
                        if isinstance(key_name, Iterable) and not isinstance(key_name, str):
                            key_name = next(iter(key_name), None)
                        if isinstance(key_name, str):
                            with self._lock:
                                self._state.handle_key(key_name, event.value)
                except OSError:
                    continue
