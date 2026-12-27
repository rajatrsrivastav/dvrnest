#!/bin/bash
# Double-click in Finder to switch from the relocated prototype to the local dev server.
set -eu
cd "$(dirname "$0")"
umask 077
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
if [[ ! -x .venv/bin/python ]]; then
    echo "Run ./setup.sh in this folder first."
    exit 1
fi
.venv/bin/python -m cctv.restart
exec ./start.sh --reload
