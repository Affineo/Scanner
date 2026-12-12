#!/bin/bash
# Builds "Newsletter Reader.app" (no terminal window) and installs it in Applications.
#   bash packaging/build_mac.sh [path/to/old/pipeline]
# With the old pipeline folder, its stories, picks, grades and API key are copied into the app.
set -euo pipefail
cd "$(dirname "$0")/.."
APP="Newsletter Reader"

PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then PY="$c"; break; fi
done
[ -n "$PY" ] || { echo "Needs Python 3.10 or newer (python.org/downloads)."; exit 1; }
echo "Using $($PY --version)"

rm -rf .build-venv build dist
"$PY" -m venv .build-venv
.build-venv/bin/pip install -q --disable-pip-version-check -r requirements.txt -r packaging/requirements-app.txt

.build-venv/bin/pyinstaller --noconfirm --clean --windowed \
  --name "$APP" \
  --icon packaging/icon.png \
  --osx-bundle-identifier local.newsletter-reader \
  --add-data "nl/static:nl/static" \
  --add-data "nl/defaults:nl/defaults" \
  --collect-data certifi \
  run_app.py

# Info.plist: allow the app's own local server (http://127.0.0.1) in its window.
PL="dist/$APP.app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :NSAppTransportSecurity dict" "$PL" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSAppTransportSecurity:NSAllowsLocalNetworking bool true" "$PL" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string 1.0" "$PL" 2>/dev/null || true
codesign --force --deep --sign - "dist/$APP.app"   # ad-hoc signature, required on Apple Silicon

DEST=/Applications
[ -w "$DEST" ] || DEST="$HOME/Applications"
mkdir -p "$DEST"
rm -rf "$DEST/$APP.app"
ditto "dist/$APP.app" "$DEST/$APP.app"
echo "Installed: $DEST/$APP.app"

if [ "${1:-}" != "" ]; then
  .build-venv/bin/python packaging/migrate_old_data.py "$1"
fi
