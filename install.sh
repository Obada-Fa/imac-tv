#!/usr/bin/env bash
# ==============================================================================
# Nexus TV / Zorin TV - Complete Automated Installer
# Sets up TV Home, Mobile Web Remote, System Service, VacuumTube, mpv & streaming engine
# ==============================================================================
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$ROOT_DIR/tvapp"

BOLD='\033[1m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
RED='\033[0;31m'
NC='\033[0m'

APP_MODE="flatpak"
SKIP_APPS=false
SKIP_ENGINE=false
SKIP_PRIVILEGES=false
SKIP_APT=false

usage() {
  cat <<EOF
Usage: ./install.sh [OPTIONS]

Options:
  --flatpak-apps       Install VacuumTube via Flatpak (Default, recommended on Zorin OS)
  --deb-apps           Install VacuumTube via official .deb packages
  --build-vacuumtube   Build VacuumTube from source (requires node/npm)
  --skip-apt           Skip installing system apt packages
  --skip-apps          Skip installing apps (use if already installed)
  --skip-engine        Skip the stremio-service streaming engine
  --engine-url URL     Use an existing Stremio server (e.g. http://192.168.1.50:11470)
                       instead of installing one on this machine
  --skip-privileges    Skip configuring sudoers rule for poweroff/desktop restart
  -h, --help           Show this help message
EOF
  exit 0
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --flatpak-apps)
      APP_MODE="flatpak"
      shift
      ;;
    --deb-apps)
      APP_MODE="deb"
      shift
      ;;
    --build-vacuumtube)
      APP_MODE="build"
      shift
      ;;
    --skip-apt)
      SKIP_APT=true
      shift
      ;;
    --skip-apps)
      SKIP_APPS=true
      shift
      ;;
    --skip-engine)
      SKIP_ENGINE=true
      shift
      ;;
    --engine-url)
      [ $# -ge 2 ] || { printf "${RED}--engine-url needs a URL${NC}\n"; usage; }
      ENGINE_URL="$2"
      shift 2
      ;;
    --skip-privileges)
      SKIP_PRIVILEGES=true
      shift
      ;;
    -h|--help)
      usage
      ;;
    *)
      printf "${RED}Unknown option: %s${NC}\n" "$1"
      usage
      ;;
  esac
done

