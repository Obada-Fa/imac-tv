#!/usr/bin/env bash
# The Inter font for this user, from its official release, where the distro's fonts-inter isn't installed.
# Pinned: this release is older than the checksums GitHub publishes.
set -uo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/install-lib.sh"
URL=https://github.com/rsms/inter/releases/download/v4.1/Inter-4.1.zip
SUM=9883fdd4a49d4fb66bd8177ba6625ef9a64aa45899767dde3d36aa425756b11e
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
if curl -fsSL --retry 2 --connect-timeout 20 --max-time 1200 -o "$TMP/inter.zip" "$URL" \
   && printf '%s  %s\n' "$SUM" "$TMP/inter.zip" | sha256sum -c --status && mkdir "$TMP/Inter" \
   && unzip -qo "$TMP/inter.zip" 'Inter*.ttf' -d "$TMP/Inter"; then
  swap_dir "$TMP/Inter" "$HOME/.local/share/fonts/Inter" && fc-cache -f "$HOME/.local/share/fonts/Inter"
else
  printf 'Inter font not installed; TV Home uses the system fonts.\n'
  exit 1
fi
