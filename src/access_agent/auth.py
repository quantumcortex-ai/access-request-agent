"""Checking the Entra token on every call to the tool server (ADR 0013).

Container Apps' built-in sign-in covers external ingress only, and the tool server's ingress is internal, so it checks
tokens itself: the signature against the tenant's published keys, the issuer, the audience (the tool server's own
registration), the expiry and one app role per route. Managed identities get version 1 tokens unless the resource's
registration asks for version 2, so both issuers of the one tenant are accepted.

Run locally, `TOOL_SERVER_AUTH=off` turns the check off. `checker_from` refuses that inside Container Apps.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

ROLE_TOOLS = "Tools.Call"
ROLE_APPROVALS = "Approvals.Record"
LEEWAY_SECONDS = 60


class AuthError(Exception):
    """A request the tool server refuses. `status` is 401 for no or a bad token, 403 for a missing role."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Caller:
    object_id: str
    app_id: str | None
    roles: frozenset[str]


# (token) -> the key that signed it. PyJWKClient in production; a fixed key in tests.
KeyFor = Callable[[str], Any]


class TokenChecker:
    def __init__(self, tenant_id: str, audiences: list[str], key_for: KeyFor) -> None:
        if not tenant_id or not audiences:
            raise ValueError("a tenant and at least one audience are required")
        self.tenant_id = tenant_id
        self.audiences = audiences
        self.issuers = [
            f"https://login.microsoftonline.com/{tenant_id}/v2.0",
            f"https://sts.windows.net/{tenant_id}/",
        ]
        self._key_for = key_for

    def check(self, authorization: str | None, role: str) -> Caller:
        import jwt

        if not authorization or not authorization.startswith("Bearer "):
            raise AuthError(401, "a bearer token is required")
        token = authorization.removeprefix("Bearer ").strip()
        try:
            key = self._key_for(token)
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.audiences,
                issuer=self.issuers,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "aud", "iss", "oid"]},
            )
        except Exception as exc:  # noqa: BLE001 - every failure is the same answer to the caller
            raise AuthError(401, f"token refused: {type(exc).__name__}") from None
        if claims.get("tid") not in (None, self.tenant_id):
            raise AuthError(401, "token refused: another tenant")
        roles = frozenset(claims.get("roles") or [])
        if role not in roles:
            raise AuthError(403, f"this caller doesn't hold {role}")
        return Caller(object_id=str(claims["oid"]), app_id=claims.get("azp") or claims.get("appid"), roles=roles)


class NoCheck:
    """Local runs and tests: every caller holds every role."""

    def check(self, authorization: str | None, role: str) -> Caller:
        return Caller(object_id="local", app_id=None, roles=frozenset({ROLE_TOOLS, ROLE_APPROVALS}))


def checker_from(env: Mapping[str, str]) -> TokenChecker | NoCheck:
    if env.get("TOOL_SERVER_AUTH", "on").strip().lower() == "off":
        if env.get("CONTAINER_APP_NAME"):
            raise SystemExit("TOOL_SERVER_AUTH=off is for local runs; refusing inside Container Apps.")
        return NoCheck()
    tenant, audience = env.get("TOOL_SERVER_TENANT_ID", ""), env.get("TOOL_SERVER_AUDIENCE", "")
    if not tenant or not audience:
        raise SystemExit("Set TOOL_SERVER_TENANT_ID and TOOL_SERVER_AUDIENCE, or TOOL_SERVER_AUTH=off locally.")
    from jwt import PyJWKClient

    keys = PyJWKClient(f"https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys", cache_keys=True)
    audiences = [audience, *([f"api://{audience}"] if not audience.startswith("api://") else [])]
    return TokenChecker(tenant, audiences, lambda token: keys.get_signing_key_from_jwt(token).key)
