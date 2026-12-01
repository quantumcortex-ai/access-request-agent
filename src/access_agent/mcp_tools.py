"""The gateway's tools, served over MCP in the same process (ADR 0012).

`McpTools(gateway)` stands in for the gateway in either graph. Its `call` goes to an MCP server, and the server's
handler calls the real gateway, so the gateway is still the one path to the directory: its rules, audit rows and
per-request state are the same as on the direct path. Everything else, such as `directory` and `audit`, is the real
gateway's. The server lists the five gateway tools with the schemas in `agent.TOOLS`, so the model sees the same
tools either way and the transport is the only difference between an MCP run and a direct one.

The graphs are synchronous and the MCP client is not, so the client runs on an event loop in its own thread and
`call` waits for it. One connection serves the whole run, so a call's time doesn't include a handshake.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import os
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any

from mcp import Client, types
from mcp.server import Server

from .models import ToolResult

TRANSPORTS = ("direct", "mcp")
SERVER_NAME = "access-request-tools"
CALL_TIMEOUT = 60.0


def transport() -> str:
    """The tool path this process uses: TOOL_TRANSPORT, else direct."""
    value = os.getenv("TOOL_TRANSPORT", "direct").strip().lower() or "direct"
    if value not in TRANSPORTS:
        raise RuntimeError(f"TOOL_TRANSPORT must be one of {', '.join(TRANSPORTS)}, not {value!r}")
    return value


def gateway_tools() -> list[dict[str, Any]]:
    """The tools the gateway runs, as the agent shows them to the model. `finish` isn't one: it touches no data."""
    from .agent import TOOLS

    return [t for t in TOOLS if t["name"] != "finish"]


def build_server(gateway: Any, context: Callable[[], contextvars.Context]) -> Server[Any]:
    """An MCP server for one run, answering every call with `gateway.call`.

    `context` gives the caller's context for each call, so the gateway's spans join the caller's trace.
    """
    specs = {t["name"]: t for t in gateway_tools()}

    async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(name=n, description=t["description"], input_schema=t["input_schema"])
                for n, t in specs.items()
            ]
        )

    async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        args = dict(params.arguments or {})
        meta = params.meta
        task_id = meta.get("task_id") if isinstance(meta, dict) else getattr(meta, "task_id", None)
        task_id = str(task_id or "")
        if params.name not in specs:
            result = ToolResult(ok=False, tool=params.name, reason=f"unknown tool {params.name}")
        else:
            result = context().run(gateway.call, params.name, args, task_id=task_id)
        payload = result.model_dump(mode="json", exclude_none=True)
        text = types.TextContent(type="text", text=json.dumps(payload))
        return types.CallToolResult(content=[text], is_error=not result.ok)

    return Server(SERVER_NAME, on_list_tools=list_tools, on_call_tool=call_tool)


class McpTools:
    """The gateway, reached over MCP. Close it when the run ends; a forgotten one is closed when it's collected."""

    def __init__(self, gateway: Any, *, server: Any = None, meta: dict[str, Any] | None = None) -> None:
        # `server` is where the client connects: by default an in-process server over `gateway`, or a transport to
        # the tool server (ADR 0013). `meta` rides on every call, beside the task ID.
        self._gateway = gateway
        self._server = server
        self._meta = dict(meta or {})
        self._context = contextvars.copy_context()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="mcp-tools", daemon=True)
        self._thread.start()
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._client: Client | None = None
        self._error: BaseException | None = None
        self.call_seconds: list[float] = []
        self._runner = asyncio.run_coroutine_threadsafe(self._serve(), self._loop)
        if not self._ready.wait(CALL_TIMEOUT) or self._client is None:
            self.close()
            raise RuntimeError(f"the MCP tool server didn't start: {self._error or 'timed out'}")
        self._finalizer = weakref.finalize(self, McpTools._shutdown, self._loop, self._thread)
        self.tools = self._list()

    async def _serve(self) -> None:
        self._stop = asyncio.Event()
        try:
            server = self._server if self._server is not None else build_server(self._gateway, lambda: self._context)
            async with Client(server, raise_exceptions=True) as client:
                self._client = client
                self._ready.set()
                await self._stop.wait()
        except BaseException as exc:  # noqa: BLE001 - reported to the caller waiting on _ready
            self._error = exc
            self._ready.set()
            raise

    def _run(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(CALL_TIMEOUT)

    def _list(self) -> list[dict[str, Any]]:
        listed = self._run(self._client.list_tools())  # type: ignore[union-attr]
        return [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in listed.tools]

    def call(self, tool: str, args: dict[str, Any], *, task_id: str) -> ToolResult:
        """What `Gateway.call` returns, by way of MCP. A transport failure is a failed call, never a crash."""
        self._context = contextvars.copy_context()
        started = time.perf_counter()
        try:
            result = self._run(self._client.call_tool(tool, args, meta={**self._meta, "task_id": task_id}))  # type: ignore[union-attr]
            text = next((c.text for c in result.content if getattr(c, "type", "") == "text"), "")
            answer = ToolResult.model_validate_json(text)
        except Exception as exc:  # noqa: BLE001 - the graph sees a failed call, as it would any other
            answer = ToolResult(ok=False, tool=tool, reason=f"MCP transport: {type(exc).__name__}: {exc}"[:300])
        self.call_seconds.append(time.perf_counter() - started)
        return answer

    def __getattr__(self, name: str) -> Any:
        # Everything the graphs and the eval read besides `call`: directory, audit, request, run_id.
        if name.startswith("_") or self.__dict__.get("_gateway") is None:
            raise AttributeError(name)
        return getattr(self._gateway, name)

    def close(self) -> None:
        if self._stop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop.set)
            with contextlib.suppress(Exception):  # closing; an error here has already been reported
                self._runner.result(CALL_TIMEOUT)
        if getattr(self, "_finalizer", None) is not None:
            self._finalizer()
        else:
            McpTools._shutdown(self._loop, self._thread)

    @staticmethod
    def _shutdown(loop: asyncio.AbstractEventLoop, thread: threading.Thread) -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
            thread.join(5)
            if not loop.is_running():
                loop.close()

    def __enter__(self) -> McpTools:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def tools_for(gateway: Any, path: str | None = None) -> Any:
    """The gateway itself on the direct path, or the same gateway reached over MCP."""
    return McpTools(gateway) if (path or transport()) == "mcp" else gateway
