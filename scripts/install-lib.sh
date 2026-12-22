# shellcheck shell=bash
# Shared by the install-*.sh scripts: checked downloads, and swapping a finished folder in.

# github_asset OWNER/REPO NAME_REGEX DEST: the file with that name from the repository's latest release, checked
# against the SHA-256 GitHub publishes for it. Fails, leaving nothing at DEST, when it can't be fetched or checked.
github_asset() {
  local url sum
  read -r url sum < <(curl -fsSL --retry 2 --connect-timeout 20 --max-time 60 "https://api.github.com/repos/$1/releases/latest" \
    | /usr/bin/python3 -I -c '
import json, re, sys
repo, name = sys.argv[1:]
for a in json.load(sys.stdin).get("assets", []):
    url, digest = a.get("browser_download_url", ""), a.get("digest") or ""
    if (re.fullmatch(name, a.get("name", "")) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            and url.startswith("https://github.com/%s/releases/download/" % repo) and not re.search(r"\s", url)):
        print(url, digest[7:])
        break
' "$1" "$2" 2>/dev/null) || return 1
  [ -n "$sum" ] || return 1
  if curl -fsSL --retry 2 --connect-timeout 20 --max-time 3600 -o "$3" "$url" \
     && printf '%s  %s\n' "$sum" "$3" | sha256sum -c --status; then
    return 0
  fi
  rm -f "$3"
  return 1
}

# swap_dir NEW DEST [OLD]: put the finished folder NEW in DEST's place. The previous one waits at OLD (default DEST.old)
# until that worked; `_staging` in tvapp/deps.py puts it back if the power went in between.
swap_dir() {
  local new="$1" dest="$2" old="${3:-$2.old}"
  mkdir -p "$(dirname "$dest")"
  rm -rf "$old"
  if [ -e "$dest" ]; then mv "$dest" "$old" || return 1; fi
  if mv "$new" "$dest"; then
    rm -rf "$old"
    return 0
  fi
  rm -rf "$dest"
  if [ -e "$old" ]; then mv "$old" "$dest"; fi
  return 1
}
