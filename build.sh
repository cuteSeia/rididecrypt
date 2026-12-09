#!/bin/sh
set -eu

PROJECT_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$PROJECT_ROOT"

if [ "$(uname -s)" != "Linux" ]; then
    echo "build.sh must be run on Linux." >&2
    exit 1
fi

for tool in uv cargo; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "Required tool not found: $tool" >&2
        exit 1
    fi
done

if ! command -v nasm >/dev/null 2>&1; then
    echo "NASM is required to build the optimized JPEG converter; installing it..."
    if [ "$(id -u)" -eq 0 ]; then
        RUN_ROOT=""
    elif command -v sudo >/dev/null 2>&1; then
        RUN_ROOT="sudo"
    else
        echo "NASM is missing. Install it with your package manager, then rerun ./build.sh." >&2
        exit 1
    fi

    if command -v apt-get >/dev/null 2>&1; then
        $RUN_ROOT apt-get update
        $RUN_ROOT apt-get install -y nasm
    elif command -v dnf >/dev/null 2>&1; then
        $RUN_ROOT dnf install -y nasm
    elif command -v pacman >/dev/null 2>&1; then
        $RUN_ROOT pacman -S --needed --noconfirm nasm
    elif command -v zypper >/dev/null 2>&1; then
        $RUN_ROOT zypper --non-interactive install nasm
    else
        echo "Unsupported package manager. Install NASM, then rerun ./build.sh." >&2
        exit 1
    fi
fi

uv sync --group build
cargo build --release --manifest-path rust/fastebook/Cargo.toml
uv run playwright install --with-deps chromium

PLAYWRIGHT_ROOT=$(uv run python -c 'from pathlib import Path; import os; print(Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", Path.home() / ".cache/ms-playwright")).expanduser())')
CHROMIUM_REVISION=$(uv run python -c 'import json, playwright; from pathlib import Path; p=Path(playwright.__file__).parent / "driver/package/browsers.json"; data=json.loads(p.read_text()); print(next(b["revision"] for b in data["browsers"] if b["name"] == "chromium"))')
CHROMIUM_DIR="$PLAYWRIGHT_ROOT/chromium-$CHROMIUM_REVISION"
if [ ! -d "$CHROMIUM_DIR" ]; then
    echo "Playwright Chromium $CHROMIUM_REVISION not found: $CHROMIUM_DIR" >&2
    exit 1
fi

uv run pyinstaller \
    --clean \
    --noconfirm \
    --onefile \
    --windowed \
    --name RidiDecryptor \
    --icon packaging/rididecryptor.png \
    --add-binary rust/fastebook/target/release/fastebook:decryptor/bin \
    --add-data "$CHROMIUM_DIR:ms-playwright/chromium-$CHROMIUM_REVISION" \
    --collect-all playwright \
    --paths src \
    packaging/launcher.py

chmod +x dist/RidiDecryptor
echo "Built executable: $PROJECT_ROOT/dist/RidiDecryptor"
