"""Expose the local paper workflows to an agent over MCP stdio."""

from __future__ import annotations

import asyncio
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .contracts import DEFAULT_LIMIT, SearchRequest
from .download import download_paper as save_paper
from .search import search_papers as run_search


def create_server(root: Path) -> FastMCP:
    server = FastMCP(
        "Scientific paper search",
        instructions=(
            "Use search_papers to find papers and show article links with provider status. "
            "Use download_paper with a returned download_ref after the user selects a paper."
        ),
    )

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
    async def search_papers(
        query: str | None = None,
        keywords: list[str] | None = None,
        sources: list[str] | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, object]:
        """Find papers in arXiv, OpenAlex and PubMed. Provide a query or a list of search phrases.

        If both are supplied, the search uses the keywords. Set limit to the number requested.
        """
        terms = tuple(term.strip() for term in (keywords or ()) if term.strip())
        names = tuple(name.strip().lower() for name in (sources or ()) if name.strip())
        request = SearchRequest(
            query=None if terms else query,
            keywords=terms,
            sources=names or None,
            limit=limit,
        )
        result = await asyncio.to_thread(run_search, request)
        return result.to_dict()

    @server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=True))
    async def download_paper(ref: str) -> dict[str, object]:
        """Save the user's selected open PDF locally using its download_ref from search_papers."""
        result = await asyncio.to_thread(save_paper, ref, root)
        return result.to_dict()

    return server
