#!/usr/bin/env bash
# Installs delve-tts (D-67, README step 25): run as root from the repository.
#
#   sudo tts/install.sh --uv "$(command -v uv)" --model <the OmniVoice snapshot directory>
#
# - Python 3.12.15 (uv-managed) in /usr/local/lib/delve/python and the venv
#   /usr/local/lib/delve/tts-venv from tts/requirements.lock - outside /home, because the
#   service may not see /home (ProtectHome); the first time uv downloads about 4 GB
#   (torch and the CUDA libraries) into root's uv cache;
# - the model: the files of tts/model-files.txt from the snapshot (sizes checked) into
#   /usr/local/share/delve-tts/omnivoice - a plain directory, no Hugging Face cache, so
#   nothing can be fetched at run time;
# - the voice samples (tts/voices/) into /usr/local/share/delve-tts/voices;
# - the program into /usr/local/lib/delve/delve_tts.py and the two units into
#   /etc/systemd/system; the socket enabled, a running service stopped (the next request
#   starts the new one).
# Again later: the program, the voices and the units are always installed; the venv only
# when missing or with --rebuild-venv, the model only when missing or with --model.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
UV=""
MODEL=""
REBUILD=0
PY_VERSION=3.12.15
PYDIR=/usr/local/lib/delve/python
VENV=/usr/local/lib/delve/tts-venv
SHARE=/usr/local/share/delve-tts

usage() {
  sed -n '2,4p' "$0" >&2
  echo "options: --uv PATH (needed for the venv)  --model DIR  --rebuild-venv" >&2
  exit 2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --uv) UV=${2:-}; shift 2 ;;
    --model) MODEL=${2:-}; shift 2 ;;
    --rebuild-venv) REBUILD=1; shift ;;
    -h|--help) usage ;;
    *) echo "unknown option: $1" >&2; usage ;;
  esac
done

[ "$(id -u)" = 0 ] || { echo "run it with sudo" >&2; exit 2; }
umask 022

# --- the model: check before anything is changed ----------------------------------
files=$(grep -v '^#' "$REPO/tts/model-files.txt")
if [ -n "$MODEL" ]; then
  [ -d "$MODEL" ] || { echo "no directory: $MODEL" >&2; exit 1; }
  bad=0
  while IFS=$'\t' read -r rel size; do
    got=$(stat -L -c %s "$MODEL/$rel" 2>/dev/null || echo missing)
    if [ "$got" != "$size" ]; then
      echo "model: $rel is $got, expected $size bytes" >&2
      bad=1
    fi
  done <<< "$files"
  [ "$bad" = 0 ] || { echo "not the measured OmniVoice snapshot - nothing installed" >&2; exit 1; }
elif [ ! -f "$SHARE/omnivoice/config.json" ]; then
  echo "no model installed yet: give --model <snapshot directory>" >&2
  exit 2
fi

# --- python and the venv -------------------------------------------------------------
if [ "$REBUILD" = 1 ] || [ ! -x "$VENV/bin/python" ]; then
  [ -n "$UV" ] && [ -x "$UV" ] || { echo "the venv needs uv: --uv \"\$(command -v uv)\"" >&2; exit 2; }
  export UV_PYTHON_INSTALL_DIR=$PYDIR UV_PYTHON_PREFERENCE=only-managed
  echo "== python $PY_VERSION and the venv (first time: a few GB to download)"
  "$UV" python install "$PY_VERSION"
  rm -rf "$VENV"
  "$UV" venv --python "$PY_VERSION" "$VENV"
  "$UV" pip sync --python "$VENV/bin/python" "$REPO/tts/requirements.lock"
  chmod -R a+rX "$PYDIR" "$VENV"
fi
"$VENV/bin/python" -I -c 'import importlib.metadata as m, platform; print("venv: python", platform.python_version(), "omnivoice", m.version("omnivoice"), "torch", m.version("torch"), "transformers", m.version("transformers"))'

# --- the model -----------------------------------------------------------------------
if [ -n "$MODEL" ]; then
  echo "== the model (about 3.3 GB)"
  rm -rf "$SHARE/omnivoice.new"
  while IFS=$'\t' read -r rel _; do
    install -D -m 0644 "$MODEL/$rel" "$SHARE/omnivoice.new/$rel"
  done <<< "$files"
  rm -rf "$SHARE/omnivoice.old"
  [ ! -d "$SHARE/omnivoice" ] || mv "$SHARE/omnivoice" "$SHARE/omnivoice.old"
  mv "$SHARE/omnivoice.new" "$SHARE/omnivoice"
  rm -rf "$SHARE/omnivoice.old"
fi
chmod -R a+rX "$SHARE"

# --- the voices, the program, the units ----------------------------------------------
install -d -m 0755 "$SHARE/voices"
for f in "$REPO"/tts/voices/*.wav "$REPO"/tts/voices/*.txt; do
  install -m 0644 "$f" "$SHARE/voices/"
done
install -D -m 0644 "$REPO/tts/delve_tts.py" /usr/local/lib/delve/delve_tts.py
install -m 0644 "$REPO/systemd/delve-tts.socket" "$REPO/systemd/delve-tts.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now delve-tts.socket
systemctl stop delve-tts.service 2>/dev/null || true
echo "== installed: $(du -sh "$SHARE/omnivoice" | cut -f1) model, voices: $(cd "$SHARE/voices" && ls ./*.wav | tr '\n' ' ')"
echo "   check: sudo delve tts --health (the backend, API 31) or README step 25"
