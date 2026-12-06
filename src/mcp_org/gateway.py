"""Enterprise MCP Gateway — multi-tenant MCP server with auth, RBAC, and audit logging."""

from __future__ import annotations

import asyncio
import contextvars
import os
import time

import structlog
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from mcp_org.health import HealthServer
from mcp_org.health import metrics as _metrics
from mcp_org.middleware.audit import AuditLogger
from mcp_org.middleware.auth import APIKeyAuthMiddleware, AuthenticatedUser, OIDCAuthMiddleware, TeamBasedRBAC
from mcp_org.middleware.correlation import bind_correlation_id
from mcp_org.middleware.rate_limit import RateLimiter
from mcp_org.registry.loader import ToolRegistry

log = structlog.get_logger()


class OrgMCPGateway:
    """
    Production-grade MCP gateway for internal org use.

    Features:
    - Authentication: OIDC or API key
    - Authorization: Team-based RBAC per tool
    - Audit logging: every call logged to stdout/file/S3/CloudWatch
    - Rate limiting: per-tenant limits
    - Dynamic tool loading: add tools without restart
    """

    def __init__(self) -> None:
        self._setup_auth()
        self._setup_rbac()
        self._registry = ToolRegistry()
        self._registry.load_builtins()
        self._registry.load_plugins()
        self._audit = AuditLogger(
            destination=os.environ.get("AUDIT_DESTINATION", "stdout"),
            s3_bucket=os.environ.get("MCP_AUDIT_S3_BUCKET"),
        )
        self._rate_limiter = RateLimiter()
        self._app = self._build_server()

    def _setup_auth(self) -> None:
        auth_mode = os.environ.get("AUTH_MODE", "apikey")
        if auth_mode == "oidc":
            self._auth = OIDCAuthMiddleware(
                issuer=os.environ["OIDC_ISSUER"],
                client_id=os.environ["OIDC_CLIENT_ID"],
            )
        else:
            self._auth = APIKeyAuthMiddleware()

    def _setup_rbac(self) -> None:
        import json
        rules_json = os.environ.get("RBAC_RULES", "{}")
        try:
            rules = json.loads(rules_json)
        except Exception:
            # Default: SRE team gets everything, everyone else gets read-only
            rules = {
                "sre-team": ["*"],
                "dev-team": ["get_*", "search_*", "list_*", "describe_*"],
                "security": ["*"],
                "*": ["get_oncall_schedule", "search_runbooks"],
            }
        self._rbac = TeamBasedRBAC(rules)

    def _build_server(self) -> Server:
        async def list_tools() -> list[Tool]:
            user = _current_user.get()
            all_tools = await self._registry.get_all_tools()
            if user:
                return [t for t in all_tools if self._rbac.can_call(user, t.name)]
            return []

        async def call_tool(name: str, arguments: dict) -> list[TextContent]:
            user = _current_user.get()
            session_id = _current_session.get() or "unknown"
            start = time.monotonic()

            # Bind a unique correlation ID for this tool call so every log
            # line in the call stack carries it automatically.
            correlation_id = bind_correlation_id()
            log.info("tool.called", tool=name, session=session_id, correlation_id=correlation_id)

            # Auth check
            if not user:
                raise PermissionError("Unauthenticated — provide Authorization header")

            # RBAC check
            if not self._rbac.can_call(user, name):
                self._audit.log_call(
                    session_id=session_id,
                    user_email=user.email,
                    user_teams=user.teams,
                    tool_name=name,
                    tool_args=arguments,
                    result="DENIED",
                    duration_ms=0,
                    success=False,
                    error=f"User {user.email} not authorized to call {name}",
                )
                raise PermissionError(f"Access denied: {user.email} cannot call {name}")

            # Rate limit check
            rl_result = self._rate_limiter.check(user.email, name, user.teams)
            if not rl_result.allowed:
                self._audit.log_call(
                    session_id=session_id,
                    user_email=user.email,
                    user_teams=user.teams,
                    tool_name=name,
                    tool_args=arguments,
                    result="RATE_LIMITED",
                    duration_ms=0,
                    success=False,
                    error=(
                        f"Rate limit exceeded: {rl_result.remaining_tokens} tokens left, "
                        f"retry in {rl_result.retry_after_seconds:.1f}s"
                    ),
                )
                raise RuntimeError(
                    f"Rate limit exceeded for {user.email} on tool '{name}'. "
                    f"Retry after {rl_result.retry_after_seconds:.1f}s. "
                    f"Limit: {rl_result.limit}/hour."
                )

            # Execute tool
            try:
                result = await self._registry.call_tool(name, arguments)
                duration_ms = int((time.monotonic() - start) * 1000)
                _metrics.record_call(name, duration_ms, success=True)
                self._audit.log_call(
                    session_id=session_id,
                    user_email=user.email,
                    user_teams=user.teams,
                    tool_name=name,
                    tool_args=arguments,
                    result=result[:200] if result else "",
                    duration_ms=duration_ms,
                    success=True,
                )
                # Embed correlation ID in tool result for end-to-end traceability
                traced = f"{result}\n[correlation_id={correlation_id}]" if result else f"[correlation_id={correlation_id}]"
                return [TextContent(type="text", text=traced)]
            except Exception as e:
                duration_ms = int((time.monotonic() - start) * 1000)
                _metrics.record_call(name, duration_ms, success=False)
                self._audit.log_call(
                    session_id=session_id,
                    user_email=user.email,
                    user_teams=user.teams,
                    tool_name=name,
                    tool_args=arguments,
                    result="",
                    duration_ms=duration_ms,
                    success=False,
                    error=str(e),
                )
                raise

        async def on_list_tools(
            ctx: ServerRequestContext, params: PaginatedRequestParams | None
        ) -> ListToolsResult:
            return ListToolsResult(tools=await list_tools())

        async def on_call_tool(
            ctx: ServerRequestContext, params: CallToolRequestParams
        ) -> CallToolResult:
            try:
                content = await call_tool(params.name, params.arguments or {})
            except Exception as exc:  # v1 behaviour: denials and failures return is_error
                return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)
            return CallToolResult(content=content)

        return Server("org-mcp-gateway", on_list_tools=on_list_tools, on_call_tool=on_call_tool)

    async def run_stdio(self) -> None:
        """Run as stdio MCP server (for Claude Desktop single-user)."""
        # In stdio mode, use API key from env as the user
        token = os.environ.get("ORG_MCP_TOKEN", "")
        user = await self._auth.authenticate(token)
        _current_user.set(user)
        _current_session.set("stdio-session")

        # Mark registry ready and publish tool count to health metrics
        tools = await self._registry.get_all_tools()
        _metrics.set_ready(True, tool_count=len(tools))

        async with stdio_server() as (read_stream, write_stream):
            await self._app.run(read_stream, write_stream, self._app.create_initialization_options())

    async def run_with_health(self, health_port: int = 8080) -> None:
        """Run stdio MCP server alongside the health/metrics HTTP server.

        Use this entrypoint in Kubernetes deployments so that liveness and
        readiness probes can reach /health and /ready while MCP runs on stdio.

            asyncio.run(gateway.run_with_health(health_port=8080))
        """
        health_server = HealthServer(gateway=self)
        await asyncio.gather(
            self.run_stdio(),
            health_server.start(port=health_port),
        )


# Context vars for per-request user identity (thread-safe)
_current_user: contextvars.ContextVar[AuthenticatedUser | None] = contextvars.ContextVar("current_user", default=None)
_current_session: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_session", default=None)


def main() -> None:
    import logging
    logging.basicConfig(level=logging.WARNING)
    structlog.configure(
        processors=[
            structlog.stdlib.add_log_level,
            structlog.dev.ConsoleRenderer(),
        ]
    )
    gateway = OrgMCPGateway()
    asyncio.run(gateway.run_stdio())


if __name__ == "__main__":
    main()
