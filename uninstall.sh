#!/usr/bin/env bash
set -euo pipefail

APP_NAME="lore"
BIN_FILE="${HOME}/.local/bin/${APP_NAME}"
DESKTOP_FILE="${HOME}/.local/share/applications/${APP_NAME}.desktop"
AUTOSTART_FILE="${HOME}/.config/autostart/${APP_NAME}.desktop"
ICONS_BASE="${HOME}/.local/share/icons/hicolor"
DATA_DIR="${HOME}/.local/share/lore"
CONFIG_DIR="${HOME}/.config/lore"

PURGE=0

for arg in "$@"; do
    case "${arg}" in
        --purge)
            PURGE=1
            ;;
        -h|--help)
            cat <<'EOF'
Usage: ./uninstall.sh [options]

Options:
  --purge       Also remove user config (~/.config/lore) and models/RAG DB (~/.local/share/lore)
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

rm -f "${BIN_FILE}" "${DESKTOP_FILE}" "${AUTOSTART_FILE}"
rm -f "${ICONS_BASE}/256x256/apps/${APP_NAME}.png" "${ICONS_BASE}/512x512/apps/${APP_NAME}.png"

if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "${ICONS_BASE}" >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${HOME}/.local/share/applications" >/dev/null 2>&1 || true
fi

if [[ "${PURGE}" -eq 1 ]]; then
    rm -rf "${DATA_DIR}" "${CONFIG_DIR}"
    echo "Removed Lore application files and purged user data/config/models."
else
    echo "Removed Lore launcher, desktop entry, autostart entry, and icons."
    echo "Kept user data/models in ${DATA_DIR} and config in ${CONFIG_DIR} (use --purge to remove)."
fi
