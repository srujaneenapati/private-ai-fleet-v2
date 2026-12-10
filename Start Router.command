#!/bin/bash
# Double-click to start the fleet router on this Mac. Keep this window open.
cd "$(dirname "$0")"
PY=""
for c in "$HOME/anaconda3/bin/python" "$HOME/opt/anaconda3/bin/python" /opt/anaconda3/bin/python \
         "$HOME/miniconda3/bin/python" "$HOME/miniforge3/bin/python" /opt/homebrew/bin/python3 \
         /usr/local/bin/python3 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c "import fastapi, uvicorn, httpx" 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Installing the router's three packages (fastapi, uvicorn, httpx)..."
  PY=python3
  "$PY" -m pip install --user fastapi uvicorn httpx || {
    echo "The install failed. Run this in Terminal:  pip install fastapi uvicorn httpx"
    read -r -p "Press Enter to close."; exit 1; }
fi
caffeinate -dims -w $$ &   # keep the Mac awake while the router runs
"$PY" router.py
read -r -p "The router stopped. Press Enter to close this window."
