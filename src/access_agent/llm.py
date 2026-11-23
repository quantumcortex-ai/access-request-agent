"""The model client.

Claude is called through the Anthropic SDK, not a framework wrapper, for two
reasons: one switch moves between an API key and keyless sign-in to Microsoft
Foundry, and the SDK reports exact token counts for cost per task.

    ANTHROPIC_API_KEY set          -> the Anthropic API
    FOUNDRY_RESOURCE set, no key   -> Claude on Foundry, signed in with Entra ID
"""

from __future__ import annotations

import os
import time
import tomllib
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Protocol

from . import tracing

DEFAULT_MODEL = "claude-haiku-5-5"
FOUNDRY_SCOPE = "https://ai.azure.com/.default"
# Every current model thinks before it answers, and thinking counts toward this limit.
MAX_TOKENS = 4096
# These models refuse a request that forces a tool call. For them the arm asks in
# the system prompt instead, and a reply with no tool call is handled as a miss.
NO_FORCED_TOOL = (
    "claude-sonnet-5-5",
    "claude-opus-5-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
    "claude-mythos-5-1",
    "claude-mythos-5-2",
)
# Thinking blocks go back to the model unchanged on the next turn, as the API asks.
KEPT_BLOCKS = ("text", "tool_use", "thinking", "redacted_thinking")
RATE_LIMIT_TRIES = 8
RATE_LIMIT_WAIT = 65  # seconds; the limit is counted per minute
PRICES_FILE = Path(__file__).resolve().parents[2] / "tasks" / "prices.toml"


@cache
def prices_for(model_name: str) -> dict[str, float] | None:
    """List prices per million tokens from tasks/prices.toml, or None if the model has none."""
    if not PRICES_FILE.exists():
        return None
    return tomllib.loads(PRICES_FILE.read_text()).get(model_name)


def cost_of(model_name: str, input_tokens: int, output_tokens: int) -> float | None:
    """What a call cost at list price, in US dollars. None if no price is set."""
    prices = prices_for(model_name)
    if not prices:
        return None
    return (input_tokens * prices["input"] + output_tokens * prices["output"]) / 1_000_000


@dataclass
class Reply:
    """One model turn, in plain data so it can be stored in graph state."""

    content: list[dict[str, Any]]
    stop_reason: str
    input_tokens: int = 0
    output_tokens: int = 0

    def tool_uses(self) -> list[dict[str, Any]]:
        return [block for block in self.content if block.get("type") == "tool_use"]

    def text(self) -> str:
        return " ".join(block.get("text", "") for block in self.content if block.get("type") == "text").strip()


class Model(Protocol):
    name: str

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: dict[str, Any] | None = None,
    ) -> Reply: ...


def forces_tools(model_name: str) -> bool:
    return not model_name.startswith(NO_FORCED_TOOL)


def ask_for_tool(system: str, tool_choice: dict[str, Any]) -> str:
    """Say in the system prompt what a forced tool choice would have enforced."""
    if tool_choice.get("type") == "tool":
        return f"{system}\n\nAnswer by calling the {tool_choice['name']} tool. Don't answer in text."
    return f"{system}\n\nAnswer every turn by calling a tool. Don't answer in text alone."


def record_http_error(response: Any) -> None:
    """Put each failed HTTP attempt on the model call's span.

    The SDK retries some failures itself (429, 529 and 5xx, twice by default) and
    waits between tries, so a call can take a minute with nothing to show for it.
    This makes those tries visible in the trace.
    """
    if response.status_code >= 400:
        tracing.event(
            "http_error",
            {
                "http.response.status_code": response.status_code,
                "retry_after": response.headers.get("retry-after", ""),
            },
        )


def http_client() -> Any:
    """The SDK's own HTTP client, with its defaults, plus the hook above."""
    import anthropic

    return anthropic.DefaultHttpxClient(event_hooks={"response": [record_http_error]})


