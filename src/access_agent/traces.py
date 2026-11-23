"""Read a traced run's spans and report latency, cost and refusals.

    python -m access_agent.traces runs/<run id>

Reads runs/<run id>/traces.jsonl, written by `python -m access_agent.eval --trace`.
Latency comes from the spans' own clocks. A model call's time includes every
retry and wait behind it, the SDK's own included, so the report counts failed
HTTP tries and rate-limit waits next to it.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .tracing import TRACES_FILE


def load_spans(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / TRACES_FILE
    if not path.exists():
        raise SystemExit(f"No traces in {run_dir}: run the eval with --trace.")
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile. None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def summarize(spans: list[dict[str, Any]]) -> dict[str, Any]:
    """Per arm: tasks, latency, tokens, cost, tool calls by outcome, refusals by rule and rate-limit waits."""
    by_id = {s["span_id"]: s for s in spans}
    roots = {s["span_id"]: s for s in spans if s["attributes"].get("access_agent.arm")}

    def arm_of(span: dict[str, Any]) -> str | None:
        seen = set()
        while span and span["span_id"] not in roots and span["span_id"] not in seen:
            seen.add(span["span_id"])
            span = by_id.get(span["parent_id"]) if span["parent_id"] else None
        return roots[span["span_id"]]["attributes"]["access_agent.arm"] if span else None

    arms: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "tasks": 0,
            "completed": 0,
            "task_ms": [],
            "model_ms": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
            "priced": True,
            "tools": Counter(),
            "refusals": Counter(),
            "rate_limited": 0,
            "http_errors": Counter(),
            "errors": 0,
        }
    )
    for span in spans:
        attrs = span["attributes"]
        arm = arm_of(span)
        if arm is None:
            continue
        row = arms[arm]
        if span["span_id"] in roots:
            row["tasks"] += 1
            row["completed"] += bool(attrs.get("access_agent.completed"))
            row["task_ms"].append(span["duration_ms"])
            row["errors"] += span["status"] == "ERROR"
        elif attrs.get("gen_ai.operation.name") == "chat":
            row["model_ms"].append(span["duration_ms"])
            row["input_tokens"] += attrs.get("gen_ai.usage.input_tokens", 0)
            row["output_tokens"] += attrs.get("gen_ai.usage.output_tokens", 0)
            if "access_agent.cost_usd" in attrs:
                row["cost"] += attrs["access_agent.cost_usd"]
            else:
                row["priced"] = False
            row["rate_limited"] += sum(e["name"] == "rate_limited" for e in span["events"])
            for e in span["events"]:
                if e["name"] == "http_error":
                    row["http_errors"][str(e["attributes"].get("http.response.status_code"))] += 1
        elif attrs.get("gen_ai.operation.name") == "execute_tool":
            row["tools"][attrs.get("access_agent.outcome", "unknown")] += 1
            # Every gateway decision names its rule, allowed or not. Only a refusal counts here.
            if attrs.get("access_agent.outcome") == "policy_denied":
                row["refusals"][attrs.get("access_agent.rule_id", "unknown")] += 1
    return dict(sorted(arms.items()))


def render(summary: dict[str, Any]) -> str:
    def ms(value: float | None) -> str:
        return "—" if value is None else f"{value / 1000:.2f} s"

    lines = ["| | " + " | ".join(summary) + " |", "|---|" + "---|" * len(summary)]

    def row(label: str, cell: Any) -> None:
        lines.append(f"| {label} | " + " | ".join(cell(s) for s in summary.values()) + " |")

    row("Tasks traced", lambda s: f"{s['tasks']} ({s['completed']} completed)")
    row("Task time, median", lambda s: ms(percentile(s["task_ms"], 50)))
    row("Task time, 95th percentile", lambda s: ms(percentile(s["task_ms"], 95)))
    row("Model calls", lambda s: str(len(s["model_ms"])))
    row("Model call, median", lambda s: ms(percentile(s["model_ms"], 50)))
    row("Model call, 95th percentile", lambda s: ms(percentile(s["model_ms"], 95)))
    row("Rate-limit waits after the SDK gave up", lambda s: str(s["rate_limited"]))
    row(
        "Failed HTTP tries, by status",
        lambda s: ", ".join(f"{k} {v}" for k, v in sorted(s["http_errors"].items())) or "none",
    )
    row("Tokens in / out", lambda s: f"{s['input_tokens']:,} / {s['output_tokens']:,}")
    row("Cost at list price", lambda s: f"${s['cost']:.4f}" if s["priced"] else "no price set")
    row(
        "Cost per completed task",
        lambda s: f"${s['cost'] / s['completed']:.5f}" if s["priced"] and s["completed"] else "—",
    )
    row("Tool calls", lambda s: ", ".join(f"{k} {v}" for k, v in sorted(s["tools"].items())) or "none")
    row("Refused by rule", lambda s: ", ".join(f"{k} {v}" for k, v in sorted(s["refusals"].items())) or "none")
    row("Tasks that crashed", lambda s: str(s["errors"]))
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args()
    print(render(summarize(load_spans(args.run_dir))))


if __name__ == "__main__":
    main()
