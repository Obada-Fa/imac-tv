#!/usr/bin/env bash
# Streamlink 6+ for Twitch, for this user only. Twitch changes its ads often and older distro packages stop filtering
# them: pip gets the current one from PyPI (pip checks PyPI's hashes); PCs without pip (Zorin, Ubuntu) get streamlink's
# official AppImage, unpacked rather than run directly so it doesn't need FUSE.
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/install-lib.sh"

major() {
  local bin
  bin="$HOME/.local/bin/streamlink"        # the TV looks here first too (tvapp/twitch.py)
  [ -x "$bin" ] || bin="$(command -v streamlink || true)"
  [ -x "$bin" ] || { echo 0; return; }
  "$bin" --version 2>/dev/null | sed -n 's/^streamlink *\([0-9]*\).*/\1/p' | head -1
}
current() { [ "$(major)" -ge 6 ] 2>/dev/null; }

current && exit 0
printf 'Installing a current streamlink for Twitch...\n'
/usr/bin/python3 -m pip install --user --upgrade streamlink 2>/dev/null \
  || /usr/bin/python3 -m pip install --user --upgrade --break-system-packages streamlink 2>/dev/null \
  || true
if ! current && [ "$(uname -m)" = x86_64 ]; then
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  if github_asset streamlink/streamlink-appimage 'streamlink-[0-9].*x86_64\.AppImage' "$TMP/streamlink.AppImage" \
     && chmod +x "$TMP/streamlink.AppImage" && (cd "$TMP" && ./streamlink.AppImage --appimage-extract >/dev/null); then
    mkdir -p "$HOME/.local/bin"
    swap_dir "$TMP/squashfs-root" "$HOME/.local/share/imactv/streamlink" \
      && ln -sf "$HOME/.local/share/imactv/streamlink/AppRun" "$HOME/.local/bin/streamlink"
  fi
fi
if current; then
  printf '✓ streamlink %s installed.\n' "$(major)"
else
  printf "Could not install streamlink; Twitch won't play.\n"
  exit 1
fi
