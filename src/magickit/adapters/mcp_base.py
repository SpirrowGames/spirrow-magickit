"""Base adapter class for MCP-based services."""

import asyncio
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Callable, Coroutine

from mcp import ClientSession
from mcp.client.sse import sse_client

from magickit.utils.logging import get_logger

logger = get_logger(__name__)


def normalize_sse_url(url: str) -> str:
    """``url`` without trailing slashes, ending in ``/sse``.

    The one normalisation rule for an adapter's ``sse_url``; the Prismind
    adapter checks its endpoint against it too.
    """
    url = url.rstrip("/")
    return url if url.endswith("/sse") else f"{url}/sse"


class MCPBaseAdapter(ABC):
    """Abstract base class for MCP service adapters.

    Provides common functionality for connecting to MCP servers
    via SSE transport and calling tools.
    """

    def __init__(self, sse_url: str, timeout: float = 30.0) -> None:
        """Initialize the MCP adapter.

        Args:
            sse_url: SSE endpoint URL of the MCP server.
            timeout: Request timeout in seconds.
        """
        self.sse_url = normalize_sse_url(sse_url)
        self.timeout = timeout

    @asynccontextmanager
    async def _get_session(self) -> AsyncGenerator[ClientSession, None]:
        """Create a new MCP session within a context manager.

        Yields:
            Connected MCP ClientSession.
        """
        logger.debug("Connecting to MCP server", url=self.sse_url)
        # sse_read_timeout bounds how long we wait for a single tool's
        # SSE response. Without this, mcp's default of 300s applies and
        # the configured prismind_timeout in Settings is silently
        # ignored. The 5s HTTP connect timeout is left at the default.
        async with sse_client(
            self.sse_url, sse_read_timeout=self.timeout
        ) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                logger.debug("MCP session initialized", url=self.sse_url)
                yield session

    async def __aenter__(self) -> "MCPBaseAdapter":
        """Async context manager entry."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Async context manager exit."""
        pass

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Call an MCP tool.

        Args:
            name: Tool name.
            arguments: Tool arguments.

        Returns:
            Tool result content. On normal success, the text content from
            the upstream response. On upstream MCP-level rejection
            (``CallToolResult.isError == True``), a structured envelope
            dict ``{"error_type": "UpstreamValidationError", "error":
            <text>, "details": {}}`` instead -- this keeps the rejection
            reason reachable by callers, matching the Spirrow Platform
            ``error_type`` envelope convention from
            T-magickit-identity-extension msg-002 §1.4 / msg-010 D-9.

            Before this fix, ``isError`` was ignored entirely: the
            upstream rejection text was returned as if it were a normal
            text response, which silently became an empty ``message``
            once wrappers reached for keys that the rejection text did
            not have (Einstein F-01).

        Raises:
            Exception: If the transport itself fails (connection,
            timeout, etc). Upstream application-level rejection does
            NOT raise; it returns the envelope above.
        """
        async with self._get_session() as session:
            logger.debug("Calling MCP tool", tool=name, arguments=arguments)
            result = await session.call_tool(name, arguments)
            return self._tool_result_content(name, result)

    @staticmethod
    def _tool_result_content(name: str, result: Any) -> Any:
        """The value :meth:`call_tool` returns for one ``CallToolResult``.

        The ``isError`` envelope or the text content, as documented on
        :meth:`call_tool`. Split out so a subclass that opens its own session
        returns the same shape.
        """
        if getattr(result, "isError", False):
            error_text = ""
            if result.content:
                for content in result.content:
                    if hasattr(content, "text"):
                        error_text = content.text
                        break
            logger.info(
                "Upstream MCP rejected tool call",
                tool=name,
                error_text=error_text[:200],
            )
            return {
                "error_type": "UpstreamValidationError",
                "error": error_text,
                "details": {},
            }

        # Extract text content from result
        if result.content:
            for content in result.content:
                if hasattr(content, "text"):
                    return content.text
            return result.content[0] if result.content else None

        return None

    async def list_tools(self) -> list[str]:
        """List available tools.

        Returns:
            List of tool names.
        """
        async with self._get_session() as session:
            result = await session.list_tools()
            return [tool.name for tool in result.tools]

    async def call(self, tool_name: str, **kwargs: Any) -> Any:
        """Generic tool call with keyword arguments.

        Allows calling any MCP tool without explicit wrapper.
        Example: await adapter.call("start_session", project="my-project")

        Args:
            tool_name: Name of the tool to call.
            **kwargs: Tool arguments as keyword arguments.

        Returns:
            Tool result content.
        """
        return await self.call_tool(tool_name, kwargs)

    def __getattr__(self, name: str) -> Callable[..., Coroutine[Any, Any, Any]]:
        """Dynamic method dispatch for MCP tools.

        Allows calling any MCP tool as a method:
            await adapter.start_session(project="foo")
        Instead of:
            await adapter.call("start_session", project="foo")

        Args:
            name: Tool name (method name).

        Returns:
            Async callable that invokes the tool.

        Raises:
            AttributeError: If name starts with underscore (private attribute).
        """
        # Avoid infinite recursion for special attributes
        if name.startswith("_"):
            raise AttributeError(
                f"'{type(self).__name__}' object has no attribute '{name}'"
            )

        async def method(**kwargs: Any) -> Any:
            return await self.call(name, **kwargs)

        return method

    async def get_tool_schemas(self) -> list[dict[str, Any]]:
        """Get tool schemas for discovery.

        Returns list of {name, description, inputSchema} for each tool.
        Useful for Claude and other LLMs to understand available tools.

        Returns:
            List of tool schema dictionaries.
        """
        async with self._get_session() as session:
            result = await session.list_tools()
            return [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.inputSchema,
                }
                for t in result.tools
            ]

    async def batch_call(
        self,
        operations: list[tuple[str, dict[str, Any]]],
        parallel: bool = True,
    ) -> list[Any]:
        """Execute multiple tool calls, optionally in parallel.

        Args:
            operations: List of (tool_name, arguments) tuples.
            parallel: If True, execute all calls concurrently.

        Returns:
            List of results in the same order as operations.
            If parallel=True and a call fails, the result will be an Exception.
        """
        if parallel:
            tasks = [self.call_tool(name, args) for name, args in operations]
            return await asyncio.gather(*tasks, return_exceptions=True)
        else:
            results = []
            for name, args in operations:
                results.append(await self.call_tool(name, args))
            return results

    @abstractmethod
    async def health_check(self) -> bool:
        """Check if the service is healthy.

        Returns:
            True if the service is healthy, False otherwise.
        """
        pass

    async def _call_tool_safe(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> tuple[bool, Any]:
        """Call a tool with error handling.

        Args:
            name: Tool name.
            arguments: Tool arguments.

        Returns:
            Tuple of (success, result or error message).
        """
        try:
            result = await self.call_tool(name, arguments)
            return True, result
        except Exception as e:
            logger.error("MCP tool call failed", tool=name, error=str(e))
            return False, str(e)
