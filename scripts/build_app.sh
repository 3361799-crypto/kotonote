#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="${KOTONOTE_BUILD_DIR:-$ROOT/build}"
APP_DIR="$BUILD_DIR/KotoNote.app"

# Replacing binaries that are in use can crash a class in progress
if pgrep -f "$APP_DIR/Contents/" >/dev/null || pgrep -f "$BUILD_DIR/kotonote-recorder" >/dev/null; then
  echo "KotoNote is running from $APP_DIR. Quit it before building." >&2
  exit 1
fi

mkdir -p "$BUILD_DIR"

echo "[1/6] Compiling native Swift audio recorder (kotonote-recorder)..."
swiftc -O "$ROOT/native/Recorder/main.swift" \
  -framework AVFoundation \
  -framework AppKit \
  -framework CoreAudio \
  -framework AudioToolbox \
  -o "$BUILD_DIR/kotonote-recorder"

echo "[2/6] Compiling native Swift Vision OCR helper (kotonote-ocr)..."
swiftc -O "$ROOT/native/OCR/main.swift" \
  -framework Foundation \
  -framework Vision \
  -o "$BUILD_DIR/kotonote-ocr"

echo "[3/6] Compiling native Swift QR generator (kotonote-qr)..."
swiftc -O "$ROOT/native/QR/main.swift" \
  -framework Foundation \
  -framework CoreImage \
  -framework ImageIO \
  -framework UniformTypeIdentifiers \
  -o "$BUILD_DIR/kotonote-qr"

echo "[4/6] Compiling native Swift Japanese Furigana helper (kotonote-furigana)..."
swiftc -O "$ROOT/native/Furigana/main.swift" \
  -framework Foundation \
  -o "$BUILD_DIR/kotonote-furigana"

echo "[5/6] Compiling native macOS App binary (KotoNote)..."
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Helpers" "$APP_DIR/Contents/Resources"
swiftc -O "$ROOT/native/App/main.swift" \
  -framework Cocoa \
  -framework WebKit \
  -framework AVFoundation \
  -framework Security \
  -framework UserNotifications \
  -o "$APP_DIR/Contents/MacOS/KotoNote"

echo "[6/6] Assembling KotoNote.app bundle..."
cp "$BUILD_DIR/kotonote-recorder" "$APP_DIR/Contents/Helpers/kotonote-recorder"
cp "$BUILD_DIR/kotonote-ocr" "$APP_DIR/Contents/Helpers/kotonote-ocr"
cp "$BUILD_DIR/kotonote-qr" "$APP_DIR/Contents/Helpers/kotonote-qr"
cp "$BUILD_DIR/kotonote-furigana" "$APP_DIR/Contents/Helpers/kotonote-furigana"
chmod +x "$APP_DIR/Contents/Helpers/kotonote-recorder" "$APP_DIR/Contents/Helpers/kotonote-ocr" "$APP_DIR/Contents/Helpers/kotonote-qr" "$APP_DIR/Contents/Helpers/kotonote-furigana" "$APP_DIR/Contents/MacOS/KotoNote"
cp "$ROOT/native/App/Info.plist" "$APP_DIR/Contents/Info.plist"

if [ -f "$BUILD_DIR/AppIcon.icns" ]; then
  cp "$BUILD_DIR/AppIcon.icns" "$APP_DIR/Contents/Resources/AppIcon.icns"
fi

# Embed project root path into Info.plist so KotoNote.app works even if moved to /Applications
/usr/libexec/PlistBuddy -c "Delete :KotoNoteRootPath" "$APP_DIR/Contents/Info.plist" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :KotoNoteRootPath string $ROOT" "$APP_DIR/Contents/Info.plist"

# Ad-hoc codesign so macOS Microphone TCC permission persists cleanly across launches
codesign --force --deep --sign - "$APP_DIR" 2>/dev/null || true

echo "✅ Built $APP_DIR successfully."
