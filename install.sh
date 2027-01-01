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
  # The list of what the TV needs is MANIFEST in tvapp/deps.py; it prints the packages this PC lacks.
  SUDO=""; CAN_APT=true
  if [ "$EUID" -ne 0 ]; then SUDO="sudo"; fi
  MISSING_PKGS=()
  if [ -x /usr/bin/python3 ]; then
    # Package names have no spaces: one array item per word.
    # shellcheck disable=SC2207
    MISSING_PKGS=($(/usr/bin/python3 "$APP_DIR/deps.py" --apt))
  else
    MISSING_PKGS=(python3)
  fi
  if [ ${#MISSING_PKGS[@]} -gt 0 ]; then
    if [ "$EUID" -ne 0 ] && ! sudo -n true 2>/dev/null; then
      if [ -t 0 ]; then
        printf "Nexus TV needs your password to install: %s\n" "${MISSING_PKGS[*]}"
        sudo -v || CAN_APT=false
      else
        CAN_APT=false
      fi
    fi
    if [ "$CAN_APT" = true ]; then
      $SUDO apt-get update || printf "${YELLOW}apt-get update failed; using the package lists already here.${NC}\n"
      [ -x /usr/bin/python3 ] || $SUDO apt-get install -y python3
      # Now that the lists are current: leave out optional packages this release doesn't have.
      # shellcheck disable=SC2207
      MISSING_PKGS=($(/usr/bin/python3 "$APP_DIR/deps.py" --apt --available))
      if [ ${#MISSING_PKGS[@]} -gt 0 ]; then
        printf "Installing missing packages: %s\n" "${MISSING_PKGS[*]}"
        $SUDO apt-get install -y "${MISSING_PKGS[@]}"
      fi
    else
      printf "${YELLOW}sudo needs a password; skipped these packages: %s${NC}\n" "${MISSING_PKGS[*]}"
    fi
  else
    printf "${GREEN}✓ All system packages are already installed.${NC}\n"
  fi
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

if [ "$SKIP_ENGINE" = true ]; then
  printf "${YELLOW}Skipping streaming engine (--skip-engine).${NC}\n"
else
  bash "$ROOT_DIR/scripts/install-engine.sh" ${ENGINE_URL:+"$ENGINE_URL"}
fi

# Everything else that needs no password: fonts, Node.js, yt-dlp, the music receiver, Streamlink, and a browser for
# the party games if there is none (a big download the first time). The TV repeats this check by itself after updates.
SKIPS=""
if [ "$SKIP_APPS" = true ]; then SKIPS="vacuumtube"; fi
if [ "$SKIP_ENGINE" = true ]; then SKIPS="$SKIPS,engine"; fi
printf "\n${BLUE}Checking the other programs the TV needs...${NC}\n"
/usr/bin/python3 "$APP_DIR/deps.py" --run --retry --skips "$SKIPS" \
  || printf "${YELLOW}The check failed; the TV tries again by itself.${NC}\n"
mkdir -p "$HOME/.local/bin" && ln -sf "$ROOT_DIR/scripts/pair-code.sh" "$HOME/.local/bin/nexus-tv-pair"
ln -sf "$ROOT_DIR/scripts/cast.sh" "$HOME/.local/bin/nexus-tv-cast"
# 3. Sudo Privileges for TV Power Off / Desktop Session Restart
printf "\n${BLUE}${BOLD}[3/4] Configuring maintenance privileges...${NC}\n"
# One password, once: without it the TV can't power off from the remote, and an active firewall (ufw on
# Zorin/Ubuntu) keeps phones away: "Nexus Music" is then missing from the YouTube cast menu, because the phone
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
  printf "the firewall (the remote, and \"Nexus Music\" in the YouTube cast menu).\n"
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
printf "     - ${BOLD}Music casting:${NC} cast from the YouTube Music app to \"Nexus Music\" (sound only, Premium not needed)\n"
printf "     - ${BOLD}Movies & series:${NC} built-in catalog (Cinemeta/Torrentio add-ons) played with mpv\n"
if [ -n "${ENGINE_URL:-}" ]; then
    printf "     - ${BOLD}Engine:${NC} existing Stremio server at %s\n" "$ENGINE_URL"
else
    printf "     - ${BOLD}Engine:${NC} imactv-engine.service (stremio-service) on 127.0.0.1:11470\n"
fi
printf "     Add-ons are configurable in ~/.local/share/imactv/media.json\n\n"
