#!/bin/bash
# Double-click to make this Mac available to the private AI fleet. Keep this window open.
# The admin sees this Mac on the dashboard and invites it; you get a popup to Allow.
cd "$(dirname "$0")"
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is needed. Install it from python.org, then double-click this file again."
  read -r -p "Press Enter to close."
  exit 1
fi
caffeinate -i -w $$ &    # keep the Mac awake while it serves AI (the screen may still sleep)
python3 agent.py
read -r -p "The agent stopped. Press Enter to close this window."
