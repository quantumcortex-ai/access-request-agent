"""One image, three apps (ADR 0013).

    uvicorn --factory access_agent.serve:create_app --port 8000

The image's command never changes. `ACCESS_AGENT_APP` picks what the container serves: `agent` (the default, and the
only app before the split), `tool-server` or `approval`. A setting rather than a command per app, because a new app
starts on a placeholder image that has no uvicorn, and the deploy only swaps images: the command an app was created
with would outlive the placeholder.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Mapping

from fastapi import FastAPI

APPS = {
    "agent": "access_agent.server",
    "tool-server": "access_agent.tool_server",
    "approval": "access_agent.approval_app",
}


def create_app(env: Mapping[str, str] | None = None) -> FastAPI:
    env = os.environ if env is None else env
    name = env.get("ACCESS_AGENT_APP", "agent")
    if name not in APPS:
        raise SystemExit(f"ACCESS_AGENT_APP is {name!r}; it's one of {', '.join(APPS)}.")
    return importlib.import_module(APPS[name]).create_app(env)