printf "${CYAN}${BOLD}"
cat << "BANNER"
  ___ __  __            _____ _   _ 
 |_ _|  \/  | __ _  ___|_   _| | | |
  | || |\/| |/ _` |/ __| | | | | | |
  | || |  | | (_| | (__  | | | |_| |
 |___|_|  |_|\__,_|\___| |_|  \___/ 
      Turn your PC / iMac into a Smart TV
BANNER
printf "${NC}\n"

# 1. System APT Dependencies
printf "${BLUE}${BOLD}[1/4] Installing system dependencies via apt...${NC}\n"
if [ "$SKIP_APT" = true ]; then
  printf "${YELLOW}Skipping system apt dependencies (--skip-apt).${NC}\n"
else
  APT_PKGS=(
    python3
    git
    libnotify-bin
    python3-gi
    gir1.2-gtk-3.0
    gir1.2-gdkpixbuf-2.0
    python3-qrcode
    python3-pil
    wmctrl
    xdotool
    x11-utils
    libx11-6
    libxtst6
    pulseaudio-utils
    curl
    flatpak
    unzip
    mpv
    ffmpeg
    libheif-examples
    libheif-plugin-libde265
    uxplay
    avahi-daemon
    gstreamer1.0-tools
    gir1.2-gstreamer-1.0
    gstreamer1.0-plugins-base
    gstreamer1.0-plugins-good
    gstreamer1.0-plugins-bad
    gstreamer1.0-libav
    fonts-noto-core
    fonts-noto-ui-core
    fonts-inter
    streamlink
  )
  # Optional packages: install when the distro has them, otherwise carry on.
  OPTIONAL_PKGS=(uxplay libheif-examples libheif-plugin-libde265 fonts-noto-core fonts-noto-ui-core fonts-inter streamlink)
  REQUIRED_PKGS=()
  for pkg in "${APT_PKGS[@]}"; do
    if [[ " ${OPTIONAL_PKGS[*]} " == *" $pkg "* ]]; then
      apt-cache show "$pkg" &>/dev/null || continue
    fi
    REQUIRED_PKGS+=("$pkg")
  done
  APT_PKGS=("${REQUIRED_PKGS[@]}")

  MISSING_PKGS=()
  for pkg in "${APT_PKGS[@]}"; do
    if ! dpkg -s "$pkg" &>/dev/null; then
      MISSING_PKGS+=("$pkg")
    fi
  done

  if [ ${#MISSING_PKGS[@]} -gt 0 ]; then
    printf "Installing missing packages: %s\n" "${MISSING_PKGS[*]}"
    if [ "$EUID" -ne 0 ]; then
      if sudo -n true 2>/dev/null; then
        sudo apt-get update && sudo apt-get install -y "${MISSING_PKGS[@]}"
      else
        printf "${YELLOW}sudo requires a password; skipping apt package installation.${NC}\n"
      fi
    else
      apt-get update && apt-get install -y "${MISSING_PKGS[@]}"
    fi
  else
    printf "${GREEN}✓ All system packages are already installed.${NC}\n"
  fi
fi

# Twitch (ad-free) needs a recent streamlink: Twitch changes its ad handling often and older distro
# packages stop filtering ads. Use pip --user when apt's is missing or older than 6.
streamlink_major() {
  local bin
  bin="$(command -v streamlink || true)"
  [ -n "$bin" ] || bin="$HOME/.local/bin/streamlink"
  [ -x "$bin" ] || { echo 0; return; }
  "$bin" --version 2>/dev/null | sed -n 's/^streamlink *\([0-9]*\).*/\1/p' | head -1
}
if [ "$(streamlink_major)" -lt 6 ] 2>/dev/null || [ -z "$(streamlink_major)" ]; then
  printf "Installing a current streamlink for Twitch via pip...\n"
  python3 -m pip install --user --upgrade streamlink 2>/dev/null \
    || python3 -m pip install --user --upgrade --break-system-packages streamlink 2>/dev/null \
    || true
fi
# No pip (Zorin and Ubuntu ship without it) and no sudo for apt: use streamlink's official AppImage instead.
# It is extracted rather than run directly, so it doesn't need FUSE.
if [ "$(streamlink_major)" -lt 6 ] 2>/dev/null || [ -z "$(streamlink_major)" ]; then
  printf "Installing streamlink for Twitch from its AppImage...\n"
  SL_DIR="$HOME/.local/share/imactv/streamlink"
  SL_URL="$(curl -fsSL --max-time 20 https://api.github.com/repos/streamlink/streamlink-appimage/releases/latest 2>/dev/null \
    | grep -o '"browser_download_url": *"[^"]*/streamlink-[^"+]*x86_64\.AppImage"' | sed 's/.*"\(https[^"]*\)"/\1/' | head -1)"
  SL_TMP="$(mktemp -d)"
  if [ "$(uname -m)" = x86_64 ] && [ -n "$SL_URL" ] && curl -fsSL --max-time 300 -o "$SL_TMP/streamlink.AppImage" "$SL_URL" \
     && chmod +x "$SL_TMP/streamlink.AppImage" && (cd "$SL_TMP" && ./streamlink.AppImage --appimage-extract >/dev/null); then
    rm -rf "$SL_DIR" && mkdir -p "$(dirname "$SL_DIR")" "$HOME/.local/bin" && mv "$SL_TMP/squashfs-root" "$SL_DIR"
    ln -sf "$SL_DIR/AppRun" "$HOME/.local/bin/streamlink"
  fi
  rm -rf "$SL_TMP"
  [ -n "$(streamlink_major)" ] && [ "$(streamlink_major)" -ge 6 ] 2>/dev/null \
    && printf "${GREEN}✓ streamlink $(streamlink_major) installed.${NC}\n" \
    || printf "${YELLOW}Could not install streamlink; Twitch won't play. Try: sudo apt install streamlink${NC}\n"
fi

# 2. TV Applications (VacuumTube) and streaming engine
printf "\n${BLUE}${BOLD}[2/4] Setting up VacuumTube and the streaming engine...${NC}\n"
if [ "$SKIP_APPS" = true ]; then
  printf "${YELLOW}Skipping apps installation as requested (--skip-apps).${NC}\n"
elif [ "$APP_MODE" = "build" ]; then
  printf "Building VacuumTube from source...\n"
  bash "$ROOT_DIR/scripts/build-vacuumtube.sh"
elif [ "$APP_MODE" = "deb" ]; then
  bash "$ROOT_DIR/scripts/install-deb-apps.sh"
else
  bash "$ROOT_DIR/scripts/install-apps.sh"
fi

# Inter font fallback when fonts-inter is not packaged
if ! fc-list 2>/dev/null | grep -qi 'Inter'; then
  FONT_DIR="$HOME/.local/share/fonts/Inter"
  TMP_FONT="$(mktemp -d)"
  URL="$(curl -fsSL https://api.github.com/repos/rsms/inter/releases/latest \
    | grep -o 'https://[^"]*Inter-[0-9.]*\.zip' | head -1 || true)"
  if [ -n "$URL" ] && curl -fsSL "$URL" -o "$TMP_FONT/inter.zip" && command -v unzip &>/dev/null; then
    mkdir -p "$FONT_DIR"
    unzip -qo "$TMP_FONT/inter.zip" 'extras/ttf/*.ttf' 'Inter*.ttf' -d "$FONT_DIR" 2>/dev/null || true
    fc-cache -f "$FONT_DIR" || true
  else
    printf "${YELLOW}Inter font not installed; TV Home will fall back to system fonts.${NC}\n"
  fi
  rm -rf "$TMP_FONT"
fi

if [ "$SKIP_ENGINE" = true ]; then
  printf "${YELLOW}Skipping streaming engine (--skip-engine).${NC}\n"
else
  bash "$ROOT_DIR/scripts/install-engine.sh" ${ENGINE_URL:+"$ENGINE_URL"}
fi

# Music casting: "Nexus TV" in the YouTube Music cast menu, sound only (Node.js, yt-dlp, receiver packages)
bash "$ROOT_DIR/scripts/install-music-cast.sh" || printf "${YELLOW}Music casting setup failed; the TV works without it.${NC}\n"
# Tower Tumble kit: plain JS with no npm install; only verify Node meets minNode when a kit is present.
if [ -f "$APP_DIR/games/tower-tumble/kit.json" ]; then
  TT_ERR="$(mktemp "${TMPDIR:-/tmp}/imactv-tt-check.XXXXXX")"
  if ! python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import tower_tumble; k = tower_tumble.load_kit(); tower_tumble.pick_node(k["min_node_tuple"])' "$APP_DIR" 2>"$TT_ERR"; then
    printf "${YELLOW}Warning: Tower Tumble kit is present, but its Node.js requirement is not met:${NC}\n"
    sed 's/^/  /' "$TT_ERR" || true
  fi
  rm -f "$TT_ERR"
fi
mkdir -p "$HOME/.local/bin" && ln -sf "$ROOT_DIR/scripts/pair-code.sh" "$HOME/.local/bin/nexus-tv-pair"
ln -sf "$ROOT_DIR/scripts/cast.sh" "$HOME/.local/bin/nexus-tv-cast"
# 3. Sudo Privileges for TV Power Off / Desktop Session Restart
printf "\n${BLUE}${BOLD}[3/4] Configuring maintenance privileges...${NC}\n"
# One password, once: without it the TV can't power off from the remote, and an active firewall (ufw on
# Zorin/Ubuntu) keeps phones away: "Nexus TV" is then missing from the YouTube cast menu, because the phone
# hears the TV but can't open its page on TCP 8766.
PRIV_SETUP="$APP_DIR/deploy/setup-privileges.sh"
priv_current() {
  { [ -f /etc/sudoers.d/imactv-tv ] || [ -f /etc/sudoers.d/zz-tvremote-power ]; } &&
    cmp -s "$APP_DIR/deploy/imactv-firewall" /usr/local/sbin/imactv-firewall
}
firewall_hint() {
  if command -v ufw >/dev/null && grep -qs '^ENABLED=yes' /etc/ufw/ufw.conf; then
    printf "${YELLOW}The firewall (ufw) is on: phones can't reach the TV until you run:${NC}\n"
    printf "     ${CYAN}sudo bash %s${NC}\n" "$PRIV_SETUP"
  fi
}
if [ "$SKIP_PRIVILEGES" = true ]; then
  printf "${YELLOW}Skipping sudo privileges configuration (--skip-privileges).${NC}\n"
  firewall_hint
elif priv_current; then
  printf "${GREEN}✓ Maintenance privileges already configured in /etc/sudoers.d/${NC}\n"
  case "$(sudo -n /usr/local/sbin/imactv-firewall open 2>/dev/null)" in
    open) printf "${GREEN}✓ Firewall open for the phone remote and music casting${NC}\n" ;;
    closed) firewall_hint ;;
  esac
elif [ "$EUID" -eq 0 ]; then
  bash "$PRIV_SETUP"
elif sudo -n true 2>/dev/null; then
  sudo bash "$PRIV_SETUP"
elif [ -t 0 ]; then
  printf "Nexus TV needs your password once, to let the remote power off the TV and to let phones through\n"
  printf "the firewall (the remote, and \"Nexus TV\" in the YouTube cast menu).\n"
  sudo bash "$PRIV_SETUP" || { printf "${YELLOW}Skipped: no password given.${NC}\n"; firewall_hint; }
else
  printf "${YELLOW}sudo requires a password and this isn't a terminal; skipping sudo privileges setup.${NC}\n"
  firewall_hint
fi

# 4. Deploy Controller Service and Autostart
printf "\n${BLUE}${BOLD}[4/4] Deploying TV Controller and Autostart...${NC}\n"
TVAPP_DIR="$APP_DIR" bash "$APP_DIR/deploy/install.sh"

# Get Local IP
IP="$(hostname -I 2>/dev/null | awk '{print $1}' || echo "localhost")"

printf "\n${GREEN}${BOLD}==================================================================${NC}\n"
printf "${GREEN}${BOLD}           Nexus TV / Zorin TV Installation Complete!             ${NC}\n"
printf "${GREEN}${BOLD}==================================================================${NC}\n"
printf "\n"
printf "  ${BOLD}1. TV Home:${NC} Will start automatically on login. You can test it now by running:\n"
printf "     ${CYAN}python3 %s/home.py${NC}\n\n" "$APP_DIR"
printf "  ${BOLD}2. Phone Remote Control:${NC}\n"
printf "     Open your mobile browser on the same Wi-Fi network:\n"
printf "     ${CYAN}${BOLD}http://%s:8765${NC}\n\n" "$IP"
printf "  ${BOLD}3. Pairing:${NC}\n"
printf "     The TV Home screen displays a 6-digit code and a QR code.\n"
printf "     Scan the QR code or enter the code on your phone to connect!\n"
printf "     No camera, or connecting over Tailscale? Run ${CYAN}nexus-tv-pair${NC} for the code and addresses.\n\n"
printf "  ${BOLD}Installed:${NC}\n"
printf "     - ${BOLD}VacuumTube:${NC} YouTube Leanback TV interface with adblocker and remote/gamepad nav\n"
printf "     - ${BOLD}Music casting:${NC} cast from the YouTube Music app to \"Nexus TV\" (sound only, Premium not needed)\n"
printf "     - ${BOLD}Movies & series:${NC} built-in catalog (Cinemeta/Torrentio add-ons) played with mpv\n"
if [ -n "${ENGINE_URL:-}" ]; then
    printf "     - ${BOLD}Engine:${NC} existing Stremio server at %s\n" "$ENGINE_URL"
else
    printf "     - ${BOLD}Engine:${NC} imactv-engine.service (stremio-service) on 127.0.0.1:11470\n"
fi
printf "     Add-ons are configurable in ~/.local/share/imactv/media.json\n\n"
