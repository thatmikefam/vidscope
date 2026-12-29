#!/usr/bin/env bash
# vidscope installer (macOS, Apple Silicon or Intel). Safe to re-run: it upgrades in place.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/.vidscope"
BIN="$HOME/.local/bin"

say() { printf "\033[1m==> %s\033[0m\n" "$1"; }
warn() { printf "\033[33m !! %s\033[0m\n" "$1"; }

command -v brew >/dev/null || { echo "Homebrew not found. Install it from https://brew.sh first."; exit 1; }

say "system tools (ffmpeg for video, deno so yt-dlp can get past YouTube's JS checks)"
for pkg in ffmpeg deno; do
  if command -v "$pkg" >/dev/null; then echo "   $pkg ok"; else brew install "$pkg"; fi
done

say "python"
PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)'; then PY="$(command -v "$c")"; break; fi
done
if [ -z "$PY" ]; then brew install python@3.12; PY="$(brew --prefix)/bin/python3.12"; fi
echo "   using $PY ($("$PY" --version))"

say "virtualenv at $APP/venv"
mkdir -p "$APP" "$BIN"
[ -x "$APP/venv/bin/python" ] || "$PY" -m venv "$APP/venv"
"$APP/venv/bin/pip" install -q -U pip
"$APP/venv/bin/pip" install -q -U "yt-dlp[default,curl-cffi]" || "$APP/venv/bin/pip" install -q -U "yt-dlp[default]"
"$APP/venv/bin/pip" install -q -U pillow   # near-duplicate frame removal (saves usage)

if [ "$(uname -m)" = "arm64" ]; then
  say "mlx-whisper (local transcription on the Apple Silicon GPU, free)"
  "$APP/venv/bin/pip" install -q -U mlx-whisper
else
  say "faster-whisper (local transcription, free)"
  "$APP/venv/bin/pip" install -q -U faster-whisper
fi

say "installing vidscope"
cp "$HERE/vidscope.py" "$APP/vidscope.py"
cat > "$BIN/vidscope" <<EOF
#!/usr/bin/env bash
exec "$APP/venv/bin/python" "$APP/vidscope.py" "\$@"
EOF
chmod +x "$BIN/vidscope"

# Claude Code slash command: /vidscope <url> inside any Claude Code session
if [ -d "$HOME/.claude" ]; then
  mkdir -p "$HOME/.claude/commands"
  cp "$HERE/vidscope-command.md" "$HOME/.claude/commands/vidscope.md"
  echo "   added /vidscope slash command to Claude Code"
fi

case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "export PATH=\"$BIN:\$PATH\"" >> "$HOME/.zshrc"
     warn "added $BIN to PATH in ~/.zshrc. Open a new terminal tab (or: source ~/.zshrc)";;
esac

command -v claude >/dev/null || warn "claude CLI not on PATH. The AI teardown step needs Claude Code; --no-ai still works."

if [ "$(uname)" = "Darwin" ]; then
  say "desktop app (~/Applications/vidscope.app)"
  bash "$HERE/app/install-app.sh" || warn "desktop app build failed; the vidscope command still works"
fi

say "done"
echo "   try:  vidscope \"https://www.youtube.com/shorts/<id>\""
echo "   first run downloads the Whisper model once (about 1.6 GB)."
