#!/usr/bin/env bash
set -euo pipefail

APP_NAME="lore"
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${PROJECT_DIR}/.venv"
BIN_DIR="${HOME}/.local/bin"
APPS_DIR="${HOME}/.local/share/applications"
AUTOSTART_DIR="${HOME}/.config/autostart"
ICONS_BASE="${HOME}/.local/share/icons/hicolor"
DATA_DIR="${HOME}/.local/share/lore"

INSTALL_AUTOSTART=0
SKIP_DEPS=0

for arg in "$@"; do
    case "${arg}" in
        --autostart)
            INSTALL_AUTOSTART=1
            ;;
        --no-deps)
            SKIP_DEPS=1
            ;;
        -h|--help)
            cat <<'EOF'
Usage: ./install.sh [options]

Options:
  --autostart   Install ~/.config/autostart/lore.desktop to start Lore on login
  --no-deps     Skip installing system packages via sudo
  -h, --help    Show this help message
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: ${arg}" >&2
            exit 1
            ;;
    esac
done

install_system_deps() {
    if command -v dnf >/dev/null 2>&1; then
        echo "Detected Fedora / dnf"
        sudo dnf install -y \
            python3 python3-pip python3-gobject gtk4 libadwaita python3-dbus \
            pipewire-utils sox python3-evdev \
            cmake gcc-c++ vulkan-loader-devel mesa-vulkan-drivers glslc git curl
    elif command -v apt-get >/dev/null 2>&1; then
        echo "Detected Debian/Ubuntu / apt"
        sudo apt-get update
        sudo apt-get install -y \
            python3 python3-venv python3-pip python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-dbus \
            pipewire-bin sox python3-evdev \
            cmake g++ libvulkan-dev mesa-vulkan-drivers glslc git curl
    elif command -v pacman >/dev/null 2>&1; then
        echo "Detected Arch Linux / pacman"
        sudo pacman -Sy --needed \
            python python-pip python-gobject gtk4 libadwaita python-dbus \
            pipewire sox python-evdev \
            cmake gcc vulkan-headers vulkan-icd-loader shaderc git curl
    else
        echo "Warning: Could not detect dnf, apt-get, or pacman."
        echo "Please install GTK4, Libadwaita, PyGObject, PipeWire utils, python-evdev, and cmake/g++ manually."
    fi
}

install_icon() {
    local src="${PROJECT_DIR}/Lore icon.png"
    if [[ ! -f "${src}" ]]; then
        echo "Warning: '${src}' not found; skipping icon install."
        return 0
    fi

    for size in 256 512; do
        local dest_dir="${ICONS_BASE}/${size}x${size}/apps"
        local dest="${dest_dir}/${APP_NAME}.png"
        mkdir -p "${dest_dir}"
        if command -v magick >/dev/null 2>&1; then
            magick "${src}" -resize "${size}x${size}" "${dest}"
        elif command -v convert >/dev/null 2>&1; then
            convert "${src}" -resize "${size}x${size}" "${dest}"
        elif "${VENV_DIR}/bin/python" -c "import PIL" >/dev/null 2>&1; then
            "${VENV_DIR}/bin/python" -c "
from PIL import Image
img = Image.open('${src}').convert('RGBA')
img.resize((${size}, ${size}), Image.Resampling.LANCZOS).save('${dest}')
"
        else
            cp "${src}" "${dest}"
        fi
    done

    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "${ICONS_BASE}" >/dev/null 2>&1 || true
    fi
}

if [[ "${SKIP_DEPS}" -eq 0 ]]; then
    install_system_deps
else
    echo "Skipping system dependency installation (--no-deps)."
fi

echo "Setting up Python virtual environment at ${VENV_DIR}..."
if [[ ! -d "${VENV_DIR}" ]]; then
    python3 -m venv --system-site-packages "${VENV_DIR}"
fi
"${VENV_DIR}/bin/pip" install --upgrade pip
"${VENV_DIR}/bin/pip" install -e "${PROJECT_DIR}"

mkdir -p "${DATA_DIR}/models/llm" "${DATA_DIR}/models/whisper" "${BIN_DIR}" "${APPS_DIR}"

cat > "${BIN_DIR}/${APP_NAME}" <<EOF
#!/usr/bin/env bash
exec "${VENV_DIR}/bin/python" -m lore.main "\$@"
EOF
chmod +x "${BIN_DIR}/${APP_NAME}"

cp "${PROJECT_DIR}/data/lore.desktop" "${APPS_DIR}/${APP_NAME}.desktop"
if [[ "${INSTALL_AUTOSTART}" -eq 1 ]]; then
    mkdir -p "${AUTOSTART_DIR}"
    cp "${PROJECT_DIR}/data/lore.desktop" "${AUTOSTART_DIR}/${APP_NAME}.desktop"
    echo "Installed autostart entry: ${AUTOSTART_DIR}/${APP_NAME}.desktop"
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APPS_DIR}" >/dev/null 2>&1 || true
fi

install_icon

echo ""
echo "Lore installed successfully!"
echo "  Launcher : ${BIN_DIR}/${APP_NAME}"
echo "  Desktop  : ${APPS_DIR}/${APP_NAME}.desktop"
echo "  Icons    : ${ICONS_BASE}/{256x256,512x512}/apps/${APP_NAME}.png"
echo ""
echo "Notes:"
echo "  - Ensure ${HOME}/.local/bin is in your PATH."
echo "  - For global Copilot-key capture (Super+Shift+F23) on Wayland:"
echo "      sudo usermod -aG input \$USER   # then log out and back in"
echo "  - On GNOME Wayland, enable the 'AppIndicator and KStatusNotifierItem Support'"
echo "    extension to display the top-bar tray icon."
