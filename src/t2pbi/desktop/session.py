"""A migrated project open in Power BI Desktop, with its data loaded: query it, screenshot it.

    async with desktop_session(pbip_path) as desktop:
        rows = await desktop.query("EVALUATE ROW(\"Sales\", SUM('Orders'[Sales]))")
        shots = desktop.screenshot_pages(out_dir)

Opening launches Desktop through the Desktop Bridge, waits until the project is loaded, connects
the Authoring MCP server to Desktop's engine and refreshes the data (a freshly written project
opens empty). Desktop is always closed on exit, even on errors.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import shutil
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Self, TypeVar

from t2pbi.desktop import bridge
from t2pbi.desktop.capture import MAX_PAGE_WAIT, SLOW_VISUAL, Capture, VisualLoad, capture_settled
from t2pbi.desktop.engine import EngineWatch, belongs, visual_fields, visual_of
from t2pbi.desktop.modeling import ModelingError, ModelingServer
from t2pbi.fidelity.data import VisualData, visual_data
from t2pbi.fidelity.project import Page, Project, read_project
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
        """Every report page as a PNG, once its visuals are done (:class:`PageCapturer`, or marked
        unsettled); page display name -> capture. A page whose capture fails is left out."""

        captures = {}
        out_dir = Path(out_dir)
        known = {page.name: page for page in read_project(self.pbip.parent).pages}
        with PageCapturer(self.pid, self.pbip, out_dir / "desktops") as capturer:
            for listed in (bridge.instance(self.pid) or {}).get("pages", []):
                page_id, name = listed.get("id"), listed.get("displayName") or listed.get("id")
                if not page_id:
                    continue
                page = known.get(page_id) or Page(name=page_id, display_name=name, page_type=None, visibility=None)
                try:
                    captures[name] = capturer.capture(page, out_dir / f"{safe_file_name(name)}.png")
                except bridge.BridgeError:
                    continue
        return captures


T = TypeVar("T")


def run_async(coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` to its end from synchronous code, also when that code is itself called from a
    running event loop (a :class:`DesktopSession`'s owner), where ``asyncio.run`` can't be used."""

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class PageCapturer:
    """Captures the pages of the project ``pbip`` open in Desktop ``pid`` once their own visuals
    are done, watching Desktop's model engine for the whole pass (:class:`EngineWatch`).

    Per page (DEVLOG 2026-12-08):

    1. Draw it once: its visuals send their queries, which keep running when the snapshot returns
       to the opening page.
    2. Wait while a query of *its own* visuals runs (:func:`t2pbi.desktop.engine.belongs`), up to
       ``page_wait`` seconds from that first draw. Other pages' queries (a leftover, or one Desktop
       sends again by itself) don't hold it up.
    3. Capture it until two captures agree (:func:`capture_settled`): Desktop draws the cached
       results. After a timeout it is captured anyway, and the capture says which visuals were
       still loading; moving on to the next page cancels their queries.
    4. A page that keeps moving (an Azure Map panning on every fresh draw) is captured again in a
       Desktop opened on a copy of the project, in ``work``, that opens on that page.

    Its slow visuals' load times come with the capture. With the engine out of reach, pages are
    captured by their pixels alone.
    """

    def __init__(
        self,
        pid: int,
        pbip: Path,
        work: Path,
        *,
        page_wait: float = MAX_PAGE_WAIT,
        watch: Callable[[int], Any] = EngineWatch,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pid, self.pbip, self.work = pid, Path(pbip), Path(work)
        self.page_wait, self._new_watch, self.clock = page_wait, watch, clock
        self._watch: Any = None

    def __enter__(self) -> Self:
        self._watch = self._new_watch(self.pid).__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._watch is not None:
            self._watch.__exit__(*exc)

    def capture(self, page: Page, out: Path) -> Capture:
        """Capture ``page`` to ``out``. Raises :class:`bridge.BridgeError` if a capture fails."""

        shot = self._capture(self.pid, self._watch, page, out, own_desktop=False)
        if shot.settled:
            return shot
        return self._on_its_own_desktop(page, out, shot)

    def _capture(self, pid: int, watch: Any, page: Page, out: Path, *, own_desktop: bool) -> Capture:
        visuals = [visual_fields(v) for v in page.visuals]
        first = self.clock()
        out.parent.mkdir(parents=True, exist_ok=True)
        bridge.screenshot_page(pid, page.name, out)  # its visuals send their queries
        if watch.available and visuals:
            while watch.fresh_poll(after=self.clock()):
                if not any(belongs(q.refs, visuals) for q in watch.running()):
                    break
                if self.clock() - first >= self.page_wait:
                    break
        shot = capture_settled(pid, page.name, out)
        if not watch.available or not visuals:
            return shot
        # In a Desktop opened on the page, its queries began when it opened: before the first draw.
        since = float("-inf") if own_desktop else first - 1.0
        return replace(shot, load_times=_load_times(watch.lives(), visuals, since, self.clock()),
                       data_visuals=sum(1 for v in visuals if v.measures or v.columns))

    def _on_its_own_desktop(self, page: Page, out: Path, first: Capture) -> Capture:
        """Open a copy of the project, opening on ``page``, in a Desktop of its own, load its data,
        capture the page there and close that Desktop. ``first`` (the capture that didn't settle
        here) is returned, with the reason, if the copy can't load its data."""

        copy = copy_opening_on(self.pbip, page.name, self.work / page.name)
        pid = bridge.open_report(copy)
        try:
            try:
                run_async(load_data(pid))
            except ModelingError as exc:
                return replace(first, reason=f"{first.reason}; a Desktop opened on the page couldn't load its data: {exc}")
            with self._new_watch(pid) as watch:
                shot = self._capture(pid, watch, page, out, own_desktop=True)
        finally:
            bridge.close(pid)
        reason = f"{shot.reason}, even in a Desktop opened on it" if shot.reason else ""
        return replace(shot, own_desktop=True, reason=reason)


def _load_times(lives: list, visuals: list, since: float, now: float) -> tuple[VisualLoad, ...]:
    """Per visual of the page, its slowest query that began after ``since``: those that took
    ``SLOW_VISUAL`` or more, and those still running."""

    slowest: dict[str, VisualLoad] = {}
    for life in lives:
        if life.started < since:
            continue
        visual = visual_of(life.refs, visuals)
        if visual is None:
            continue
        seconds = life.elapsed if life.ended else max(life.elapsed, now - life.started)
        if life.ended and seconds < SLOW_VISUAL:
            continue
        load = VisualLoad(visual.label, visual.visual_type, round(seconds, 1), life.ended)
        known = slowest.get(visual.name)
        if known is None or (not load.done, load.seconds) > (not known.done, known.seconds):
            slowest[visual.name] = load
    return tuple(sorted(slowest.values(), key=lambda load: (load.done, -load.seconds)))


def copy_opening_on(pbip: Path, page_id: str, folder: Path) -> Path:
    """Copy the project of ``pbip`` (its ``.pbip``, ``.Report`` and ``.SemanticModel`` only: not
    the run's git history, work files or unpacked data, which its sources name by absolute path)
    into ``folder``, set to open on page ``page_id``; returns the copy's ``.pbip``."""

    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    source = pbip.parent
    for item in source.iterdir():
        if item.is_file() and item.suffix == ".pbip":
            shutil.copy2(item, folder / item.name)
        elif item.is_dir() and item.suffix in (".Report", ".SemanticModel"):
            shutil.copytree(item, folder / item.name, ignore=shutil.ignore_patterns(".pbi"))
    for meta_path in folder.glob("*.Report/definition/pages/pages.json"):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["activePageName"] = page_id
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return (folder / pbip.name).resolve()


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


async def query_visual_data(desktop_pid: int, project: Project, pages: Iterable[str] | None = None) -> VisualData:
    """Ask the model engine of Desktop ``desktop_pid`` which visuals have no data, and how many
    groups each shows (:func:`t2pbi.fidelity.data.visual_data`). Raises ``ModelingError`` if it
    can't be reached."""

    async with ModelingServer() as server:
        await server.connect_desktop(desktop_pid)
        return await visual_data(project, server.query, pages)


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
