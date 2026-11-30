"""Time the gateway's read tools called directly and over in-process MCP (ADR 0012). No model, no network.

PYTHONPATH=src python results/2026-11-30-859f255-haiku-mcp-deploy-set/overhead.py 3000 > overhead.json
"""

import json
import platform
import statistics
import sys
import time

from access_agent import agent
from access_agent import eval as ev
from access_agent.gateway import Gateway
from access_agent.mcp_tools import McpTools
from access_agent.tasks import TASKS_FILE, load_tasks

N = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
task = next(t for t in load_tasks(TASKS_FILE) if t.id == "t-123")
calls = [
    ("lookup_user", {"query": "ines.oyelaran@larkspur-freight.example"}),
    ("find_groups", {"query": "Engineering-Oncall"}),
    ("check_membership", {"user_id": task.user_id, "group_id": task.group_id}),
]


def timed(call):
    out = []
    for i in range(N):
        name, args = calls[i % len(calls)]
        t0 = time.perf_counter()
        call(name, args)
        out.append((time.perf_counter() - t0) * 1000)
    return out


def summary(ms):
    ms = sorted(ms)
    return {"median_ms": round(statistics.median(ms), 3), "p95_ms": round(ms[int(len(ms) * 0.95)], 3)}


direct = Gateway(ev.prepare(task), actor=agent.ACTOR, run_id="bench-direct", request=task.request)
d = timed(lambda n, a: direct.call(n, a, task_id=task.id))
with McpTools(Gateway(ev.prepare(task), actor=agent.ACTOR, run_id="bench-mcp", request=task.request)) as tools:
    timed(lambda n, a: tools.call(n, a, task_id=task.id))  # warm up
    m = timed(lambda n, a: tools.call(n, a, task_id=task.id))
res = {
    "calls_each": N,
    "tools": [c[0] for c in calls],
    "direct": summary(d),
    "mcp": summary(m),
    "added_median_ms": round(statistics.median(m) - statistics.median(d), 3),
    "python": platform.python_version(),
    "machine": platform.machine(),
}
print(json.dumps(res, indent=1))
