#!/usr/bin/env bash
# One-command install for macOS and Linux. Uses uv.
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required. Install it with:"
  echo "  curl -LsSf https://astral.sh/uv/install.sh | sh"
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  echo "ffmpeg and ffprobe are required and were not both found on PATH."
  if [[ "$(uname -s)" == "Darwin" ]]; then
    echo "Install it with: brew install ffmpeg"
  else
    echo "Install it with your package manager, for example: sudo apt install ffmpeg"
  fi
  exit 1
fi

echo "Installing Python dependencies with uv..."
if [[ "$(uname -s)" == "Darwin" ]]; then
  uv sync --frozen --extra mac --extra dev
else
  uv sync --frozen --extra dev
fi

echo "Fetching go2rtc and the detection models..."
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
.venv/bin/python -m cctv setup

echo
echo "Setup complete. Start the dashboard with:"
echo "  ./start.sh"
