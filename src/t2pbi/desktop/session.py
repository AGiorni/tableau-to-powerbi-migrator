"""A migrated project open in Power BI Desktop, with its data loaded: query it, screenshot it.

    async with desktop_session(pbip_path) as desktop:
        rows = await desktop.query("EVALUATE ROW(\"Sales\", SUM('Orders'[Sales]))")
        shots = desktop.screenshot_pages(out_dir)

Opening launches Desktop through the Desktop Bridge, waits until the project is loaded, connects
the Authoring MCP server to Desktop's engine and refreshes the data (a freshly written project
opens empty). Desktop is always closed on exit, even on errors.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from t2pbi.desktop import bridge
from t2pbi.desktop.capture import Capture, capture_settled
from t2pbi.desktop.modeling import ModelingError, ModelingServer
from t2pbi.fidelity.data import DataFact, data_facts
from t2pbi.fidelity.project import Project
from t2pbi.validate.model_engine import Definition, check_definitions, model_health


def safe_file_name(name: str) -> str:
    """A page name usable as a file name on Windows."""

    cleaned = "".join("_" if c in '<>:"/\\|?*' or ord(c) < 32 else c for c in name).strip(" .")
    return cleaned or "page"


@dataclass
class DesktopSession:
    pid: int
    pbip: Path
    server: ModelingServer

    async def query(self, dax: str) -> list[dict[str, str]]:
        return await self.server.query(dax)

    def screenshot_pages(self, out_dir: Path) -> dict[str, Capture]:
        """Every report page as a PNG, once it has stopped changing (or marked unsettled); page
        display name -> capture. A page whose capture fails is left out."""

        captures = {}
        for page in (bridge.instance(self.pid) or {}).get("pages", []):
            page_id, name = page.get("id"), page.get("displayName") or page.get("id")
            if not page_id:
                continue
            try:
                captures[name] = capture_settled(self.pid, page_id, Path(out_dir) / f"{safe_file_name(name)}.png")
            except bridge.BridgeError:
                continue
        return captures


async def load_data(desktop_pid: int) -> None:
    """Refresh the model of Desktop ``desktop_pid`` (a freshly written project opens empty). The
    data stays loaded after the modeling server disconnects, and across reloads."""

    async with ModelingServer(read_write=True) as server:
        await server.connect_desktop(desktop_pid)
        await server.refresh()


async def check_model_dax(desktop_pid: int, definitions: list[Definition]) -> list[str]:
    """The engine's errors for measures and calculated columns not yet in Desktop's model
    (:func:`t2pbi.validate.model_engine.check_definitions`). Raises ``ModelingError`` if the
    engine can't be reached."""

    async with ModelingServer() as server:
        await server.connect_desktop(desktop_pid)
        return await check_definitions(_validator(server), definitions)


async def broken_measures(desktop_pid: int, measures: dict[str, str]) -> dict[str, str]:
    """Measure -> the engine's error, for the measures of Desktop's model that are wrong
    (``measures``: name -> table). Raises ``ModelingError`` if the engine can't be reached."""

    async with ModelingServer() as server:
        await server.connect_desktop(desktop_pid)
        return await model_health(_validator(server), measures)


def _validator(server: ModelingServer):
    async def validate(dax: str) -> str | None:
        try:
            return await server.validate_dax(dax)
        except ModelingError as exc:  # the server reports an invalid query as a failed call
            return str(exc)

    return validate


async def query_data_facts(desktop_pid: int, project: Project, pages: Iterable[str] | None = None) -> list[DataFact]:
    """Ask the model engine of Desktop ``desktop_pid`` which visuals have no data
    (:func:`t2pbi.fidelity.data.data_facts`). Raises ``ModelingError`` if it can't be reached."""

    async with ModelingServer() as server:
        await server.connect_desktop(desktop_pid)
        return await data_facts(project, server.query, pages)


@asynccontextmanager
async def desktop_session(pbip: Path, refresh: bool = True) -> AsyncIterator[DesktopSession]:
    pbip = Path(pbip).resolve()
    pid = bridge.open_report(pbip)
    try:
        async with ModelingServer(read_write=True) as server:
            await server.connect_desktop(pid)
            if refresh:
                await server.refresh()
            yield DesktopSession(pid=pid, pbip=pbip, server=server)
    finally:
        bridge.close(pid)
