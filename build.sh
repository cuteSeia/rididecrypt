#!/bin/sh
set -eu

PROJECT_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$PROJECT_ROOT"

if [ "$(uname -s)" != "Linux" ]; then
    echo "Run ./build.sh on the Linux machine that will run the app." >&2
    exit 1
fi

if [ "$(id -u)" -eq 0 ]; then
    SUDO=""
elif command -v sudo >/dev/null 2>&1; then
    SUDO=sudo
else
    echo "sudo is required to install Linux build dependencies." >&2
    exit 1
fi

install_system_deps() {
    if command -v apt-get >/dev/null 2>&1; then
        $SUDO apt-get update
        $SUDO apt-get install -y \
            build-essential cmake pkg-config nasm curl ca-certificates \
            libxcb-cursor0 libxkbcommon-x11-0 libxcb-icccm4 libxcb-keysyms1 \
            libxcb-shape0 libxcb-xinerama0 libxcb-render-util0 libxcb-randr0 \
            libxcb-xfixes0 libxcb-sync1 libxcb-xkb1 libxcb-image0 libxcb-util1 \
            libegl1 libgl1
    elif command -v dnf >/dev/null 2>&1; then
        $SUDO dnf install -y \
            gcc gcc-c++ make cmake pkgconf-pkg-config nasm curl ca-certificates \
            alsa-lib atk at-spi2-atk at-spi2-core cairo cups-libs dbus-libs expat \
            fontconfig freetype gtk3 libX11 libXcomposite libXdamage libXext \
            libXfixes libXrandr libxcb libxkbcommon mesa-libgbm nspr nss pango \
            liberation-fonts libXScrnSaver libxshmfence libxkbcommon-x11
    elif command -v pacman >/dev/null 2>&1; then
        $SUDO pacman -Sy --needed --noconfirm \
            base-devel cmake pkgconf nasm curl ca-certificates alsa-lib atk \
            at-spi2-core cairo cups dbus expat fontconfig freetype2 gtk3 libx11 \
            libxcomposite libxdamage libxext libxfixes libxrandr libxcb \
            libxkbcommon mesa nspr nss pango ttf-liberation libxss libxtst \
            libxshmfence
    elif command -v zypper >/dev/null 2>&1; then
        $SUDO zypper --non-interactive install \
            gcc gcc-c++ make cmake pkg-config nasm curl ca-certificates \
            alsa-lib atk at-spi2-atk at-spi2-core cairo cups-libs dbus-1 \
            fontconfig freetype gtk3 libX11-6 libXcomposite1 libXdamage1 \
            libXext6 libXfixes3 libXrandr2 libxcb1 libxkbcommon0 \
            Mesa-libgbm1 mozilla-nss pango liberation-fonts libxkbcommon-x11-0
    else
        echo "Unsupported Linux package manager (need apt, dnf, pacman, or zypper)." >&2
        exit 1
    fi
}

install_system_deps

if ! command -v uv >/dev/null 2>&1; then
    echo "Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    PATH="$HOME/.local/bin:$PATH"
    export PATH
fi

if ! command -v cargo >/dev/null 2>&1; then
    echo "Installing Rust toolchain..."
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
    PATH="$HOME/.cargo/bin:$PATH"
    export PATH
fi

uv sync --group build
cargo build --release --manifest-path rust/fastebook/Cargo.toml

if command -v apt-get >/dev/null 2>&1; then
    uv run playwright install --with-deps chromium
else
    uv run playwright install chromium
fi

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
