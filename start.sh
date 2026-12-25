#!/usr/bin/env bash
# Starts the app. The first run downloads everything it needs (Python, Tesseract
# and the Python packages) into the .runtime folder next to this script. Nothing
# is installed anywhere else, so deleting this folder removes the app completely.
set -euo pipefail

cd "$(dirname "$0")"

RUNTIME="$PWD/.runtime"
ENV_DIR="$RUNTIME/env"
PY="$ENV_DIR/bin/python"

# micromamba is a single-file downloader for ready-made programs. To update it,
# change the version and copy the new checksums from its release page.
MAMBA_URL="https://github.com/mamba-org/micromamba-releases/releases/download/2.10.0-1"

fail() {
  echo
  echo "[ERROR] $1"
  echo "        To start over, delete the .runtime folder and run this again."
  # Keep the window open when launched by double-click from a file manager.
  if [ -t 0 ]; then read -r -p "Press Enter to close..." _; fi
  exit 1
}

download() {
  rm -f "$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fL --retry 3 --progress-bar -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -O "$2" "$1"
  else
    fail "Neither curl nor wget was found, so nothing can be downloaded."
  fi
  # Some versions of curl report success even when nothing arrived.
  [ -s "$2" ]
}

checksum() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1
}

install_programs() {
  local build sum mamba="$RUNTIME/micromamba"
  case "$(uname -s)-$(uname -m)" in
    Darwin-arm64)  build=osx-arm64;     sum=488515013ecdeb3756bb81439a58d612866abecd0b3f3bbbc69de5e31a04efff ;;
    Darwin-x86_64) build=osx-64;        sum=0d6a447ffb45a422089b10da0ee284a975e3c511e8445d561ce527626c542324 ;;
    Linux-x86_64)  build=linux-64;      sum=73ffc9f5294c552c6abf3c647a014e3076a19e6dccd01286302e923a1cba9d1d ;;
    Linux-aarch64) build=linux-aarch64; sum=5f052d6b83c48b49cadd4a1819600835e8d9d33052879a9b68c9880de90e4b07 ;;
    *) fail "This kind of computer is not supported: $(uname -s) $(uname -m)." ;;
  esac

  echo "[setup] First run: downloading Python and Tesseract (about 300 MB)."
  echo "        This happens only once and needs an internet connection."
  rm -rf "$ENV_DIR" "$RUNTIME/downloads"      # left over from an interrupted or outdated setup
  mkdir -p "$RUNTIME/home"
  download "$MAMBA_URL/micromamba-$build" "$mamba" || fail "Download failed. Is there an internet connection?"
  [ "$(checksum "$mamba")" = "$sum" ] || fail "The downloaded setup tool is damaged."
  chmod +x "$mamba"

  # HOME points into .runtime because micromamba keeps notes in the home folder.
  HOME="$RUNTIME/home" MAMBA_ROOT_PREFIX="$RUNTIME/downloads" "$mamba" create --yes --no-rc \
    --override-channels --channel conda-forge --prefix "$ENV_DIR" --file environment.yml \
    || fail "Could not download Python and Tesseract. Is there an internet connection?"
  cp environment.yml "$ENV_DIR/.installed-environment.yml"
  rm -rf "$mamba" "$RUNTIME/downloads" "$RUNTIME/home"
}

install_packages() {
  echo "[setup] Installing the Python packages ..."
  UV_CACHE_DIR="$RUNTIME/downloads" "$ENV_DIR/bin/uv" pip install --no-config \
    --python "$PY" -r requirements.txt || fail "Could not install the Python packages. Is there an internet connection?"
  cp requirements.txt "$ENV_DIR/.installed-requirements.txt"
  rm -rf "$RUNTIME/downloads"
}

# Ignore any other Python setup on this computer.
unset PYTHONHOME PYTHONPATH
export PYTHONNOUSERSITE=1

# Each step leaves a copy of the list it installed, so an interrupted setup or a
# changed list makes it run again.
cmp -s environment.yml "$ENV_DIR/.installed-environment.yml" || install_programs
cmp -s requirements.txt "$ENV_DIR/.installed-requirements.txt" || install_packages

echo "[run] Starting the app - your browser will open shortly."
echo "      Press Ctrl+C to stop the server."
exec "$PY" app.py
