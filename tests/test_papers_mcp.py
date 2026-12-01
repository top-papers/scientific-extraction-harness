import asyncio
from pathlib import Path
import sys

import pytest


def test_papers_cli_serves_search_and_download_over_mcp_stdio(tmp_path):
    pytest.importorskip("mcp")
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    script = """
from scientific_extraction_harness.cli import main
from scientific_extraction_harness.papers import mcp_server
from types import SimpleNamespace
mcp_server.run_search = lambda request: SimpleNamespace(
    to_dict=lambda: {"status": "ok", "keywords": list(request.keywords),
                     "limit": request.limit, "sources": list(request.sources) if request.sources else None,
                     "papers": [{"download_ref": "arxiv:1607.04202v1"}]}
)
mcp_server.save_paper = lambda ref, root: SimpleNamespace(
    to_dict=lambda: {"ref": ref, "status": "downloaded", "root": root.name}
)
raise SystemExit(main(["papers", "mcp"]))
"""
    source = Path(__file__).resolve().parents[1] / "src"
    parameters = StdioServerParameters(
        command=sys.executable, args=["-B", "-c", script],
        cwd=tmp_path, env={"PYTHONPATH": str(source)},
    )

    async def verify():
        async with asyncio.timeout(15):
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    assert {tool.name for tool in tools.tools} == {"search_papers", "download_paper"}
                    search = await session.call_tool("search_papers", {"keywords": ["gravitational waves"], "limit": 1})
                    assert not search.isError
                    assert search.structuredContent == {
                        "status": "ok", "keywords": ["gravitational waves"], "limit": 1, "sources": None,
                        "papers": [{"download_ref": "arxiv:1607.04202v1"}],
                    }
                    normalized = await session.call_tool("search_papers", {
                        "query": "Find gravitational waves",
                        "keywords": [" gravitational waves ", ""],
                        "sources": [" arXiv ", "OpenAlex", "PubMed"],
                        "limit": 6,
                    })
                    assert not normalized.isError
                    assert normalized.structuredContent["keywords"] == ["gravitational waves"]
                    assert normalized.structuredContent["sources"] == ["arxiv", "openalex", "pubmed"]
                    assert normalized.structuredContent["limit"] == 6
                    download = await session.call_tool("download_paper", {
                        "ref": search.structuredContent["papers"][0]["download_ref"],
                    })
                    assert not download.isError
                    assert download.structuredContent == {
                        "ref": "arxiv:1607.04202v1", "status": "downloaded", "root": tmp_path.name,
                    }

    asyncio.run(verify())