def azure_credential() -> Any:
    """An Entra ID sign-in for Foundry and for Application Insights, both with keys off.

    Named sources only, in a fixed order, so a run never signs in as an account
    nobody chose: a managed identity when deployed, a service principal from the
    environment for unattended jobs, then the caller's own `az login`.
    """
    from azure.identity import (
        AzureCliCredential,
        ChainedTokenCredential,
        EnvironmentCredential,
        ManagedIdentityCredential,
    )

    sources: list[Any] = []
    if os.getenv("AZURE_CLIENT_ID") and os.getenv("IDENTITY_ENDPOINT"):
        sources.append(ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"]))
    if os.getenv("AZURE_CLIENT_ID") and os.getenv("AZURE_TENANT_ID"):
        sources.append(EnvironmentCredential())
    tenant = os.getenv("AZURE_TENANT_ID")
    sources.append(AzureCliCredential(tenant_id=tenant) if tenant else AzureCliCredential())
    return ChainedTokenCredential(*sources)


def make_client() -> Any:
    """Pick the client from the environment. Imports stay inside so tests need no SDK."""
    import anthropic

    if os.getenv("ANTHROPIC_API_KEY"):
        return anthropic.Anthropic(http_client=http_client())

    resource = os.getenv("FOUNDRY_RESOURCE")
    if not resource:
        raise RuntimeError("Set ANTHROPIC_API_KEY, or FOUNDRY_RESOURCE for keyless sign-in to Foundry.")

    try:
        from azure.identity import get_bearer_token_provider
    except ImportError:
        raise RuntimeError('Foundry sign-in needs azure-identity. Run: pip install -e ".[foundry]"') from None

    provider = get_bearer_token_provider(azure_credential(), FOUNDRY_SCOPE)
    return anthropic.AnthropicFoundry(resource=resource, azure_ad_token_provider=provider, http_client=http_client())


def provider() -> str:
    """Which service a run calls, by the same switch make_client uses."""
    return "anthropic" if os.getenv("ANTHROPIC_API_KEY") else "foundry"


@dataclass
class ClaudeModel:
    name: str = field(default_factory=lambda: os.getenv("ACCESS_AGENT_MODEL", DEFAULT_MODEL))
    client: Any = None
    # The model ids the API said answered, which can differ from the name asked for.
    returned: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.client is None:
            self.client = make_client()

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: dict[str, Any] | None = None,
    ) -> Reply:
        kwargs: dict[str, Any] = {
            "model": self.name,
            "max_tokens": MAX_TOKENS,
            "system": system,
            "messages": messages,
            "tools": tools,
        }
        if tool_choice is not None:
            if forces_tools(self.name):
                kwargs["tool_choice"] = tool_choice
            else:
                kwargs["system"] = ask_for_tool(system, tool_choice)
        with tracing.model_span(self.name, provider(), MAX_TOKENS) as span:
            response = self._create(kwargs)
            if getattr(response, "model", None):
                self.returned.add(response.model)
            content = [block.model_dump(mode="json", exclude_none=True) for block in response.content]
            reply = Reply(
                content=[b for b in content if b.get("type") in KEPT_BLOCKS],
                stop_reason=response.stop_reason or "",
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
            )
            tracing.record_reply(
                span, reply, self.name, getattr(response, "model", None), getattr(response, "id", None)
            )
        return reply

    def _create(self, kwargs: dict[str, Any]) -> Any:
        """Call the model, and wait out a rate limit instead of failing the task.

        A limit is about the account, not the task. Without this, a busy minute
        would show up in the results as a failed task.
        """
        import anthropic

        for attempt in range(RATE_LIMIT_TRIES):
            try:
                return self.client.messages.create(**kwargs)
            except anthropic.RateLimitError:
                if attempt == RATE_LIMIT_TRIES - 1:
                    raise
                tracing.event("rate_limited", {"attempt": attempt + 1, "wait_s": RATE_LIMIT_WAIT})
                time.sleep(RATE_LIMIT_WAIT)
        raise AssertionError("unreachable")


class ScriptedModel:
    """A stand-in for tests: answers from a function, and counts as a model."""

    name = "scripted"

    def __init__(self, respond: Any) -> None:
        self._respond = respond
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: dict[str, Any] | None = None,
    ) -> Reply:
        call = {"system": system, "messages": messages, "tools": tools, "tool_choice": tool_choice}
        self.calls.append(call)
        with tracing.model_span(self.name, "scripted") as span:
            reply = self._respond(call)
            tracing.record_reply(span, reply, self.name)
        return reply


def tool_use(name: str, args: dict[str, Any], call_id: str = "call-1") -> dict[str, Any]:
    """A tool_use block, for scripted replies."""
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}
