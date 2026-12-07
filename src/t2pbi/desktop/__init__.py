"""Driving a running Power BI Desktop: the Desktop Bridge (open, screenshot, close) and the
Authoring MCP server (refresh, DAX). Windows only. Every run opens the project in Desktop to prove
it opens; refinement takes its evidence from Desktop too. Nothing here runs in CI.
"""

from __future__ import annotations

import sys

from t2pbi.toolchain import find_node_tool


def missing_desktop() -> list[str]:
    """What this machine lacks to open a project in Power BI Desktop, each with how to get it.
    Desktop itself is found only when it opens (the Bridge finds the classic install, and
    ``PBI_DESKTOP_PATH`` names the Store one)."""

    if sys.platform != "win32":
        return ["Power BI Desktop, which runs on Windows only"]
    from t2pbi.desktop import bridge, modeling

    missing = []
    if not bridge.available():
        missing.append("the Desktop Bridge CLI (powerbi-desktop): npm ci in tools/")
    if find_node_tool(modeling.SERVER) is None:
        missing.append("the Authoring MCP server (powerbi-modeling-mcp): npm ci in tools/")
    if not modeling.eula_accepted():
        missing.append(
            "your acceptance of the Authoring MCP server's EULA: review "
            f"https://go.microsoft.com/fwlink/?LinkId=2381247, then set {modeling.EULA_VARIABLE}=true in .env"
        )
    return missing
