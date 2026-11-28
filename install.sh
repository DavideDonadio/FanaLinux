#!/usr/bin/env bash
# ==============================================================================
# FanaLinux Installer
# Native Linux Control Panel & Telemetry Suite for Fanatec Hardware
# https://github.com/DavideDonadio/fanalinux
# ==============================================================================

set -e

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
BOLD='\033[1m'
NC='\033[0m'

echo -e "${BOLD}${BLUE}====================================================${NC}"
echo -e "${BOLD}${GREEN}   FanaLinux Automated Installer (GTK4/Libadwaita)  ${NC}"
echo -e "${BOLD}${BLUE}====================================================${NC}\n"

# 1. Determine script directory (handles both git clone and curl execution)
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 2. Check Python Version (>= 3.10)
if ! command -v python3 &>/dev/null; then
    echo -e "${RED}[ERROR] Python 3 is not installed. Please install Python 3.10 or newer.${NC}"
    exit 1
fi

PY_VER=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
PY_MAJOR=$(echo "$PY_VER" | cut -d. -f1)
PY_MINOR=$(echo "$PY_VER" | cut -d. -f2)

if [ "$PY_MAJOR" -lt 3 ] || [ "$PY_MAJOR" -eq 3 -a "$PY_MINOR" -lt 10 ]; then
    echo -e "${RED}[ERROR] Python 3.10 or newer is required (detected Python $PY_VER).${NC}"
    exit 1
fi
echo -e "${GREEN}[✓] Detected Python $PY_VER${NC}"

# 3. Check System Dependencies (PyGObject, GTK4, Libadwaita)
echo -e "${BLUE}[*] Checking GTK4 and Libadwaita bindings...${NC}"
MISSING_DEPS=0
python3 -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1'); from gi.repository import Gtk, Adw; import cairo" 2>/dev/null || MISSING_DEPS=1

if [ "$MISSING_DEPS" -eq 1 ]; then
    echo -e "${YELLOW}[!] Missing GTK4 or Libadwaita Python bindings.${NC}"
    echo -e "${BOLD}Please install the system packages for your distribution:${NC}\n"
    if [ -f /etc/fedora-release ]; then
        echo -e "  ${BOLD}Fedora:${NC} sudo dnf install -y python3-gobject libadwaita gtk4"
    elif [ -f /etc/arch-release ]; then
        echo -e "  ${BOLD}Arch Linux:${NC} sudo pacman -S --needed python-gobject python-cairo libadwaita gtk4"
    elif [ -f /etc/debian_version ] || [ -f /etc/ubuntu-release ]; then
        echo -e "  ${BOLD}Ubuntu/Debian:${NC} sudo apt install -y python3-gi python3-gi-cairo gir1.2-adw-1 gir1.2-gtk-4.0"
    else
        echo -e "  Install python3-gobject, gtk4, and libadwaita from your package manager."
    fi
    echo ""
    read -rp "Would you like to continue anyway? (y/N): " CONT
    if [[ ! "$CONT" =~ ^[Yy]$ ]]; then
        exit 1
    fi
else
    echo -e "${GREEN}[✓] GTK4 and Libadwaita bindings verified!${NC}"
fi

# 4. Target Directories
INSTALL_DIR="$HOME/.local/share/fanalinux"
BIN_DIR="$HOME/.local/bin"
APP_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor"

mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$APP_DIR"

# 4.5. Check Build Dependencies (hidapi compiles against libusb + libudev headers).
# System upgrades love to prune -devel packages, so fail fast here with the
# exact fix instead of dying halfway through the pip install.
echo -e "${BLUE}[*] Checking build dependencies (libusb, libudev headers)...${NC}"
MISSING_BUILD_DEPS=""
for pc in libusb-1.0 libudev; do
    pkg-config --exists "$pc" 2>/dev/null || MISSING_BUILD_DEPS="$MISSING_BUILD_DEPS $pc"
done
if [ -n "$MISSING_BUILD_DEPS" ]; then
    echo -e "${RED}[!] Missing build dependencies:$MISSING_BUILD_DEPS${NC}" >&2
    if [ -f /etc/fedora-release ]; then
        echo -e "  ${BOLD}Fedora:${NC} sudo dnf install -y libusb1-devel systemd-devel" >&2
    elif [ -f /etc/arch-release ]; then
        echo -e "  ${BOLD}Arch Linux:${NC} sudo pacman -S --needed libusb systemd-libs" >&2
    elif [ -f /etc/debian_version ] || [ -f /etc/ubuntu-release ]; then
        echo -e "  ${BOLD}Ubuntu/Debian:${NC} sudo apt install -y libusb-1.0-0-dev libudev-dev" >&2
    else
        echo -e "  Install the libusb-1.0 and libudev development headers from your package manager." >&2
    fi
    echo -e "${YELLOW}Re-run ./install.sh after installing them.${NC}" >&2
    exit 1
fi
echo -e "${GREEN}[✓] Build dependencies present.${NC}"

