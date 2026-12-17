#!/usr/bin/env sh
# Zero-Admin Cross-Platform Fresh-OS Bootstrapper for OpenQTO (Linux & macOS)
# Provisions standalone uv + isolated CPython 3.11 + CAD/BIM wheels + portable LibreDWG (dwg2dxf) in user space.
set -eu

OPENQTO_HOME="${OPENQTO_HOME:-$HOME/.local/share/openqto}"
BIN_DIR="$HOME/.local/bin"
LIB_DIR="$HOME/.local/lib"
VENV_DIR="$OPENQTO_HOME/venv"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
ENGINE_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"

mkdir -p "$OPENQTO_HOME" "$BIN_DIR" "$LIB_DIR"
export PATH="$BIN_DIR:$OPENQTO_HOME/bin:$PATH"

echo "[OpenQTO Bootstrap] Checking environment in user space ($OPENQTO_HOME)..."

if command -v uv >/dev/null 2>&1; then
    UV_BIN="$(command -v uv)"
else
    if [ ! -x "$BIN_DIR/uv" ]; then
        echo "[OpenQTO Bootstrap] Installing standalone uv package manager into $BIN_DIR..."
        curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$BIN_DIR" sh
    fi
    UV_BIN="$BIN_DIR/uv"
fi

if [ ! -x "$VENV_DIR/bin/python" ]; then
    echo "[OpenQTO Bootstrap] Provisioning standalone Python 3.11 virtual environment..."
    "$UV_BIN" venv --python 3.11 "$VENV_DIR"
fi

echo "[OpenQTO Bootstrap] Installing deterministic CAD/BIM Python wheels..."
"$UV_BIN" pip install --python "$VENV_DIR/bin/python" -e "$ENGINE_ROOT"

if command -v ODAFileConverter >/dev/null 2>&1 || command -v dwg2dxf >/dev/null 2>&1 || [ -x "$BIN_DIR/dwg2dxf" ]; then
    echo "[OpenQTO Bootstrap] Local DWG converter detected."
else
    OS_NAME="$(uname -s)"
    ARCH_NAME="$(uname -m)"
    echo "[OpenQTO Bootstrap] Provisioning portable LibreDWG (dwg2dxf) for $OS_NAME ($ARCH_NAME)..."
    TMP_DWG="$(mktemp -d)"
    if [ "$OS_NAME" = "Linux" ] && [ "$ARCH_NAME" = "x86_64" ]; then
        curl -fsSL -o "$TMP_DWG/libredwg.tar.bz2" \
            "https://conda.anaconda.org/conda-forge/linux-64/libredwg-0.9.3.2600-py36h7ec2d77_0.tar.bz2"
        tar -xjf "$TMP_DWG/libredwg.tar.bz2" -C "$TMP_DWG"
        cp -a "$TMP_DWG"/bin/dwg* "$TMP_DWG"/bin/dxf* "$BIN_DIR/" 2>/dev/null || true
        cp -a "$TMP_DWG"/lib/libredwg* "$LIB_DIR/" 2>/dev/null || true
    elif [ "$OS_NAME" = "Darwin" ]; then
        if command -v brew >/dev/null 2>&1; then
            brew install libredwg
        else
            curl -fsSL -o "$TMP_DWG/libredwg.tar.bz2" \
                "https://conda.anaconda.org/conda-forge/osx-64/libredwg-0.9.3.2600-py37he54a443_0.tar.bz2"
            tar -xjf "$TMP_DWG/libredwg.tar.bz2" -C "$TMP_DWG"
            cp -a "$TMP_DWG"/bin/dwg* "$BIN_DIR/" 2>/dev/null || true
            cp -a "$TMP_DWG"/lib/libredwg* "$LIB_DIR/" 2>/dev/null || true
        fi
    fi
    rm -rf "$TMP_DWG"
fi

echo "[OpenQTO Bootstrap] Ready. Entrypoint: $VENV_DIR/bin/openqto"
