#!/bin/bash
# ============================================================================
# WoW Raid Recorder — build the Linux AppImage
# Runs `npm run build` (Tailwind CSS + PyInstaller + electron-builder) after
# making sure the build tools are in place. Output: dist/*.AppImage
# ============================================================================

set -euo pipefail

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
cd "$SCRIPT_DIR"

VENV_PYTHON="venv/bin/python"

fail() {
    echo "ERROR: $1" >&2
    exit 1
}

command -v npm &> /dev/null || fail "npm not found. Install Node.js first."

[ -x "$VENV_PYTHON" ] || fail "No Python venv at ./venv. Create it with:
    python3 -m venv venv && venv/bin/pip install -r requirements.txt"

# First-time setup steps from the README, done only when missing.
if [ ! -x venv/bin/pyinstaller ]; then
    echo "==> Installing PyInstaller into the venv"
    "$VENV_PYTHON" -m pip install pyinstaller
fi

if [ ! -d node_modules ]; then
    echo "==> Installing Node dependencies"
    npm install
fi

echo "==> Building (CSS, backend, AppImage)"
npm run build

echo
echo "Done:"
ls -1 dist/*.AppImage
