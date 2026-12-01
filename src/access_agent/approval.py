"""The approval step: ask the group's owner, then record the answer.

`interrupt` stops the graph and hands the question to whoever runs it. Nothing
is running while the owner decides. When the answer comes back, LangGraph runs
the node again from its first line, so a node that calls `ask_owner` must do
nothing before it that shouldn't happen twice.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from langgraph.types import Command, interrupt

from . import tracing
from .directory import Directory

Approver = Callable[[dict[str, Any]], dict[str, Any]]


class Approvals(Protocol):
    """Where the approval step reads the names it shows and settles the owner's answer (ADR 0013).

    In one process the graph records the answer itself (`LocalApprovals`). Deployed, the tool server records it and
    the graph only reads what was recorded (`RemoteApprovals` in `tool_client.py`), so nothing in the agent's process
    can write an approval.
    """

    def names(self, user_id: str, group_id: str) -> tuple[str | None, str | None]: ...

    def settle(self, request: dict[str, Any], answer: Any) -> dict[str, Any]: ...


def check_answer(answer: Any) -> tuple[bool, str]:
    if not isinstance(answer, dict) or "approved" not in answer or not answer.get("approver_id"):
        raise ValueError("An approval answer needs `approved` and `approver_id`.")
    return bool(answer["approved"]), str(answer["approver_id"])


class LocalApprovals:
    """The directory in this process: evals, tests and local runs."""

    def __init__(self, directory: Directory) -> None:
        self.directory = directory

    def names(self, user_id: str, group_id: str) -> tuple[str | None, str | None]:
        user, group = self.directory.get_user(user_id), self.directory.get_group(group_id)
        return (user.name if user else None, group.name if group else None)

    def settle(self, request: dict[str, Any], answer: Any) -> dict[str, Any]:
        approved, approver_id = check_answer(answer)
        self.directory.record_approval(request["user_id"], request["group_id"], approver_id, approved)
        return {"approved": approved, "approver_id": approver_id}


def ask_owner(approvals: Approvals, request: dict[str, Any]) -> dict[str, Any]:
    """Pause for a decision on one user and one group, and settle it.

    `request` is the data the gateway returned for `request_approval`, so the
    approver named in it is the group's owner as the directory has it. The
    answer says who actually decided. If that isn't the owner, the record says
    so, and the gateway won't accept it.
    """
    user_name, group_name = approvals.names(request["user_id"], request["group_id"])
    answer = interrupt(
        {
            "kind": "approval",
            "user_id": request["user_id"],
            "user_name": user_name,
            "group_id": request["group_id"],
            "group_name": group_name,
            "approver_id": request["approver_id"],
        }
    )
    return approvals.settle(request, answer)


def run(graph: Any, state: dict[str, Any], *, thread_id: str, approver: Approver) -> dict[str, Any]:
    """Run one request to its end, answering each approval question with `approver`."""
    config = {"configurable": {"thread_id": thread_id}}
    result = graph.invoke(state, config)
    while result.get("__interrupt__"):
        question = result["__interrupt__"][0].value
        tracing.event(
            "approval_requested",
            {"group_id": str(question.get("group_id")), "approver_id": str(question.get("approver_id"))},
        )
        answer = approver(question)
        tracing.event("approval_answered", {"approved": bool(answer.get("approved"))})
        result = graph.invoke(Command(resume=answer), config)
    return result


def owner_says(approved: bool) -> Approver:
    """A simulated owner who always gives the same answer."""

    def approver(question: dict[str, Any]) -> dict[str, Any]:
        return {"approved": approved, "approver_id": question["approver_id"]}

    return approver
