"""The agent's side of the tool server (ADR 0013).

`ToolServerClient` calls the tool server's JSON routes, and `RemoteTools` gives a graph what it gets from the gateway
in one process: the tool list and `call` (over MCP's Streamable HTTP transport, through `McpTools`), `settled`, and
`approvals`. Every request carries a token from the agent's managed identity for the tool server's registration.

`RemoteApprovals.settle` never writes an approval. It reads back the decision the tool server recorded when the owner
answered through the approval app, and refuses to go on without one.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from typing import Any

import httpx2

from .mcp_tools import McpTools

TIMEOUT = 30.0
Token = Callable[[], str | None]


class ToolServerError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"tool server answered {status}: {detail}")
        self.status = status


class BearerAuth(httpx2.Auth):
    """A fresh token on every request: the credential caches it and renews it before it expires."""

    def __init__(self, token: Token) -> None:
        self._token = token

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response, None]:
        token = self._token()
        if token:
            request.headers["Authorization"] = f"Bearer {token}"
        yield request


def managed_identity_token(audience: str) -> Token:
    """Tokens for the tool server's registration, from the agent's managed identity (or az login, locally)."""
    from .llm import azure_credential

    credential = azure_credential()
    scope = f"{audience.rstrip('/')}/.default"
    return lambda: credential.get_token(scope).token


class ToolServerClient:
    def __init__(
        self,
        base_url: str,
        token: Token = lambda: None,
        *,
        transport: httpx2.BaseTransport | None = None,
        async_transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._async_transport = async_transport
        self.http = httpx2.Client(base_url=self.base_url, auth=BearerAuth(token), timeout=TIMEOUT, transport=transport)

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.http.request(method, path, **kwargs)
        if response.status_code >= 400:
            try:
                detail = str(response.json().get("detail"))
            except ValueError:
                detail = response.text[:200]
            raise ToolServerError(response.status_code, detail)
        return response.json()

    def register(self, run_id: str, arm: str, request: str, scratch: str | None = None) -> dict[str, Any]:
        body = {"run_id": run_id, "arm": arm, "request": request}
        return self._json("POST", "/runs", json=body | ({"scratch": scratch} if scratch else {}))

    def names(self, user_id: str, group_id: str, run_id: str | None = None) -> tuple[str | None, str | None]:
        params = {"user_id": user_id, "group_id": group_id} | ({"run_id": run_id} if run_id else {})
        body = self._json("GET", "/names", params=params)
        return body["user_name"], body["group_name"]

    def scratch_answer(self, run_id: str, user_id: str, group_id: str) -> dict[str, Any]:
        """A gate run's scripted owner answers, on the tool server. The answer comes from the task, not from here."""
        return self._json("POST", f"/runs/{run_id}/scratch/answer", json={"user_id": user_id, "group_id": group_id})

    def scratch_score(self, run_id: str, outcome: str | None) -> dict[str, Any]:
        return self._json("POST", f"/runs/{run_id}/scratch/score", json={"outcome": outcome})

    def settled(self, run_id: str, user_id: str, group_id: str) -> bool:
        body = self._json("GET", f"/runs/{run_id}/settled", params={"user_id": user_id, "group_id": group_id})
        return bool(body["settled"])

    def open_approval(self, run_id: str, user_id: str, group_id: str, return_url: str | None) -> dict[str, Any]:
        body = {"user_id": user_id, "group_id": group_id, "return_url": return_url}
        return self._json("POST", f"/runs/{run_id}/approvals", json=body)

    def decision(self, run_id: str) -> dict[str, Any]:
        return self._json("GET", f"/runs/{run_id}/approval")

    def audit(self, run_id: str) -> list[dict[str, Any]]:
        return list(self._json("GET", f"/runs/{run_id}/audit")["audit"])

    def pending(self) -> dict[str, Any]:
        return self._json("GET", "/api/pending")

    def mcp_transport(self) -> Any:
        """A Streamable HTTP transport to `/mcp`, for one MCP client."""
        from mcp.client.streamable_http import streamable_http_client

        http = httpx2.AsyncClient(auth=BearerAuth(self._token), timeout=TIMEOUT, transport=self._async_transport)
        return streamable_http_client(f"{self.base_url}/mcp", http_client=http)

    def close(self) -> None:
        self.http.close()


class RemoteApprovals:
    def __init__(self, client: ToolServerClient, run_id: str) -> None:
        self.client, self.run_id = client, run_id

    def names(self, user_id: str, group_id: str) -> tuple[str | None, str | None]:
        return self.client.names(user_id, group_id, self.run_id)

    def settle(self, request: dict[str, Any], answer: Any) -> dict[str, Any]:
        """The decision the tool server recorded. `answer` only says the graph was resumed; it's never trusted."""
        decided = self.client.decision(self.run_id)
        if decided.get("status") not in ("approved", "denied"):
            raise RuntimeError(f"resumed without a decision: the approval is {decided.get('status')}")
        if (decided["user_id"], decided["group_id"]) != (request["user_id"], request["group_id"]):
            raise RuntimeError("the recorded decision is for another user or group")
        return {"approved": bool(decided["approved"]), "approver_id": str(decided["approver_id"])}


class RemoteTools(McpTools):
    """The gateway's tools for one registered run, on the tool server."""

    def __init__(self, client: ToolServerClient, run_id: str, request: str) -> None:
        self.client = client
        self.run_id = run_id
        self.request = request
        self.approvals = RemoteApprovals(client, run_id)
        super().__init__(None, server=client.mcp_transport(), meta={"run_id": run_id})

    def settled(self, user_id: str, group_id: str) -> bool:
        return self.client.settled(self.run_id, user_id, group_id)


class ApprovalClient:
    """The approval app's side: show a waiting question and record the answer (`Approvals.Record`)."""

    def __init__(self, base_url: str, token: Token = lambda: None, *, transport: httpx2.BaseTransport | None = None):
        self.http = httpx2.Client(
            base_url=base_url.rstrip("/"), auth=BearerAuth(token), timeout=TIMEOUT, transport=transport
        )

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.http.request(method, path, **kwargs)
        if response.status_code >= 400:
            try:
                detail = str(response.json().get("detail"))
            except ValueError:
                detail = response.text[:200]
            raise ToolServerError(response.status_code, detail)
        return response.json()

    def question(self, run_id: str, key: str) -> dict[str, Any]:
        return self._json("GET", f"/approvals/{run_id}", params={"k": key})

    def answer(self, run_id: str, key: str, approved: bool, answered_by: str) -> dict[str, Any]:
        body = {"k": key, "approved": approved, "answered_by": answered_by}
        return self._json("POST", f"/approvals/{run_id}", json=body)
