#!/bin/sh
set -eu

PROJECT_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$PROJECT_ROOT"

uv sync --group build
cargo build --release --manifest-path rust/fastebook/Cargo.toml
uv run playwright install chromium
uv run python packaging/generate_icon.py
PLAYWRIGHT_ROOT=$(uv run python -c 'from pathlib import Path; import os; print(Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", Path.home() / "Library/Caches/ms-playwright")).expanduser())')
CHROMIUM_REVISION=$(uv run python -c 'import json, playwright; from pathlib import Path; p=Path(playwright.__file__).parent / "driver/package/browsers.json"; data=json.loads(p.read_text()); print(next(b["revision"] for b in data["browsers"] if b["name"] == "chromium"))')
CHROMIUM_DIR="$PLAYWRIGHT_ROOT/chromium-$CHROMIUM_REVISION"
if [ ! -d "$CHROMIUM_DIR" ]; then
    echo "Playwright Chromium $CHROMIUM_REVISION not found: $CHROMIUM_DIR" >&2
    exit 1
fi
uv run pyinstaller \
    --clean \
    --noconfirm \
    --windowed \
    --name RidiDecryptor \
    --icon packaging/RidiDecryptor.icns \
    --osx-bundle-identifier com.caties.rididecryptor \
    --add-binary rust/fastebook/target/release/fastebook:decryptor/bin \
    --collect-all playwright \
    --paths src \
    packaging/launcher.py

mkdir -p dist
rm -rf dist/RidiDecryptor.app/Contents/Resources/ms-playwright
mkdir -p dist/RidiDecryptor.app/Contents/Resources/ms-playwright
ditto "$CHROMIUM_DIR" "dist/RidiDecryptor.app/Contents/Resources/ms-playwright/chromium-$CHROMIUM_REVISION"
codesign --force --sign - dist/RidiDecryptor.app
rm -rf dist/RidiDecryptor
rm -f dist/RidiDecryptor-macos-arm64.zip
