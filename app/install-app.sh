#!/bin/bash
# Builds the Dock app, ~/Applications/vidscope.app, with macOS's own tools only
# (osacompile, swift, sips, iconutil, PlistBuddy, codesign). Nothing is downloaded.
# Opening it runs app/launch.sh (start the local server, open the window); clicking
# it in the Dock again opens another window; quitting it stops the server (asking
# first if an analysis is running). Run again after moving this folder.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
NAME="vidscope"
DEST_DIR="$HOME/Applications"
DEST="$DEST_DIR/$NAME.app"
BUILD="$HOME/.vidscope/app/build"
PY="$HOME/.vidscope/venv/bin/python"
[ -x "$PY" ] || { echo "run ./install.sh first (no ~/.vidscope/venv)"; exit 1; }

# The PATH the server runs with (a Dock app gets only the system's).
dirs=()
for bin in ffmpeg ffprobe claude deno node curl; do
  p="$(command -v "$bin" || true)"
  if [ -z "$p" ]; then
    case "$bin" in claude|ffmpeg|ffprobe) echo "can't find $bin on your PATH. Run this from the Terminal where vidscope works."; exit 1;; esac
    continue
  fi
  dirs+=("$(dirname "$p")")
done
dirs+=("$HOME/.local/bin" /usr/bin /bin /usr/sbin /sbin)
TOOLPATH="$(printf '%s\n' "${dirs[@]}" | awk '!seen[$0]++' | paste -sd: -)"

rm -rf "$BUILD"; mkdir -p "$BUILD"
cat > "$BUILD/vidscope.applescript" <<APPLESCRIPT
-- vidscope: opens the video analyzer. Built by app/install-app.sh; it only calls app/launch.sh.
property launcher : "$HERE/launch.sh"
property toolPath : "$TOOLPATH"
property misses : 0

on launcherCmd(action)
	return "PATH=" & quoted form of toolPath & " /bin/bash " & quoted form of launcher & " " & action
end launcherCmd

on openApp()
	try
		do shell script launcherCmd("open")
	on error msg
		display dialog "vidscope couldn't start: " & msg buttons {"OK"} default button "OK" with icon caution
		quit
	end try
end openApp

on run
	openApp()
end run

on reopen
	openApp()
end reopen

on idle
	try
		do shell script launcherCmd("alive")
		set misses to 0
	on error
		set misses to misses + 1
		if misses is greater than 1 then quit
	end try
	return 20
end idle

on quit
	set busy to ""
	try
		set busy to do shell script launcherCmd("busy")
	end try
	if busy is not "" then
		set choice to button returned of (display dialog "An analysis is running. Quitting stops it; you can run it again later." buttons {"Keep running", "Quit"} default button "Keep running" with icon caution)
		if choice is "Keep running" then return
	end if
	try
		do shell script launcherCmd("stop")
	end try
	continue quit
end quit
APPLESCRIPT

echo "building $NAME.app"
APP="$BUILD/$NAME.app"
osacompile -s -o "$APP" "$BUILD/vidscope.applescript"

echo "drawing the icon"
swift "$HERE/icon.swift" "$BUILD/icon-1024.png" 1024
ICONSET="$BUILD/icon.iconset"; mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$BUILD/icon-1024.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) "$BUILD/icon-1024.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
RES="$APP/Contents/Resources"
iconutil -c icns "$ICONSET" -o "$RES/applet.icns"
rm -f "$RES/Assets.car"
PLIST="$APP/Contents/Info.plist"
pb() { /usr/libexec/PlistBuddy -c "$1" "$PLIST" 2>/dev/null || true; }
pb "Delete :CFBundleIconName"
for kv in "CFBundleIconFile applet" "CFBundleIdentifier com.thatmikefam.vidscope" "CFBundleName $NAME" "CFBundleDisplayName $NAME"; do
  k="${kv%% *}"; v="${kv#* }"
  pb "Delete :$k"; /usr/libexec/PlistBuddy -c "Add :$k string $v" "$PLIST"
done
codesign --force --deep --sign - "$APP"

mkdir -p "$DEST_DIR"
# stop a running copy before replacing it
PATH="$TOOLPATH" /bin/bash "$HERE/launch.sh" stop || true
rm -rf "$DEST"
mv "$APP" "$DEST"
touch "$DEST"
LSREG=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
[ -x "$LSREG" ] && "$LSREG" -f "$DEST"
codesign --verify --deep "$DEST"

cat <<MSG

installed: $DEST
  server PATH: $TOOLPATH
  window: $([ -d "/Applications/Google Chrome.app" ] && echo "a Google Chrome app window (no tabs or address bar)" || echo "your default browser")

To put it in the Dock: open ~/Applications (run: open ~/Applications) and drag
"vidscope" onto the Dock. Quit it from the Dock (right-click, Quit) to stop the server.
MSG
