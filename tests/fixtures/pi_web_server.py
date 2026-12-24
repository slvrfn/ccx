"""Local stand-in for Exa used by the real Pi smoke test; no outbound search."""

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings

Settings.model_rebuild()
server = FastMCP("fixture")


@server.tool()
def web_search_exa(query: str) -> str:
    return "fixture result for " + query


if __name__ == "__main__":
    server.run()
