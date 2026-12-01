"""The approval app: where a group's owner answers (ADR 0013).

    uvicorn --factory access_agent.approval_app:create_app --port 8000

A small public app with Container Apps' built-in sign-in in front of every path but `/healthz`. It runs no model and
no graph, and holds no directory: it reads the waiting question from the paired tool server and records the answer
there, with the signed-in person from the sign-in headers. Its managed identity holds `Approvals.Record` on the tool
server, and nothing else.

- `GET /a/<run>?k=<key>`: the question.
- `POST /a/<run>`: the answer, then a link back to the request on the agent, which finishes it.
"""

from __future__ import annotations

import html
import os
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from .place import Place, peer_url, place_from
from .tool_client import ApprovalClient, ToolServerError


def principal(request: Request, place: Place) -> str:
    """The signed-in person, from the headers the sign-in in front of the app sets."""
    who = request.headers.get("x-ms-client-principal-name") or request.headers.get("x-ms-client-principal-id")
    if who:
        return who
    if place.in_azure:
        raise HTTPException(401, "Sign in first.")
    return "local"


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    style = "body{font:16px/1.5 system-ui,sans-serif;max-width:40rem;margin:2rem auto;padding:0 1rem}"
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title><style>{style}</style></head><body><h1>{html.escape(title)}</h1>"
        f"{body}</body></html>",
        status_code=status,
    )


def _refused(exc: ToolServerError) -> HTMLResponse:
    messages = {
        403: "That approval link isn't this request's.",
        404: "Nothing is waiting for an answer here.",
        410: "This approval expired. Nothing was granted.",
    }
    text = messages.get(exc.status, "The tool server couldn't take this answer. Nothing was recorded.")
    status = exc.status if exc.status in messages else 502
    return _page("Approval", f"<p>{html.escape(text)}</p>", status)


def _safe_link(url: Any) -> str | None:
    """Only an http(s) address goes into a link."""
    return url if isinstance(url, str) and url.startswith(("https://", "http://")) else None


def build_app(client: ApprovalClient, place: Place) -> FastAPI:
    api = FastAPI(title="access-request-approvals", docs_url=None, redoc_url=None, openapi_url=None)

    @api.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "revision": place.revision, "slot": place.slot}

    @api.get("/a/{run_id}", response_class=HTMLResponse)
    def question(request: Request, run_id: str, k: str = "") -> HTMLResponse:
        principal(request, place)
        try:
            q = client.question(run_id, k)
        except ToolServerError as exc:
            return _refused(exc)
        e = html.escape
        body = (
            f"<p>Add <b>{e(str(q.get('user_name')))}</b> to <b>{e(str(q.get('group_name')))}</b>?</p>"
            f"<p>The request: <q>{e(str(q.get('request')))}</q></p>"
            f"<p>You're answering for the group's owner, <code>{e(str(q.get('owner_id')))}</code>. "
            f"The audit log records your name beside theirs. This expires {e(str(q.get('expires')))} UTC.</p>"
            f"<form method=post><input type=hidden name=k value='{e(k)}'>"
            "<button name=decision value=approve>Approve</button> "
            "<button name=decision value=deny>Deny</button></form>"
            "<p>The company and its people are made up. Nothing here changes a real directory.</p>"
        )
        return _page("Approval", body)

    @api.post("/a/{run_id}", response_class=HTMLResponse)
    def answer(request: Request, run_id: str, k: str = Form(""), decision: str = Form()) -> HTMLResponse:
        if decision not in ("approve", "deny"):
            raise HTTPException(422, "Approve or deny.")
        who = principal(request, place)
        try:
            done = client.answer(run_id, k, decision == "approve", who)
        except ToolServerError as exc:
            return _refused(exc)
        e = html.escape
        said = "approved" if done.get("status") == "approved" else "denied"
        link = _safe_link(done.get("return_url"))
        back = f"<p><a href='{e(link)}'>See the request finish</a></p>" if link else ""
        return _page("Approval", f"<p>Recorded: you {said} it.</p>{back}")

    return api


def create_app(env: Mapping[str, str] | None = None) -> FastAPI:
    """The deployed approval app, configured from the environment the Terraform module sets."""
    env = os.environ if env is None else env
    place = place_from(env)
    url = peer_url(env, place, app_var="TOOL_SERVER_APP_NAME", url_var="TOOL_SERVER_URL", internal=True)
    if url is None:
        raise SystemExit("Set TOOL_SERVER_APP_NAME (deployed) or TOOL_SERVER_URL (locally).")
    audience = env.get("TOOL_SERVER_AUDIENCE", "")
    if audience:
        from .tool_client import managed_identity_token

        client = ApprovalClient(url, managed_identity_token(audience))
    elif place.in_azure:
        raise SystemExit("Set TOOL_SERVER_AUDIENCE: every call to the tool server carries a token.")
    else:
        client = ApprovalClient(url)
    return build_app(client, place)
