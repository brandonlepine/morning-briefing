#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$ROOT_DIR/.venv"
INSTALL_LAUNCHD=false

usage() {
  cat <<'EOF'
Usage: ./install.sh [--install-launchd]

Options:
  --install-launchd  Install/load launchd agent on macOS
  -h, --help         Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install-launchd)
      INSTALL_LAUNCHD=true
      shift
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
done

echo "==> Project directory: $ROOT_DIR"

if [[ ! -d "$VENV_DIR" ]]; then
  echo "==> Creating virtual environment"
  python3 -m venv "$VENV_DIR"
else
  echo "==> Virtual environment already exists"
fi

echo "==> Installing Python dependencies"
"$VENV_DIR/bin/pip" install -r "$ROOT_DIR/requirements.txt"

if [[ ! -f "$ROOT_DIR/.env" ]]; then
  echo "==> Creating .env from template"
  cp "$ROOT_DIR/.env.example" "$ROOT_DIR/.env"
else
  echo "==> .env already exists (leaving unchanged)"
fi

if [[ ! -f "$ROOT_DIR/config.yaml" ]]; then
  echo "==> Creating config.yaml from template"
  cp "$ROOT_DIR/config.example.yaml" "$ROOT_DIR/config.yaml"
else
  echo "==> config.yaml already exists (leaving unchanged)"
fi

echo "==> Ensuring local directories exist"
mkdir -p "$ROOT_DIR/secrets" "$ROOT_DIR/logs" "$ROOT_DIR/state"

if $INSTALL_LAUNCHD; then
  if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "Skipping launchd install: not macOS"
  else
    PLIST_SRC="$ROOT_DIR/com.example.morning-briefing.plist"
    PLIST_DEST="$HOME/Library/LaunchAgents/com.example.morning-briefing.plist"
    LABEL="com.example.morning-briefing"

    if [[ ! -f "$PLIST_SRC" ]]; then
      echo "Launchd template not found: $PLIST_SRC" >&2
      exit 1
    fi

    echo "==> Installing launchd agent"
    cp "$PLIST_SRC" "$PLIST_DEST"

    # If repo path is non-default, set it explicitly.
    DEFAULT_DIR="$HOME/Repositories/local/morning-briefing"
    if [[ "$ROOT_DIR" != "$DEFAULT_DIR" ]]; then
      launchctl setenv MORNING_BRIEFING_DIR "$ROOT_DIR"
      echo "==> Set MORNING_BRIEFING_DIR=$ROOT_DIR"
    fi

    launchctl unload "$PLIST_DEST" 2>/dev/null || true
    launchctl load "$PLIST_DEST"
    echo "==> launchd agent loaded: $LABEL"
  fi
fi

cat <<'EOF'

Install complete.

Next steps:
1) Fill in .env with SLACK_USER_TOKEN, OPENAI_API_KEY, TODOIST_API_TOKEN
2) Edit config.yaml (user context, timezone, triage/task settings)
3) Add Google OAuth credentials file at secrets/credentials.json
4) Test with:
   .venv/bin/python briefing.py --dry-run

Optional launchd test (if installed):
   launchctl start com.example.morning-briefing
   tail -f logs/run.log
EOF