# 5. Create Isolated Virtual Environment (PEP 668 compliant across modern distros)
echo -e "${BLUE}[*] Setting up isolated application environment in $INSTALL_DIR...${NC}"
python3 -m venv --system-site-packages "$INSTALL_DIR/venv"

echo -e "${BLUE}[*] Installing FanaLinux and Python dependencies...${NC}"
PIP_BIN="$INSTALL_DIR/venv/bin/pip"
"$PIP_BIN" install --upgrade pip setuptools wheel --quiet
# The isiMotor Pulse telemetry packages are not on PyPI (uv workspace
# siblings), so pre-install them with --no-deps; the main install then
# sees them satisfied and resolves everything else normally.
if ! command -v git &>/dev/null; then
    echo -e "${RED}[!] git is required to fetch the telemetry plugin client.${NC}" >&2
    if [ -f /etc/fedora-release ]; then
        echo -e "  ${BOLD}Fedora:${NC} sudo dnf install -y git" >&2
    elif [ -f /etc/arch-release ]; then
        echo -e "  ${BOLD}Arch Linux:${NC} sudo pacman -S --needed git" >&2
    elif [ -f /etc/debian_version ] || [ -f /etc/ubuntu-release ]; then
        echo -e "  ${BOLD}Ubuntu/Debian:${NC} sudo apt install -y git" >&2
    fi
    exit 1
fi
PULSE_BASE="git+https://github.com/marcgardent/isiMotor-Pulse-Plugin.git#subdirectory=binding/python"
"$PIP_BIN" install --no-deps "isimotor-pulse-types @ $PULSE_BASE/isimotor-pulse-types" --quiet
"$PIP_BIN" install --no-deps "isimotor-pulse-client @ $PULSE_BASE/isimotor-pulse-client" --quiet
"$PIP_BIN" install "$SRC_DIR" --quiet

# 6. Symlink Executable
ln -sf "$INSTALL_DIR/venv/bin/fanalinux" "$BIN_DIR/fanalinux"
echo -e "${GREEN}[✓] Installed CLI binary to $BIN_DIR/fanalinux${NC}"

# 7. Install Application Icons
echo -e "${BLUE}[*] Installing desktop icons...${NC}"
ICONS_SRC="$SRC_DIR/fanalinux/resources/icons"

if [ -d "$ICONS_SRC" ]; then
    for size in 48 64 128 256 512; do
        if [ -f "$ICONS_SRC/io.github.davidedonadio.fanalinux_${size}.png" ]; then
            DEST="$ICON_DIR/${size}x${size}/apps"
            mkdir -p "$DEST"
            cp "$ICONS_SRC/io.github.davidedonadio.fanalinux_${size}.png" "$DEST/io.github.davidedonadio.fanalinux.png"
        fi
    done
    if [ -f "$ICONS_SRC/io.github.davidedonadio.fanalinux.svg" ]; then
        DEST="$ICON_DIR/scalable/apps"
        mkdir -p "$DEST"
        cp "$ICONS_SRC/io.github.davidedonadio.fanalinux.svg" "$DEST/"
    fi
    echo -e "${GREEN}[✓] Desktop icons installed!${NC}"
fi

# 8. Install .desktop Entry
echo -e "${BLUE}[*] Installing desktop application entry...${NC}"
cat <<EOF > "$APP_DIR/io.github.davidedonadio.fanalinux.desktop"
[Desktop Entry]
Name=FanaLinux
GenericName=Fanatec Control Suite
Comment=Native Linux Control Panel, Telemetry Bridge & FFB Tuning for Fanatec Hardware
Exec=sh -c 'PATH="\$HOME/.local/bin:\$PATH" exec fanalinux'
Icon=io.github.davidedonadio.fanalinux
Terminal=false
Type=Application
Categories=HardwareSettings;Settings;Game;Simulation;
Keywords=fanatec;simracing;csl-dd;force-feedback;telemetry;
StartupNotify=true
EOF
chmod +x "$APP_DIR/io.github.davidedonadio.fanalinux.desktop"
echo -e "${GREEN}[✓] Desktop entry created at $APP_DIR/io.github.davidedonadio.fanalinux.desktop${NC}"

# Update desktop and icon databases
command -v update-desktop-database &>/dev/null && update-desktop-database "$APP_DIR" &>/dev/null || true
command -v gtk-update-icon-cache &>/dev/null && gtk-update-icon-cache -f -t "$ICON_DIR" &>/dev/null || true

# 9. Configure Fanatec USB Udev Permissions
echo ""
echo -e "${BOLD}${BLUE}--- Hardware Permissions (udev) ---${NC}"
echo "FanaLinux needs non-root permission to communicate with Fanatec hardware via /dev/hidraw."

UDEV_RULE_SRC="$SRC_DIR/udev/70-fanatec-fanalinux.rules"
UDEV_TARGET="/etc/udev/rules.d/70-fanatec-fanalinux.rules"
UDEV_LEGACY="/etc/udev/rules.d/99-fanatec-fanalinux.rules"

