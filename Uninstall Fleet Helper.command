#!/bin/bash
cd "$(dirname "$0")"
python3 agent.py --uninstall-service >/dev/null
rm -f agent_state.json
osascript -e 'display notification "Fleet Helper removed from this Mac." with title "Fleet Helper"' 2>/dev/null
(sleep 1; osascript -e 'tell application "Terminal" to close (every window whose name contains "Fleet Helper")') >/dev/null 2>&1 &
exit 0
