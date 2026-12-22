# Lore

A lightweight, native **GTK4 / Libadwaita** local AI launcher and voice utility for Linux Wayland desktops.
<img width="1078" height="894" alt="image" src="https://github.com/user-attachments/assets/becf733e-b6f1-49a7-9977-49be59e0a78f" />
<img width="1078" height="1038" alt="image" src="https://github.com/user-attachments/assets/f9ef6350-bfbc-41ed-89a9-217403b47da1" />

## Features

- **Minimal floating overlay** with light/dark theme syncing, frosted-glass or solid surfaces, yellow accents, and internal scrolling for long answers.
- **Local LLM engine** powered by `llama.cpp` (`llama-server`) with Vulkan GPU acceleration, streaming `/v1/chat/completions`, idle RAM unloading, and a Hugging Face starter-model downloader.
- **Voice input (hold-to-talk)** using PipeWire (`pw-record` / `sox`) and `whisper.cpp` (`ggml-small.en.bin`), transcribing and auto-submitting on release.
- **Global Wayland hotkey daemon** (`python-evdev`) supporting short-press chat toggle and long-press hold-to-talk (defaults to the Copilot key: `Super+Shift+F23`).
- **Web search with automatic failover** across **Exa** (with highlights) and **Tavily**, plus clickable source chips and live-data grounding rules.
- **Local file RAG** backed by `sqlite-vec` with incremental mtime indexing.
- **Native tray utility** via GIO `StatusNotifierItem` / `com.canonical.dbusmenu` (GTK4-safe) with mode switching (`Auto`, `Local`, `Web`), model unloading, and Settings.

## Supported Distributions

- **Fedora** (`dnf`)
- **Debian / Ubuntu** (`apt-get`)
- **Arch Linux** (`pacman`)

## Installation

```bash
chmod +x install.sh uninstall.sh
./install.sh
```

Optional flags:

- `./install.sh --autostart` — also install `~/.config/autostart/lore.desktop` to launch on login
- `./install.sh --no-deps` — skip `sudo` system package installation

### Uninstall

```bash
./uninstall.sh          # keeps models & config in ~/.local/share/lore and ~/.config/lore
./uninstall.sh --purge  # removes models, RAG DB, and config too
```

## Configuration & Wayland Notes

- **Global hotkey / Copilot key (`input` group)**: Reading `/dev/input/event*` requires membership in the `input` group:
  ```bash
  sudo usermod -aG input $USER
  ```
  Log out and back in for your Wayland session to pick it up.
- **GNOME top-bar tray icon**: Enable the **AppIndicator and KStatusNotifierItem Support** GNOME extension (on Fedora: `sudo dnf install gnome-shell-extension-appindicator`).
- **Local LLM (`llama-server`) & Whisper**: Lore expects `llama-server` under `vendor/llama.cpp/build/bin/llama-server` and `whisper-cli` under `vendor/whisper.cpp/build/bin/whisper-cli`, with GGUF models in `~/.local/share/lore/models/llm/` and Whisper models in `~/.local/share/lore/models/whisper/`.
- **Web search keys**: Configure **Exa** (`EXA_API_KEY`) and **Tavily** (`TAVILY_API_KEY`) in **Settings → Search** or via environment variables. Settings are stored in `~/.config/lore/lore.db`.
- **CLI / IPC commands**: `lore --toggle`, `lore --chat`, `lore --voice`, `lore --voice-stop`, `lore --hide`, `lore --quit`.

## License

[MIT](LICENSE)