udev_manual_hint() {
    echo -e "${YELLOW}[!] Skipped udev installation. You can install it manually later with:${NC}"
    echo "    sudo install -m 644 $UDEV_RULE_SRC $UDEV_TARGET && sudo rm -f $UDEV_LEGACY && sudo udevadm control --reload-rules && sudo udevadm trigger"
}

if [ -f "$UDEV_RULE_SRC" ]; then
    if [ -f "$UDEV_TARGET" ] && cmp -s "$UDEV_RULE_SRC" "$UDEV_TARGET" && [ ! -f "$UDEV_LEGACY" ]; then
        echo -e "${GREEN}[✓] Udev rules already up to date at $UDEV_TARGET${NC}"
    elif [ ! -t 0 ]; then
        echo -e "${YELLOW}[!] No terminal: skipping udev installation (needs sudo).${NC}"
        udev_manual_hint
    else
        echo -e "${YELLOW}Installing/updating udev rule requires sudo access:${NC}"
        echo "  sudo install -m 644 $UDEV_RULE_SRC $UDEV_TARGET"
        if [ -f "$UDEV_LEGACY" ]; then
            echo "  sudo rm -f $UDEV_LEGACY"
        fi
        echo "  sudo udevadm control --reload-rules && sudo udevadm trigger"
        echo ""
        read -rp "Install/update udev rule now with sudo? (Y/n): " INSTALL_UDEV
        if [[ ! "$INSTALL_UDEV" =~ ^[Nn]$ ]]; then
            if sudo install -m 644 "$UDEV_RULE_SRC" "$UDEV_TARGET" \
                && { [ ! -f "$UDEV_LEGACY" ] || sudo rm -f "$UDEV_LEGACY"; } \
                && sudo udevadm control --reload-rules \
                && sudo udevadm trigger; then
                echo -e "${GREEN}[✓] Udev rule installed and reloaded!${NC}"
            else
                echo -e "${RED}[!] Udev installation failed; hardware access may need the manual steps below.${NC}" >&2
                udev_manual_hint
            fi
        else
            udev_manual_hint
        fi
    fi
fi

# Standalone USB pedal mapper: update these rules even on an existing install.
echo ""
echo "USB ClubSport V3 brake-force mapping needs input and uinput permissions."
if [ -t 0 ]; then
    read -rp "Install/update pedal permissions and enable uinput with sudo? (Y/n): " INSTALL_PEDALS
else
    echo "Non-interactive install: skipping pedal udev setup (see docs/PEDALS.md)."
    INSTALL_PEDALS=n
fi
if [[ ! "$INSTALL_PEDALS" =~ ^[Nn]$ ]]; then
    PEDALS_OK=1
    for f in "$SRC_DIR/udev/70-fanalinux-pedals.rules" "$SRC_DIR/udev/fanalinux-pedals.conf"; do
        if [ ! -f "$f" ]; then
            echo -e "${RED}[!] Missing source file: $f${NC}" >&2
            PEDALS_OK=0
        fi
    done
    [ "$PEDALS_OK" -eq 1 ] && sudo install -m 644 "$SRC_DIR/udev/70-fanalinux-pedals.rules" /etc/udev/rules.d/70-fanalinux-pedals.rules || PEDALS_OK=0
    [ "$PEDALS_OK" -eq 1 ] && sudo install -m 644 "$SRC_DIR/udev/fanalinux-pedals.conf" /etc/modules-load.d/fanalinux-pedals.conf || PEDALS_OK=0
    [ "$PEDALS_OK" -eq 1 ] && sudo modprobe uinput || PEDALS_OK=0
    [ "$PEDALS_OK" -eq 1 ] && sudo udevadm control --reload-rules || PEDALS_OK=0
    if [ "$PEDALS_OK" -eq 1 ]; then
        sudo udevadm trigger --subsystem-match=input \
            || echo -e "${YELLOW}[!] Input trigger failed; replug the pedals to apply rules.${NC}" >&2
        sudo udevadm trigger --subsystem-match=misc \
            || echo -e "${YELLOW}[!] Misc trigger failed; a reboot may be needed to apply remaining rules.${NC}" >&2
        echo -e "${GREEN}[✓] Pedal configuration installed and uinput enabled.${NC}"
    else
        echo -e "${RED}[!] Pedal setup failed; see docs/PEDALS.md for manual steps.${NC}" >&2
    fi
fi

# 10. Check PATH
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
    echo -e "\n${YELLOW}[NOTE] '$BIN_DIR' is not in your current PATH.${NC}"
    echo "To run 'fanalinux' directly from the terminal, add this to your ~/.bashrc or ~/.zshrc:"
    echo -e "  ${BOLD}export PATH=\"\$HOME/.local/bin:\$PATH\"${NC}"
fi

echo -e "\n${BOLD}${GREEN}====================================================${NC}"
echo -e "${BOLD}${GREEN}   FanaLinux has been successfully installed!       ${NC}"
echo -e "${BOLD}${GREEN}====================================================${NC}"
echo -e "Launch it anytime by searching ${BOLD}'FanaLinux'${NC} in your Application Menu"
echo -e "or by running ${BOLD}'fanalinux'${NC} in your terminal.\n"
