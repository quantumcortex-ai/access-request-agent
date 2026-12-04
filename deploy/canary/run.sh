#!/bin/sh
# The daily canary's launchd job runs this. It brings the checkout up to main, reads the model sign-in from .env if
# there is one, and runs the day. Exit 1 means the day alerted, 2 that too many runs crashed to judge it.
set -u
cd "$(dirname "$0")/../.." || exit 3
echo "== canary $(date -u +%Y-%m-%dT%H:%M:%SZ) =="
# A canary watches the code as it stands on main. A pull that fails is said and the day still runs.
git pull --ff-only -q || echo "git pull failed: running the checkout as it is"
if [ -f .env ]; then
    set -a
    . ./.env
    set +a
fi
exec .venv/bin/python -m access_agent.canary "$@"
