#!/bin/sh
# Install the daily canary as a launchd agent for this user, from this checkout. Run it again after moving the
# checkout. `sh deploy/canary/install.sh --remove` unloads it and deletes the agent.
set -eu
repo="$(cd "$(dirname "$0")/../.." && pwd)"
label="ai.quantumcortex.access-agent-canary"
agent="$HOME/Library/LaunchAgents/$label.plist"
log="$HOME/Library/Logs/access-agent-canary.log"

if [ "${1:-}" = "--remove" ]; then
    launchctl unload "$agent" 2>/dev/null || true
    rm -f "$agent"
    echo "Removed $label. The results in $repo/runs/canary are left as they are."
    exit 0
fi

[ -x "$repo/.venv/bin/python" ] || { echo "No virtualenv at $repo/.venv. See docs/canary.md."; exit 1; }
"$repo/.venv/bin/python" -m access_agent.canary --dry-run >/dev/null || { echo "The dry run failed."; exit 1; }
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
sed -e "s|__REPO__|$repo|g" -e "s|__LOG__|$log|g" "$repo/deploy/canary/canary.plist.template" > "$agent"
launchctl unload "$agent" 2>/dev/null || true
launchctl load -w "$agent"
echo "Loaded $label: daily at 07:40, log $log"
