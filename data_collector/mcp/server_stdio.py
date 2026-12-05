"""Local stdio MCP server entrypoint (`dc-mcp-stdio`) for Claude Desktop / Claude Code."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from typing import BinaryIO, cast

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.stdio import stdio_server

from data_collector.config import get_settings
from data_collector.container import build_container
from data_collector.infrastructure.logging import configure_logging
from data_collector.mcp.auth import resolve_stdio_actor, set_mcp_actor
from data_collector.mcp.tools import build_mcp_server

logger = logging.getLogger(__name__)


class BoundedStdin:
    """Supply complete UTF-8 frames without unbounded pipe readline() allocation."""

    def __init__(self, stream: BinaryIO, maximum: int) -> None:
        self.stream = stream
        self.maximum = maximum

    async def __aiter__(self) -> AsyncIterator[str]:
        while line := await anyio.to_thread.run_sync(self.stream.readline, self.maximum + 2):
            if len(line.removesuffix(b"\n").removesuffix(b"\r")) > self.maximum:
                logger.warning("Closing MCP stdio connection after oversized input frame")
                return
            yield line.decode("utf-8", errors="replace")


async def _run_stdio(mcp: FastMCP, max_bytes: int) -> None:
    # The SDK reads stdin only through async iteration; leave its framing and stdout intact.
    stdin = cast("anyio.AsyncFile[str]", BoundedStdin(sys.stdin.buffer, max_bytes))
    async with stdio_server(stdin=stdin) as (read, write):
        server = mcp._mcp_server
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    cfg = get_settings()
    # Never write logs to stdout; stdout is reserved exclusively for MCP JSON-RPC frames.
    configure_logging(cfg.log_level, stream=sys.stderr)
    container = build_container(cfg)
    try:
        actor = resolve_stdio_actor(container)
        set_mcp_actor(actor)
        mcp = build_mcp_server(container)
        asyncio.run(_run_stdio(mcp, cfg.mcp_max_request_bytes))
    finally:
        container.close()
