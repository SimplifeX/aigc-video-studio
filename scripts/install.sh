#!/usr/bin/env sh
set -eu

REPO_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
MODE="skills"
TARGET_DIR=""

usage() {
  cat <<'EOF'
Usage: sh ./scripts/install.sh [--skills | --plugin] [--target <dir>]

Options:
  --skills          Install all 3 skills as standalone skill directories (default: ~/.gemini/config/skills)
  --plugin          Install as an Antigravity Plugin bundle (default: ~/.gemini/config/plugins/aigc-video-studio)
  --target <dir>    Override destination directory (e.g. ~/.workbuddy/skills)
  -h, --help        Show this help
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --skills) MODE="skills" ;;
    --plugin) MODE="plugin" ;;
    --target)
      shift
      TARGET_DIR="${1:-}"
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 1
      ;;
  esac
  shift
done

if [ "$MODE" = "plugin" ]; then
  DEST="${TARGET_DIR:-$HOME/.gemini/config/plugins/aigc-video-studio}"
  mkdir -p "$DEST"
  cp "$REPO_DIR/plugin.json" "$DEST/plugin.json"
  rm -rf "$DEST/skills"
  cp -R "$REPO_DIR/skills" "$DEST/skills"
  echo "[OK] Installed Antigravity plugin -> $DEST"
  for s in short-drama-autopipeline ai-mv-film-studio code-mv-studio; do
    if [ -d "$HOME/.gemini/config/skills/$s" ]; then
      echo "[WARN] Duplicate standalone skill exists at ~/.gemini/config/skills/$s (remove to avoid double discovery)"
    fi
  done
else
  DEST="${TARGET_DIR:-$HOME/.gemini/config/skills}"
  mkdir -p "$DEST"
  for s in short-drama-autopipeline ai-mv-film-studio code-mv-studio; do
    rm -rf "$DEST/$s"
    cp -R "$REPO_DIR/skills/$s" "$DEST/$s"
    echo "[OK] Synced skill -> $DEST/$s"
  done
fi
