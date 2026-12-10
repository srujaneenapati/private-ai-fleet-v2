#!/bin/bash
# Double-click once. Fleet Helper then runs in the background (and at every login), makes this
# Mac visible to the fleet admin, and asks you with a popup before it ever joins.
cd "$(dirname "$0")"
xattr -dr com.apple.quarantine . 2>/dev/null
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is needed. Install it from python.org, then double-click this file again."
  read -r -p "Press Enter to close."; exit 1
fi
python3 agent.py --install-service || { read -r -p "Something went wrong (see above). Press Enter to close."; exit 1; }
osascript -e 'display notification "Installed. You will get a popup if the admin invites this Mac." with title "Fleet Helper"' 2>/dev/null
(sleep 1; osascript -e 'tell application "Terminal" to close (every window whose name contains "Fleet Helper")') >/dev/null 2>&1 &
exit 0
